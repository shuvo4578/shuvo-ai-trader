"""Main application entry point for AI Trader."""

from __future__ import annotations

import atexit
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from typing import Any

from app.agents.handlers import register_tool_handlers
from app.agents.management_expert import ManagementExpert
from app.api.routes import AppContext, make_handler
from app.capital.accounts import get_transactions_history, verify_account_environment
from app.capital.client import CapitalClient
from app.capital.orders import get_positions
from app.providers.openai_compatible import AIClient
from app.providers.telegram import TelegramClient
from app.runtime_config import get_config, get_snapshot, set_config
from app.scheduler.pipeline import ScanPipeline
from app.scheduler.runner import ScanScheduler
from app.storage.audit import AuditStore
from app.storage.settings_store import load_runtime_settings
from app.trading.fx import build_position_risk_metadata
from app.trading.ledger import BotLedger
from app.trading.risk import get_current_usage, position_deal_id, unwrap_broker_position
from config.instruments import resolve_canonical_instrument
from config.settings import DATA_DIR, LOGS_DIR, load_config

MANAGEMENT_INTERVAL_MINUTES_DEFAULT = 1


def management_interval_seconds() -> int:
    """Read the live monitor interval so dashboard changes apply without restart."""
    settings = load_runtime_settings()
    return max(60, int(settings.get("management_interval_minutes", MANAGEMENT_INTERVAL_MINUTES_DEFAULT)) * 60)


