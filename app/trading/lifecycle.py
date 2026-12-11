"""Full trade lifecycle: open, modify, close, reverse positions via Capital.com."""

from __future__ import annotations

import logging
import math
import time
from typing import Any

from app.trading.execution import validate_order_preflight
from app.trading.ledger import BotLedger
from app.trading.risk import (
    active_risk_metadata,
    check_risk_delta,
    get_current_usage,
    load_hard_limits,
)
from app.trading.fx import build_position_risk_metadata

log = logging.getLogger(__name__)

_CONFIRM_RETRIES = 4
_CONFIRM_DELAY_SECONDS = 1.0


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _as_dict(value: Any) -> dict[str, Any]:
    """Return value only when it is a real dict (never a mock/response object)."""
    return value if isinstance(value, dict) else {}


def _get_market_snapshot(client: Any, epic: str) -> dict[str, Any]:
    """Fetch current market details using the production CapitalClient API."""
    try:
        if hasattr(client, "get_market"):
            details = _as_dict(client.get_market(epic))
            if details:
                return details
        if hasattr(client, "get_market_details"):
            details = _as_dict(client.get_market_details(epic))
            if details:
                return details
        if hasattr(client, "get"):
            from app.capital.markets import get_market_details
            details = _as_dict(get_market_details(client, epic))
            if details:
                return details
        if hasattr(client, "request"):
            response = client.request("GET", f"/api/v1/markets/{epic}")
            raw = response.json() if hasattr(response, "json") else response
            return _as_dict(raw)
    except Exception as exc:
        log.warning("Failed to fetch market snapshot for %s: %s", epic, exc)
    return {}


def _get_dealing_rules(details: dict[str, Any]) -> dict[str, Any]:
    """Extract dealing rules from market details."""
    rules = details.get("dealingRules") or {}
    if not rules and details.get("instrument"):
        rules = details.get("instrument", {}).get("dealingRules") or {}
    return rules