def management_monitor_loop(
    capital: CapitalClient,
    ai_client: AIClient,
    config_ref: list[Any],
    ledger: BotLedger,
    audit: AuditStore,
    telegram: TelegramClient,
    scheduler: ScanScheduler,
    account_cache: dict[str, Any],
    stop_event: threading.Event,
) -> None:
    """Run Management Expert independently at its configured interval when broker positions are open."""
    log = logging.getLogger("ai_trader.management_monitor")
    monitor_lock = threading.Lock()
    configured_interval = management_interval_seconds()
    next_check_at = time.monotonic() + configured_interval
    while not stop_event.is_set():
        current_interval = management_interval_seconds()
        if current_interval != configured_interval:
            configured_interval = current_interval
            next_check_at = time.monotonic() + configured_interval
        remaining = next_check_at - time.monotonic()
        if remaining > 0:
            if stop_event.wait(min(1.0, remaining)):
                break
            continue
        if scheduler.transition_active():
            next_check_at = time.monotonic() + configured_interval
            continue
        if not monitor_lock.acquire(blocking=False):
            next_check_at = time.monotonic() + configured_interval
            continue
        if not scheduler.try_acquire_serial_cycle():
            next_check_at = time.monotonic() + configured_interval
            monitor_lock.release()
            continue
        try:
            open_positions = ledger.get_open_positions()
            next_check_at = time.monotonic() + configured_interval
            if not open_positions or not ai_client.configured:
                continue

            cfg = get_config() or config_ref[0]
            config_ref[0] = cfg
            capital.config = cfg

            # Use live broker-enriched open positions when available
            cached_positions = account_cache.get("bot_positions")
            positions = list(cached_positions) if cached_positions else list(open_positions)
            scheduler.set_stage("management_expert")
            scheduler.set_stage_info(
                f"Independent Management Expert is reviewing {len(positions)} open position(s)..."
            )
            audit.log_activity(
                "INFO",
                "management_monitor",
                f"Running independent Management Expert on {len(positions)} position(s)",
            )

            dashboard, candles = scheduler.dashboard_state()
            summaries = dashboard.get("summaries", {}) if isinstance(dashboard, dict) else {}
            news_biases = dashboard.get("news_biases", {}) if isinstance(dashboard, dict) else {}
            costs = dashboard.get("costs", {}) if isinstance(dashboard, dict) else {}
            details_map = dashboard.get("details_map", {}) if isinstance(dashboard, dict) else {}

            settings = load_runtime_settings()
            balance = float(account_cache.get("balance") or 0.0)
            used_risk_pct = float(account_cache.get("used_risk_percent") or 0.0)
            parked_deals = {str(deal_id) for deal_id in account_cache.get("closed_market_deals", [])}
            capacity_positions = [
                position for position in positions
                if str(position.get("deal_id") or position.get("dealId") or "") not in parked_deals
            ]
            usage = {
                "open_count": len(capacity_positions),
                "total_risk": float(account_cache.get("total_bot_risk") or 0.0),
                "total_risk_percent": used_risk_pct,
                "remaining_slots": max(0, int(settings["max_concurrent_trades"]) - len(capacity_positions)),
                "remaining_risk_percent": max(0.0, float(settings["max_risk_percent"]) - used_risk_pct),
                "closed_market_count": len(parked_deals),
                "closed_market_deals": sorted(parked_deals),
            }
            eligible_insts = list({
                resolve_canonical_instrument(str(p.get("instrument") or p.get("epic") or ""), details_map)
                for p in positions
                if p.get("instrument") or p.get("epic")
            })

            existing_exec = list(scheduler.status().get("execution_results") or [])
            context = register_tool_handlers({
                "ai_client": ai_client,
                "capital_client": capital,
                "ledger": ledger,
                "config": cfg,
                "telegram": telegram,
                "positions": positions,
                "summaries": summaries,
                "news_biases": news_biases,
                "candles_cache": candles,
                "details_map": details_map,
                "eligible_instruments": eligible_insts,
                "account_balance": balance,
                "account_currency": account_cache.get("currency", "USD"),
                "broker_positions_verified": bool(account_cache.get("connected")) and not account_cache.get("error"),
                "hard_limits": {
                    "max_concurrent_trades": settings["max_concurrent_trades"],
                    "max_risk_percent": settings["max_risk_percent"],
                },
                "usage": usage,
                "costs": costs,
                "max_agent_steps": cfg.max_agent_steps,
                "scheduler": scheduler,
                "execution_results": existing_exec,
            })
            result = ManagementExpert().run(context)
            actions = (result.data or {}).get("actions", [])
            scheduler.set_stage_info(result.summary, status="done", detail=result.summary, latency_ms=result.latency_ms)
            scheduler.set_management_result({"status": result.status, "actions": actions, "checked_at": time.time()})

            mutating = [item for item in actions if item.get("tool") != "keep_position"]
            if mutating:
                updated_exec = existing_exec + [
                    {
                        "action": item.get("tool"),
                        "instrument": item.get("instrument"),
                        "status": (item.get("result") or {}).get("status", "unknown"),
                        "deal_id": item.get("deal_id"),
                        "reason": (item.get("result") or {}).get("reason") or (item.get("args") or {}).get("reason"),
                    }
                    for item in mutating
                ]
                scheduler.set_execution_results(updated_exec[-30:])

            audit.record_cycle(
                scheduler.current_cycle_id or f"management-{int(time.time())}",
                cfg.bot_mode,
                "management_monitor",
                result.summary,
                {"actions": actions},
            )
        except Exception as exc:
            log.exception("Independent management monitor failed")
            scheduler.set_stage_info("Management monitor failed", status="error")
            audit.log_activity("ERROR", "management_monitor", f"Management monitor failed: {type(exc).__name__}")
        finally:
            scheduler.clear_stage_after_monitor()
            scheduler.release_serial_cycle()
            monitor_lock.release()


PID_FILE = DATA_DIR / "ai_trader.pid"


def setup_logging() -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOGS_DIR / "ai_trader.log"
    debug_log_file = LOGS_DIR / "debug.log"
    debug_mode = os.getenv("DEBUG", "true").strip().lower() in {"1", "true", "yes", "on"}
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    if debug_mode:
        handlers.append(logging.FileHandler(debug_log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if debug_mode else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def acquire_single_instance_lock() -> None:
    """Acquire the PID file atomically, rejecting live owners and stale races."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(PID_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            os.kill(old_pid, 0)
        except (ProcessLookupError, ValueError, FileNotFoundError):
            try:
                PID_FILE.unlink()
            except FileNotFoundError:
                pass
            return acquire_single_instance_lock()
        except PermissionError:
            raise SystemExit("Another instance of AI Trader owns the instance lock.")
        raise SystemExit(f"Another instance of AI Trader is already running (PID {old_pid}).")
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))


def _cleanup_startup_failure() -> None:
    release_single_instance_lock()


def release_single_instance_lock() -> None:
    try:
        if PID_FILE.exists() and PID_FILE.read_text().strip() == str(os.getpid()):
            PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def account_refresh_loop(
    capital: CapitalClient,
    ledger: BotLedger,
    account_cache: dict[str, Any],
    stop_event: threading.Event,
) -> None:
    """Refresh Capital.com account summary and sync closed deal P&L independently of AI scans."""
    log = logging.getLogger("ai_trader.account_sync")
    while not stop_event.is_set():
        cfg, cfg_generation = get_snapshot()
        if cfg is None:
            stop_event.wait(0.25)
            continue
        try:
            if getattr(capital, "_transitioning", False):
                stop_event.wait(0.25)
                continue
            capital.config = cfg
            if cfg.capital_api_key and cfg.capital_identifier and cfg.capital_api_password:
                capital.ensure_session()
                info = verify_account_environment(capital, cfg)
                positions = get_positions(capital)
                from app.runtime_config import apply_lock

                prev_open = {str(p.get("deal_id") or "") for p in ledger.get_open_positions()}
                with apply_lock():
                    current_cfg, current_generation = get_snapshot()
                    if current_generation != cfg_generation or current_cfg is not cfg:
                        log.info("Discarding stale account refresh from config generation %s", cfg_generation)
                        continue
                    ledger.reconcile(positions)
                after_open = {str(p.get("deal_id") or "") for p in ledger.get_open_positions()}

                # Sync realized profits from Capital.com transaction history if deals closed remotely (SL/TP)
                if prev_open - after_open:
                    try:
                        now_utc = datetime.now(timezone.utc)
                        from_iso = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
                        to_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%S")
                        txs = get_transactions_history(capital, from_iso=from_iso, to_iso=to_iso)
                        if txs:
                            ledger.sync_closed_profits_from_transactions(txs)
                    except Exception as tx_exc:
                        log.debug("Transaction history profit sync skipped: %s", tx_exc)

                bal = info.get("balance") if isinstance(info.get("balance"), dict) else {}
                bal = bal or {}
                floating_pnl = 0.0
                bot_positions: list[dict[str, Any]] = []
                for p in positions:
                    deal_id = position_deal_id(p)
                    if ledger.is_bot_position(deal_id):
                        position_data, market_data = unwrap_broker_position(p)
                        upl = float(position_data.get("upl") or position_data.get("profitLoss") or 0.0)
                        floating_pnl += upl
                        entry = dict(ledger.get_position(deal_id) or {})
                        raw_epic = market_data.get("epic") or entry.get("epic") or ""
                        entry.update({
                            "pnl": round(upl, 2),
                            "profitLoss": round(upl, 2),
                            "level": position_data.get("level") or position_data.get("openLevel"),
                            "stopLevel": position_data.get("stopLevel"),
                            "limitLevel": position_data.get("profitLevel") or position_data.get("limitLevel"),
                            "size": position_data.get("size") or entry.get("size"),
                            "epic": raw_epic,
                            "instrument": resolve_canonical_instrument(str(raw_epic)),
                            "direction": position_data.get("direction") or entry.get("direction"),
                        })
                        bot_positions.append(entry)

                try:
                    account_currency = str(info.get("currency") or "USD")
                    risk_metadata = build_position_risk_metadata(
                        capital,
                        ledger.get_open_positions(),
                        account_currency,
                        int(getattr(cfg, "quote_freshness_seconds", 90)),
                    )
                    usage = get_current_usage(
                        positions,
                        ledger.get_open_positions(),
                        float(bal.get("balance") or 0.0),
                        risk_metadata=risk_metadata,
                    )
                except Exception:
                    usage = {}

                current_cfg, current_generation = get_snapshot()
                if current_generation != cfg_generation or current_cfg is not cfg:
                    log.info("Discarding stale account refresh from config generation %s", cfg_generation)
                    stop_event.wait(0.25)
                    continue
                account_cache.update(
                    {
                        "connected": True,
                        "account_id": info.get("accountId"),
                        "accountId": info.get("accountId"),
                        "accountType": info.get("accountType"),
                        "currency": info.get("currency", "USD"),
                        "balance": bal.get("balance"),
                        "equity": (bal.get("balance") or 0) + (bal.get("profitLoss") or 0),
                        "available": bal.get("available"),
                        "floating_pnl": round(floating_pnl, 2),
                        "floating_bot_pnl": round(floating_pnl, 2),
                        "used_risk_percent": usage.get("total_risk_percent", 0.0),
                        "total_bot_risk": usage.get("total_risk", 0.0),
                        "closed_market_deals": usage.get("closed_market_deals", []),
                        "closed_market_count": usage.get("closed_market_count", 0),
                        "realized_pnl_utc_day": ledger.realized_pnl_utc_day(),
                        "hedgingMode": info.get("hedgingMode"),
                        "bot_positions": bot_positions,
                        "environment": cfg.expected_environment,
                        "error": None,
                        "updated_at": time.time(),
                    }
                )
            else:
                account_cache.update({"connected": False, "error": "Capital.com credentials not configured"})
        except Exception as exc:
            log.warning("Account sync error: %s", exc)
            account_cache.update({"connected": False, "error": f"{type(exc).__name__}: broker account refresh failed", "updated_at": time.time()})

        # Refresh quickly while open positions exist so P&L and risk stay live on the dashboard.
        stop_event.wait(5 if account_cache.get("bot_positions") else 15)


def main() -> int:
    setup_logging()
    log = logging.getLogger("ai_trader.main")
    acquire_single_instance_lock()
    atexit.register(release_single_instance_lock)

    try:
        config = load_config()
    except Exception:
        _cleanup_startup_failure()
        raise
    set_config(config)
    audit = AuditStore()
    ledger = BotLedger(DATA_DIR / "ledger.db")
    capital = CapitalClient(config)
    ai_client = AIClient(config)
    telegram = TelegramClient(config.telegram_bot_token, config.telegram_chat_id)
    account_cache: dict[str, Any] = {"connected": False, "error": "Initializing..."}

    scheduler: ScanScheduler | None = None

    def run_scan_cycle() -> dict[str, Any]:
        assert scheduler is not None
        current = get_config()
        capital.config = current
        pipeline = ScanPipeline(capital, ai_client, current, ledger, audit, telegram, scheduler)
        return pipeline.run()

    scheduler = ScanScheduler(
        run_scan_fn=run_scan_cycle,
        get_interval_fn=lambda: load_runtime_settings()["scan_interval_minutes"],
    )

    stop_event = threading.Event()
    sync_thread = threading.Thread(
        target=account_refresh_loop,
        args=(capital, ledger, account_cache, stop_event),
        name="account-sync",
        daemon=True,
    )
    sync_thread.start()
    telegram.start_polling()

    if config.auto_start_scheduler:
        scheduler.start()

    config_ref: list[Any] = [config]
    monitor_thread = threading.Thread(
        target=management_monitor_loop,
        args=(capital, ai_client, config_ref, ledger, audit, telegram, scheduler, account_cache, stop_event),
        name="management-monitor",
        daemon=True,
    )
    monitor_thread.start()

    ctx = AppContext(
        config=config,
        capital_client=capital,
        scheduler=scheduler,
        ledger=ledger,
        audit=audit,
        telegram=telegram,
        account_cache=account_cache,
        ai_client=ai_client,
    )

    original_finish_transition = scheduler.finish_mode_transition

    def finish_transition_with_config(resume: bool | None = None) -> None:
        config_ref[0] = get_config()
        original_finish_transition(resume=resume)

    scheduler.finish_mode_transition = finish_transition_with_config  # type: ignore[method-assign]

    server = ThreadingHTTPServer((config.bot_host, config.bot_port), make_handler(ctx))
    log.info("AI Trader started on http://%s:%d (mode=%s)", config.bot_host, config.bot_port, config.bot_mode)
    audit.log_activity("INFO", "startup", f"Started on http://{config.bot_host}:{config.bot_port} in {config.bot_mode} mode")

    def shutdown_handler(signum: int, frame: Any) -> None:
        log.info("Shutting down (signal %s)...", signum)
        stop_event.set()
        if scheduler:
            scheduler.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    try:
        server.serve_forever()
    finally:
        stop_event.set()
        if scheduler:
            scheduler.stop()
        telegram.close()
        capital.logout()
        release_single_instance_lock()
        log.info("AI Trader stopped cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