def _rule_distance(
    rule: dict[str, Any] | None,
    reference_price: float,
    instrument_details: dict[str, Any] | None = None,
) -> float | None:
    """Convert a broker rule ({unit, value}) into a real price distance."""
    if not isinstance(rule, dict):
        return None
    try:
        value = float(rule.get("value"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0 or reference_price <= 0:
        return None
    unit = str(rule.get("unit") or "").upper()
    if unit == "PERCENTAGE":
        return reference_price * (value / 100.0)
    if unit == "POINTS":
        tick = float((instrument_details or {}).get("tickSize") or 0)
        if tick > 0:
            return value * tick
        # Capital.com POINTS values are already expressed in price units for these epics.
        return value
    return value


def _get_market_status(details: dict[str, Any]) -> str:
    snap = details.get("snapshot", {})
    return str(snap.get("marketStatus") or details.get("marketStatus") or "UNKNOWN").upper()


def _resolve_bid_ask(details: dict[str, Any]) -> tuple[float, float]:
    snap = details.get("snapshot", {})
    bid = float(snap.get("bid") or 0.0)
    ask = float(snap.get("offer") or snap.get("ask") or 0.0)
    return bid, ask


def _fetch_confirm(client: Any, deal_reference: str) -> dict[str, Any]:
    """Poll GET /api/v1/confirms/{dealReference} with retries (production client aware)."""
    for attempt in range(_CONFIRM_RETRIES):
        try:
            if hasattr(client, "get_deal_confirm"):
                result = client.get_deal_confirm(deal_reference)
            elif hasattr(client, "get_confirmation"):
                result = client.get_confirmation(deal_reference)
            elif hasattr(client, "get"):
                from app.capital.orders import get_confirmation
                result = get_confirmation(client, deal_reference)
            elif hasattr(client, "request"):
                response = client.request("GET", f"/api/v1/confirms/{deal_reference}")
                result = response.json() if hasattr(response, "json") else response
            else:
                return {"status": "uncertain", "reason": "Client has no confirm method"}

            if isinstance(result, dict):
                deal_status = str(result.get("dealStatus") or "").upper()
                status = str(result.get("status") or "").upper()
                terminal = {"ACCEPTED", "REJECTED", "OPENED", "CLOSED", "AMENDED", "DELETED"}
                if deal_status in terminal or status in terminal:
                    return result
        except Exception as exc:
            log.debug("Confirm attempt %d for %s: %s", attempt + 1, deal_reference, exc)

        if attempt < _CONFIRM_RETRIES - 1:
            time.sleep(_CONFIRM_DELAY_SECONDS * (attempt + 1))

    return {"status": "uncertain", "reason": "Confirm timeout after retries"}


def _extract_affected_deal_id(confirm: dict[str, Any]) -> str:
    """Resolve the real dealId from a confirmation payload (affectedDeals is authoritative)."""
    affected = confirm.get("affectedDeals") or []
    if isinstance(affected, list):
        for item in affected:
            if isinstance(item, dict) and item.get("dealId"):
                status = str(item.get("status") or "").upper()
                if status in ("", "OPENED", "OPEN", "AMENDED", "CLOSED"):
                    return str(item["dealId"])
    return str(confirm.get("dealId") or "")


def _capital_order_payload(
    epic: str,
    direction: str,
    size: float,
    stop_level: float,
    profit_level: float | None,
) -> dict[str, Any]:
    """Build a Capital.com order payload with the documented field names."""
    payload: dict[str, Any] = {
        "epic": epic,
        "direction": direction.upper(),
        "size": size,
        "stopLevel": float(stop_level),
    }
    if profit_level is not None:
        # Capital.com documents profitLevel (NOT limitLevel) for POST/PUT positions.
        payload["profitLevel"] = float(profit_level)
    return payload


def _get_broker_positions(client: Any) -> list[dict[str, Any]]:
    """Fetch open positions, normalised to {'position': {...}, 'market': {...}} shape."""
    try:
        if hasattr(client, "get_positions"):
            result = client.get_positions()
        elif hasattr(client, "get"):
            from app.capital.orders import get_positions
            result = get_positions(client)
        elif hasattr(client, "request"):
            response = client.request("GET", "/api/v1/positions")
            result = response.json() if hasattr(response, "json") else response
        else:
            raise RuntimeError("Capital client does not support position lookup")
        if isinstance(result, dict) and isinstance(result.get("positions"), list):
            return result["positions"]
        if isinstance(result, list):
            return result
        raise RuntimeError("Unexpected broker positions response format")
    except Exception as exc:
        log.warning("Failed to fetch broker positions: %s", exc)
        raise RuntimeError("Cannot verify broker positions; refusing execution") from exc


def _get_account_info(client: Any) -> dict[str, Any]:
    """Get the verified active account dict (with balance object and currency)."""
    try:
        if hasattr(client, "account_info"):
            info = client.account_info or {}
            if info:
                return info
        if hasattr(client, "get_accounts"):
            accts = client.get_accounts()
        elif hasattr(client, "get") and hasattr(client, "config"):
            from app.capital.accounts import get_accounts
            accts = get_accounts(client)
        else:
            accts = None
        if isinstance(accts, dict) and "accounts" in accts:
            accts = accts["accounts"]
        if isinstance(accts, list) and accts:
            bound_id = str(getattr(client, "bound_account_id", None) or "").strip()
            if bound_id:
                bound = next(
                    (a for a in accts if str(a.get("accountId") or a.get("account_id") or "") == bound_id),
                    None,
                )
                if bound is None:
                    return {}
                return bound
            preferred = next((a for a in accts if a.get("preferred")), accts[0])
            return preferred
    except Exception as exc:
        log.warning("Failed to fetch account info: %s", exc)
    return {}


def _fetch_working_orders(client: Any) -> list[dict[str, Any]]:
    """Fetch pending working orders, normalised to a list."""
    try:
        if hasattr(client, "get_working_orders"):
            result = client.get_working_orders()
        elif hasattr(client, "get"):
            from app.capital.orders import get_working_orders
            result = get_working_orders(client)
        else:
            raise RuntimeError("Capital client does not support working-order lookup")
        if isinstance(result, list):
            return result
        raise RuntimeError("Unexpected broker working-orders response format")
    except Exception as exc:
        log.warning("Failed to fetch working orders: %s", exc)
        raise RuntimeError("Cannot verify working orders; refusing execution") from exc


def _build_instrument_details(market_details: dict[str, Any], client: Any) -> dict[str, Any]:
    """Build instrument_details dict for preflight validation."""
    inst = market_details.get("instrument", {})
    snap = market_details.get("snapshot", {})
    bid, ask = _resolve_bid_ask(market_details)
    acct = _get_account_info(client)
    balance = acct.get("balance") if isinstance(acct.get("balance"), dict) else {}
    available = (balance or {}).get("available")

    instrument_currency = str(inst.get("currency") or "")
    account_currency = str(acct.get("currency") or "")
    fx_rate = None
    if instrument_currency and account_currency:
        try:
            from app.trading.fx import get_fx_conversion_rate
            fx_rate = get_fx_conversion_rate(
                client,
                instrument_currency,
                account_currency,
                threshold_seconds=int(getattr(client.config, "quote_freshness_seconds", 90)),
            )
        except Exception as exc:
            log.warning("FX conversion unavailable for %s -> %s: %s", instrument_currency, account_currency, exc)

    return {
        "lotSize": inst.get("lotSize", 1.0),
        "scalingFactor": snap.get("scalingFactor") or inst.get("scalingFactor", 1.0),
        "currency": instrument_currency,
        "account_currency": account_currency,
        "fx_rate": fx_rate,
        "marginFactor": inst.get("marginFactor"),
        "marginFactorUnit": inst.get("marginFactorUnit", "PERCENTAGE"),
        "decimalPlacesFactor": snap.get("decimalPlacesFactor"),
        "bid": bid,
        "ask": ask,
        "available_margin": available,
    }


# ---------------------------------------------------------------------------
# Public lifecycle functions
# ---------------------------------------------------------------------------

def execute_open_position(
    client: Any,
    ledger: BotLedger,
    config: Any,
    epic: str,
    direction: str,
    size: float,
    stop_level: float,
    profit_level: float | None,
    timeframe: str = "",
    reason: str = "",
    confidence: float | None = None,
    requested_entry: float | None = None,
    is_scale_in: bool = False,
    parent_deal_id: str | None = None,
    cycle_id: str | None = None,
    meeting_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Full open-position lifecycle: preflight, POST, confirm, ledger record."""
    # Trading is forbidden unless demo/live mode is explicitly selected.
    if config is not None and not getattr(config, "trading_enabled", False):
        return {"status": "rejected", "reason": "Trading disabled in observe mode"}

    # Re-validate live eligibility immediately before submission
    from app.trading.eligibility import check_instrument_eligibility

    # Reload hard limits fresh (never cache across cycles)
    max_trades, max_risk_pct = load_hard_limits()

    # Fetch fresh market data
    market_details = _get_market_snapshot(client, epic)
    if not market_details:
        return {"status": "rejected", "reason": f"Cannot fetch market details for {epic}"}

    market_status = _get_market_status(market_details)
    dealing_rules = _get_dealing_rules(market_details)
    inst_details = _build_instrument_details(market_details, client)

    from app.capital.markets import quote_time_utc

    fresh_ok, fresh_reason = check_instrument_eligibility(
        epic,
        market_details,
        freshness_threshold=int(getattr(config, "quote_freshness_seconds", 90)) if config else 90,
        quote_time_utc=quote_time_utc(client, market_details),
    )
    if not fresh_ok:
        return {"status": "rejected", "reason": f"Eligibility recheck failed: {fresh_reason}"}

    bid, ask = _resolve_bid_ask(market_details)
    entry_price = ask if direction.upper() == "BUY" else bid
    if entry_price <= 0:
        return {"status": "rejected", "reason": "Cannot determine a valid entry price from the live quote"}

    # Get account identity/balance and bind to the mode environment
    acct = _get_account_info(client)
    account_balance = float(acct.get("balance", {}).get("balance", 0.0) if isinstance(acct.get("balance"), dict) else acct.get("balance", 0.0) or 0.0)
    if account_balance <= 0:
        return {"status": "rejected", "reason": "Account balance is zero or unavailable"}

    # Get current usage; broker reads must fail closed before the ledger is reconciled.
    try:
        broker_positions = _get_broker_positions(client)
        working_orders = _fetch_working_orders(client)
    except RuntimeError as exc:
        log.warning("Broker preflight read failed (%s)", type(exc).__name__)
        return {"status": "rejected", "reason": "Cannot verify broker positions or working orders"}
    ledger.reconcile(broker_positions)
    open_entries = ledger.get_open_positions()
    try:
        from app.trading.fx import build_position_risk_metadata
        risk_metadata = build_position_risk_metadata(
            client,
            open_entries,
            str(acct.get("currency") or "USD"),
            int(getattr(config, "quote_freshness_seconds", 90)),
        )
    except Exception:
        risk_metadata = {}
    usage = get_current_usage(
        broker_positions,
        open_entries,
        account_balance,
        risk_metadata=risk_metadata or None,
    )
    active_metadata = active_risk_metadata(open_entries, risk_metadata)
    if open_entries and active_metadata and not all(item.get("reliable") for item in active_metadata.values()):
        return {"status": "rejected", "reason": "Existing bot risk cannot be valued reliably in account currency"}

    # A malformed risk map must never be treated as zero exposure.
    if open_entries and not risk_metadata:
        return {"status": "rejected", "reason": "Existing bot risk metadata is unavailable"}

    if usage.get("total_risk") == float("inf"):
        return {"status": "rejected", "reason": "Existing bot risk is unbounded; refusing new exposure"}

    # Working-order and position conflict checks continue below.

    # Check for existing bot position on epic (scale-in must target an open bot parent)
    if is_scale_in:
        if not parent_deal_id:
            return {"status": "rejected", "reason": "Scale-in requires parent_deal_id"}
        parent_entry = ledger.get_position(parent_deal_id)
        if not parent_entry or parent_entry.get("status") != "OPEN":
            return {"status": "rejected", "reason": f"Scale-in parent {parent_deal_id} is not an open bot position"}
        if str(parent_entry.get("epic") or "") != epic:
            return {"status": "rejected", "reason": f"Scale-in parent {parent_deal_id} is on {parent_entry.get('epic')}, not {epic}"}
        if str(parent_entry.get("direction") or "").upper() != direction.upper():
            return {"status": "rejected", "reason": f"Scale-in direction {direction.upper()} must match parent direction {parent_entry.get('direction')}"}
    elif ledger.has_open_position_on_epic(epic):
        return {"status": "rejected", "reason": f"Bot already has an open position on {epic}"}

    # Check for non-bot positions AND working orders on epic
    bot_deal_ids = {str(e.get("deal_id")) for e in open_entries}
    for bp in broker_positions:
        pos_data = bp.get("position", bp)
        market_data = bp.get("market") or bp.get("marketData") or {}
        pos_epic = str(market_data.get("epic", "") or pos_data.get("epic", ""))
        pos_did = str(pos_data.get("dealId", ""))
        if pos_epic == epic and pos_did not in bot_deal_ids:
            return {
                "status": "rejected",
                "reason": f"Non-bot position exists on {epic} (dealId={pos_did}). Cannot trade.",
            }
    for wo in working_orders:
        wo_data = wo.get("workingOrderData", wo)
        wo_market = wo.get("market") or wo.get("marketData") or {}
        wo_epic = str(wo_market.get("epic") or wo_data.get("epic") or "")
        if wo_epic == epic:
            return {
                "status": "rejected",
                "reason": f"Working order exists on {epic}. Cannot trade.",
            }

    # Entry drift check: the model proposes a price, execution must stay near the live quote.
    if requested_entry is not None and float(requested_entry) > 0:
        drift_limit = max(entry_price * 0.005, float(inst_details.get("tickSize") or 0) or 1e-9)
        drift = abs(float(requested_entry) - entry_price)
        if drift > drift_limit:
            return {
                "status": "rejected",
                "reason": (
                    f"Entry drift {drift:.6f} exceeds limit {drift_limit:.6f} "
                    f"(proposed {requested_entry}, live {entry_price})"
                ),
            }

    # Preflight
    valid, rejection, adjusted = validate_order_preflight(
        epic=epic,
        direction=direction,
        size=size,
        stop_level=stop_level,
        profit_level=profit_level,
        entry_price=entry_price,
        dealing_rules=dealing_rules,
        market_status=market_status,
        account_balance=account_balance,
        current_usage=usage,
        max_trades=max_trades,
        max_risk_pct=max_risk_pct,
        instrument_details=inst_details,
        is_scale_in=is_scale_in,
    )
    if not valid:
        return {"status": "rejected", "reason": rejection, "usage": usage}
    adjusted["spread"] = adjusted.get("spread", 0.0)

    # Submit order using documented Capital.com field names (profitLevel)
    order_payload = _capital_order_payload(
        epic=epic,
        direction=adjusted["direction"],
        size=adjusted["size"],
        stop_level=adjusted["stop_level"],
        profit_level=adjusted.get("profit_level"),
    )

    try:
        if hasattr(client, "create_position"):
            resp = client.create_position(**order_payload)
        elif hasattr(client, "open_position"):
            resp = client.open_position(
                epic=epic,
                direction=adjusted["direction"],
                size=adjusted["size"],
                stop_level=adjusted["stop_level"],
                profit_level=adjusted.get("profit_level"),
            )
        elif hasattr(client, "get"):
            from app.capital.orders import open_position as capital_open_position
            resp = capital_open_position(
                client,
                epic=epic,
                direction=adjusted["direction"],
                size=adjusted["size"],
                stop_level=adjusted["stop_level"],
                profit_level=adjusted.get("profit_level"),
            )
        elif hasattr(client, "request"):
            response = client.request("POST", "/api/v1/positions", json=order_payload)
            resp = response.json() if hasattr(response, "json") else response
        else:
            return {"status": "rejected", "reason": "Client does not support position creation"}
    except Exception as exc:
        # Never retry an ambiguous submit. Look for the order by reference later instead.
        log.warning("Order submission failed (%s)", type(exc).__name__)
        return {"status": "uncertain", "reason": f"Order submission error ({type(exc).__name__})"}

    if not isinstance(resp, dict):
        return {"status": "uncertain", "reason": "Unexpected response format from broker"}

    deal_reference = str(resp.get("dealReference", ""))
    if not deal_reference:
        return {"status": "uncertain", "reason": "No dealReference in broker response"}

    # Confirm
    confirm = _fetch_confirm(client, deal_reference)
    deal_status = str(confirm.get("dealStatus", confirm.get("status", ""))).upper()
    deal_id = _extract_affected_deal_id(confirm)
    fill_level = confirm.get("level", confirm.get("openLevel"))
    fill_size = confirm.get("size") or confirm.get("dealSize") or adjusted["size"]

    if deal_status == "ACCEPTED" and not deal_id:
        return {
            "status": "uncertain",
            "reason": "Broker accepted the order but no dealId was resolved from affectedDeals",
            "deal_reference": deal_reference,
            "confirm": confirm,
        }

    if deal_status == "ACCEPTED":
        ledger.record_open(
            deal_id=deal_id,
            deal_reference=deal_reference,
            epic=epic,
            direction=adjusted["direction"],
            size=float(fill_size),
            entry_price=float(fill_level or entry_price),
            stop_level=adjusted["stop_level"],
            limit_level=adjusted.get("profit_level"),
            timeframe=timeframe,
            reason=reason,
            confidence=confidence,
            parent_deal_id=parent_deal_id if is_scale_in else None,
            cycle_id=cycle_id,
            meeting_context=meeting_context,
        )
        return {
            "status": "filled",
            "deal_id": deal_id,
            "deal_reference": deal_reference,
            "epic": epic,
            "direction": adjusted["direction"],
            "size": float(fill_size),
            "entry_price": float(fill_level or entry_price),
            "stop_level": adjusted["stop_level"],
            "profit_level": adjusted.get("profit_level"),
            "trade_risk": adjusted.get("trade_risk"),
            "spread": adjusted.get("spread"),
            "reward_to_risk": adjusted.get("reward_to_risk"),
            "report": adjusted.get("report"),
        }
    elif deal_status == "REJECTED":
        reject_reason = confirm.get("reason", "Broker rejected order")
        return {
            "status": "rejected",
            "reason": str(reject_reason),
            "deal_reference": deal_reference,
            "confirm": confirm,
        }
    else:
        return {
            "status": "uncertain",
            "reason": f"Confirm status: {deal_status or 'unknown'}",
            "deal_reference": deal_reference,
            "confirm": confirm,
        }


def execute_modify_position(
    client: Any,
    ledger: BotLedger,
    deal_id: str,
    stop_level: float | None = None,
    profit_level: float | None = None,
    trailing_stop: bool | None = None,
    stop_distance: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Modify an open bot position's SL/TP via PUT /api/v1/positions/{dealId}."""
    if not ledger.is_bot_position(deal_id):
        return {"status": "rejected", "reason": f"Deal {deal_id} is not a bot position"}

    entry = ledger.get_position(deal_id)
    if entry is None or entry.get("status") != "OPEN":
        return {"status": "rejected", "reason": f"Deal {deal_id} is not currently open"}

    epic = str(entry.get("epic") or "")
    direction = str(entry.get("direction") or "").upper()
    size = float(entry.get("size") or 0.0)
    old_stop = entry.get("stop_level")
    old_limit = entry.get("limit_level")

    # A wider stop increases portfolio risk: recompute and enforce both hard limits.
    if stop_level is not None and size > 0:
        market_details = _get_market_snapshot(client, epic)
        if not market_details:
            return {"status": "rejected", "reason": f"Cannot fetch market details for {epic}"}
        dealing_rules = _get_dealing_rules(market_details)
        inst_details = _build_instrument_details(market_details, client)
        acct = _get_account_info(client)
        balance = acct.get("balance") if isinstance(acct.get("balance"), dict) else {}
        account_balance = float((balance or {}).get("balance") or 0.0)
        if account_balance <= 0:
            return {"status": "rejected", "reason": "Account balance unavailable"}

        try:
            broker_positions = _get_broker_positions(client)
        except RuntimeError as exc:
            log.warning("Broker modify preflight read failed (%s)", type(exc).__name__)
            return {"status": "rejected", "reason": "Cannot verify broker positions before modification"}
        ledger.reconcile(broker_positions)
        open_entries = ledger.get_open_positions()
        max_trades, max_risk_pct = load_hard_limits()
        account_currency = str(acct.get("currency") or "USD")

        if old_stop is None:
            return {"status": "rejected", "reason": "Cannot safely modify a position whose current stop is unknown"}

        risk_metadata = build_position_risk_metadata(
            client,
            open_entries,
            account_currency,
            int(getattr(getattr(client, "config", None), "quote_freshness_seconds", 90)),
        )
        active_metadata = active_risk_metadata(open_entries, risk_metadata)
        if not all(item.get("reliable") for item in active_metadata.values()):
            return {"status": "rejected", "reason": "Existing bot risk cannot be valued reliably in account currency"}

        def _stop_risk(stop: float) -> float:
            entry_px = float(entry.get("entry_price") or 0.0)
            stop_px = float(stop)
            if direction == "BUY":
                loss_dist = max(0.0, entry_px - stop_px)
            elif direction == "SELL":
                loss_dist = max(0.0, stop_px - entry_px)
            else:
                loss_dist = abs(entry_px - stop_px)
            meta = risk_metadata.get(deal_id) or {}
            lot = float(meta.get("lot_size") or inst_details.get("lotSize") or 0)
            scale = float(meta.get("scaling_factor") or inst_details.get("scalingFactor") or 0)
            fx = float(meta.get("fx_rate") or 0)
            if lot <= 0 or scale <= 0 or fx <= 0:
                raise ValueError("missing account-currency risk conversion")
            return loss_dist * size * lot * scale * fx
        new_stop_price = float(stop_level)
        # Stop side must stay valid against live market quote for the position direction.
        entry_price = float(entry.get("entry_price") or 0.0)
        bid_px = float(inst_details.get("bid") or 0.0)
        ask_px = float(inst_details.get("ask") or 0.0)
        if direction == "BUY" and bid_px > 0 and new_stop_price >= bid_px:
            return {"status": "rejected", "reason": "BUY stop would sit at/above the market"}
        if direction == "SELL" and ask_px > 0 and new_stop_price <= ask_px:
            return {"status": "rejected", "reason": "SELL stop would sit at/below the market"}

        min_dist = _rule_distance(dealing_rules.get("minStopOrProfitDistance"), float(inst_details.get("bid") or entry_price), inst_details)
        max_dist = _rule_distance(dealing_rules.get("maxStopOrProfitDistance"), float(inst_details.get("bid") or entry_price), inst_details)
        stop_distance_price = abs(float(inst_details.get("bid") or entry_price) - new_stop_price)
        if min_dist is not None and stop_distance_price < min_dist:
            return {"status": "rejected", "reason": f"Stop distance {stop_distance_price:.8f} below broker minimum {min_dist:.8f}"}
        if max_dist is not None and stop_distance_price > max_dist:
            return {"status": "rejected", "reason": f"Stop distance {stop_distance_price:.8f} above broker maximum {max_dist:.8f}"}

        current_risk_old = _stop_risk(float(old_stop))
        current_risk_new = _stop_risk(new_stop_price)
        delta = current_risk_new - current_risk_old
        if delta > 0:
            usage = get_current_usage(
                broker_positions,
                open_entries,
                account_balance,
                risk_metadata=risk_metadata or None,
            )
            # Existing usage already includes the old stop risk; add only the increase.
            allowed, limit_reason = check_risk_delta(
                current_total_risk=float(usage.get("total_risk", 0.0)),
                risk_delta=delta,
                account_balance=account_balance,
                max_risk_pct=max_risk_pct,
            )
            if not allowed:
                return {"status": "rejected", "reason": limit_reason}

    modify_payload: dict[str, Any] = {}
    if stop_level is not None:
        modify_payload["stopLevel"] = float(stop_level)
    if profit_level is not None:
        # Documented field name for TP on PUT /positions/{dealId}
        modify_payload["profitLevel"] = float(profit_level)
    if trailing_stop is not None:
        modify_payload["trailingStop"] = bool(trailing_stop)
    if stop_distance is not None:
        modify_payload["stopDistance"] = float(stop_distance)

    if not modify_payload:
        return {"status": "rejected", "reason": "No modification parameters provided"}

    try:
        if hasattr(client, "update_position"):
            resp = client.update_position(deal_id, **modify_payload)
        elif hasattr(client, "modify_position"):
            resp = client.modify_position(
                deal_id=deal_id,
                stop_level=stop_level,
                profit_level=profit_level,
                trailing_stop=trailing_stop,
                stop_distance=stop_distance,
            )
        elif hasattr(client, "get"):
            from app.capital.orders import modify_position as capital_modify_position
            resp = capital_modify_position(
                client,
                deal_id=deal_id,
                stop_level=stop_level,
                profit_level=profit_level,
                trailing_stop=trailing_stop,
                stop_distance=stop_distance,
            )
        elif hasattr(client, "request"):
            response = client.request("PUT", f"/api/v1/positions/{deal_id}", json=modify_payload)
            resp = response.json() if hasattr(response, "json") else response
        else:
            return {"status": "rejected", "reason": "Client does not support position modification"}
    except Exception as exc:
        log.warning("Modify submission failed (%s)", type(exc).__name__)
        return {"status": "uncertain", "reason": f"Modify submission error ({type(exc).__name__})"}

    if not isinstance(resp, dict):
        return {"status": "uncertain", "reason": "Unexpected response from broker"}

    deal_reference = str(resp.get("dealReference", ""))
    if not deal_reference:
        return {"status": "uncertain", "reason": "No dealReference in broker mutation response"}
    confirm = _fetch_confirm(client, deal_reference)
    deal_status = str(confirm.get("dealStatus", confirm.get("status", ""))).upper()

    if deal_status in ("ACCEPTED", "AMENDED", "CLOSED"):
        ledger.record_modify(
            deal_id=deal_id,
            new_stop=stop_level if stop_level is not None else old_stop,
            new_limit=profit_level if profit_level is not None else old_limit,
            reason=reason,
        )
        return {
            "status": "filled",
            "deal_id": deal_id,
            "stop_level": stop_level if stop_level is not None else old_stop,
            "profit_level": profit_level if profit_level is not None else old_limit,
            "trailing_stop": trailing_stop,
            "reason": reason,
        }
    elif deal_status == "REJECTED":
        return {
            "status": "rejected",
            "reason": confirm.get("reason", "Broker rejected modification"),
            "confirm": confirm,
        }
    else:
        return {
            "status": "uncertain",
            "reason": f"Modify confirm status: {deal_status}",
            "confirm": confirm,
        }


def execute_close_position(
    client: Any,
    ledger: BotLedger,
    deal_id: str,
    reason: str = "",
) -> dict[str, Any]:
    """Close a bot position via DELETE /api/v1/positions/{dealId}."""
    if not ledger.is_bot_position(deal_id):
        return {"status": "rejected", "reason": f"Deal {deal_id} is not a bot position"}

    entry = ledger.get_position(deal_id)
    if entry is None or entry.get("status") != "OPEN":
        return {"status": "rejected", "reason": f"Deal {deal_id} is not currently open"}

    try:
        if hasattr(client, "close_position"):
            resp = client.close_position(deal_id)
        elif hasattr(client, "delete_position"):
            resp = client.delete_position(deal_id)
        elif hasattr(client, "get"):
            from app.capital.orders import close_position as capital_close_position
            resp = capital_close_position(client, deal_id)
        elif hasattr(client, "request"):
            response = client.request("DELETE", f"/api/v1/positions/{deal_id}")
            resp = response.json() if hasattr(response, "json") else response
        else:
            return {"status": "rejected", "reason": "Client does not support position close"}
    except Exception as exc:
        log.warning("Close submission failed (%s)", type(exc).__name__)
        return {"status": "uncertain", "reason": f"Close submission error ({type(exc).__name__})"}

    if not isinstance(resp, dict):
        return {"status": "uncertain", "reason": "Unexpected response from broker"}

    deal_reference = str(resp.get("dealReference", ""))
    if not deal_reference:
        return {"status": "uncertain", "reason": "No dealReference in broker mutation response"}
    confirm = _fetch_confirm(client, deal_reference)
    deal_status = str(confirm.get("dealStatus", confirm.get("status", ""))).upper()

    if deal_status in ("ACCEPTED", "AMENDED", "CLOSED"):
        close_price = confirm.get("level") or confirm.get("closeLevel")
        profit = confirm.get("profit")
        ledger.record_close(
            deal_id=deal_id,
            close_price=float(close_price) if close_price is not None else None,
            profit=float(profit) if profit is not None else None,
            close_reason=reason,
        )
        return {
            "status": "filled",
            "deal_id": deal_id,
            "close_price": close_price,
            "profit": profit,
            "reason": reason,
        }
    elif deal_status == "REJECTED":
        return {
            "status": "rejected",
            "reason": confirm.get("reason", "Broker rejected close"),
            "confirm": confirm,
        }
    else:
        return {
            "status": "uncertain",
            "reason": f"Close confirm status: {deal_status}",
            "confirm": confirm,
        }


def execute_reverse_position(
    client: Any,
    ledger: BotLedger,
    config: Any,
    deal_id: str,
    new_epic: str,
    new_direction: str,
    new_size: float,
    new_stop: float,
    new_profit: float | None,
    timeframe: str = "",
    reason: str = "",
    confidence: float | None = None,
) -> dict[str, Any]:
    """Close existing position, verify flat, then open in new direction."""
    old_position = ledger.get_position(deal_id)
    if old_position is None or old_position.get("status") != "OPEN":
        return {"status": "rejected", "reason": f"Deal {deal_id} is not currently open"}
    old_direction = str(old_position.get("direction") or "").upper()
    requested_direction = str(new_direction or "").upper()
    if requested_direction not in {"BUY", "SELL"} or requested_direction == old_direction:
        return {
            "status": "rejected",
            "reason": f"Reversal direction must be opposite to existing {old_direction} position",
        }

    # Step 1: Close old position
    close_result = execute_close_position(client, ledger, deal_id, reason=f"Reversal: {reason}")
    if close_result["status"] != "filled":
        return {
            "status": close_result["status"],
            "reason": f"Reversal failed at close: {close_result.get('reason', 'unknown')}",
            "close_result": close_result,
            "open_result": None,
        }

    # Step 2: Verify flat on this epic
    old_entry = ledger.get_position(deal_id)
    epic = new_epic or (old_entry.get("epic") if old_entry else new_epic)

    broker_positions = _get_broker_positions(client)
    bot_entries = ledger.get_open_positions()
    bot_ids = {str(e.get("deal_id")) for e in bot_entries}
    from app.trading.risk import position_deal_id, position_epic

    for bp in broker_positions:
        pos_did = position_deal_id(bp)
        if position_epic(bp) == epic and pos_did in bot_ids:
            return {
                "status": "rejected",
                "reason": f"Reversal: bot still has open position on {epic} after close",
                "close_result": close_result,
                "open_result": None,
            }

    # Step 3: Open new position on the opposite side
    open_result = execute_open_position(
        client=client,
        ledger=ledger,
        config=config,
        epic=epic,
        direction=new_direction,
        size=new_size,
        stop_level=new_stop,
        profit_level=new_profit,
        timeframe=timeframe,
        reason=f"Reversal: {reason}",
        confidence=confidence,
        cycle_id=str(old_position.get("cycle_id") or "") or None,
        meeting_context={
            "type": "reversal",
            "reversed_from_deal_id": deal_id,
            "reversal_reason": reason,
            "original_meeting": old_position.get("meeting_context") or {},
        },
    )

    if open_result["status"] != "filled":
        log.warning(
            "Reversal: close succeeded but new entry failed on %s: %s",
            epic,
            open_result.get("reason"),
        )
        # The first leg is real: report a partial failure instead of a plain rejection.
        return {
            "status": "partial_failure",
            "reason": (
                f"Leg 1 closed deal {deal_id}, but the new {new_direction} entry failed: "
                f"{open_result.get('reason')}"
            ),
            "close_result": close_result,
            "open_result": open_result,
        }

    return {
        "status": "filled",
        "close_result": close_result,
        "open_result": open_result,
        "reason": reason,
    }
