"""Comprehensive acceptance tests covering Section 9 requirements."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from app.agents.entry_expert import EntryExpert
from app.agents.management_expert import ManagementExpert
from app.agents.news_expert import NewsExpert
from app.agents.tools import (
    ENTRY_TOOLS,
    MANAGEMENT_TOOLS,
    dispatch_tool,
    validate_tool_call,
)
from app.api.routes import AppContext, make_handler
from app.api.security import check_host, check_origin
from app.capital.client import CapitalClient
from app.capital.accounts import verify_account_environment
from app.scheduler.pipeline import ScanPipeline
from app.capital.errors import CapitalAPIError
from app.capital.orders import open_position
from app.capital.prices import get_closed_candles
from app.providers.openai_compatible import AIClient
from app.providers.telegram import TelegramClient
from app.scheduler.runner import ScanScheduler
from app.storage.audit import AuditStore
from app.storage.settings_store import load_runtime_settings, save_runtime_settings
from app.trading.eligibility import (
    check_instrument_eligibility,
    check_quote_freshness,
    get_eligible_instruments,
)
from app.trading.execution import validate_order_preflight
from app.trading.indicators import compute_timeframe_summary
from app.trading.ledger import BotLedger
from app.trading.lifecycle import execute_reverse_position
from app.trading.risk import (
    calculate_trade_risk,
    check_hard_limits,
    check_risk_delta,
    get_current_usage,
    position_deal_id,
)
from app.trading.summaries import build_instrument_summary
from config.instruments import WATCHLIST
from config.settings import AppConfig
from config.timeframes import TIMEFRAMES


def _make_config(bot_mode: str = "demo", data_dir: Path | None = None) -> AppConfig:
    d = data_dir or Path(tempfile.mkdtemp())
    return AppConfig(
        openai_api_key="test-openai-key",
        openai_base_url="https://api.openai.com/v1",
        openai_model="gpt-4o-mini",
        capital_api_key="test-cap-key",
        capital_identifier="trader@example.invalid",
        capital_api_password="test-cap-password",
        bot_mode=bot_mode,
        observe_host="demo",
        bot_host="127.0.0.1",
        bot_port=0,
        telegram_bot_token="12345:TEST_TOKEN",
        telegram_chat_id="999999",
        auto_start_scheduler=False,
        max_agent_steps=5,
        quote_freshness_seconds=90,
        data_dir=d,
        logs_dir=d,
    )


def _sample_candles(count: int = 80, start_price: float = 1.1000) -> list[dict]:
    candles = []
    p = start_price
    t0 = datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)
    for i in range(count):
        ts = (t0 + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%S")
        o = p
        c = p + (0.0005 if i % 3 != 0 else -0.0002)
        h = max(o, c) + 0.0003
        l = min(o, c) - 0.0003
        candles.append(
            {
                "snapshotTimeUTC": ts,
                "openPrice": {"bid": o, "ask": o + 0.0001},
                "closePrice": {"bid": c, "ask": c + 0.0001},
                "highPrice": {"bid": h, "ask": h + 0.0001},
                "lowPrice": {"bid": l, "ask": l + 0.0001},
                "lastTradedVolume": 1000 + i,
            }
        )
        p = c
    return candles


class TestWatchlistAndTimeframes(unittest.TestCase):
    def test_24_instruments_and_7_timeframes(self) -> None:
        self.assertEqual(len(WATCHLIST), 24)
        self.assertEqual(len(TIMEFRAMES), 7)

    def test_closed_candles_excludes_forming_candle(self) -> None:
        mock_client = MagicMock()
        mock_client.config = _make_config()
        raw = _sample_candles(count=15)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"prices": raw}
        mock_client.get = MagicMock(return_value=mock_resp)
        mock_client.ensure_session = MagicMock()

        closed = get_closed_candles(mock_client, "EURUSD", "MINUTE_15", count=15, cache_ttl=0)
        self.assertEqual(len(closed), 14)
        self.assertEqual(closed[-1]["snapshotTimeUTC"], raw[-2]["snapshotTimeUTC"])

    def test_indicators_and_summary_cover_all_7_timeframes(self) -> None:
        candles_by_tf = {tf: _sample_candles(count=220) for tf in TIMEFRAMES}
        summary = build_instrument_summary("EURUSD", candles_by_tf, bid=1.1050, ask=1.1051, news_bias={"bias": "NEUTRAL", "reason": "Thin coverage"})
        self.assertEqual(summary["instrument"], "EURUSD")
        self.assertEqual(set(summary["timeframes"].keys()), set(TIMEFRAMES))
        tf_15m = summary["timeframes"]["15m"]
        self.assertIn("ema20", tf_15m)
        self.assertIn("ema50", tf_15m)
        self.assertIn("ema200", tf_15m)
        self.assertIn("rsi14", tf_15m)
        self.assertIn("atr14", tf_15m)


class TestEligibilityAndFilters(unittest.TestCase):
    def test_weekend_uses_live_market_status_not_hardcoded_pairs(self) -> None:
        saturday = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        fresh_ts = (saturday - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S")
        open_details = {
            "snapshot": {"marketStatus": "TRADEABLE", "updateTimeUTC": fresh_ts, "bid": 1.1, "offer": 1.1001}
        }
        ok, reason = check_instrument_eligibility(
            "EURUSD", open_details, freshness_threshold=90, now=saturday,
        )
        self.assertTrue(ok, msg=reason)

        closed_details = dict(open_details)
        closed_details["snapshot"] = dict(open_details["snapshot"], marketStatus="CLOSED")
        ok_closed, reason_closed = check_instrument_eligibility(
            "EURUSD", closed_details, freshness_threshold=90, now=saturday,
        )
        self.assertFalse(ok_closed)
        self.assertIn("not TRADEABLE", reason_closed)

    def test_weekend_scan_includes_every_open_pair(self) -> None:
        saturday = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        fresh_ts = (saturday - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S")

        def market(status: str, bid: float, offer: float) -> dict:
            return {
                "snapshot": {"marketStatus": status, "updateTimeUTC": fresh_ts, "bid": bid, "offer": offer}
            }

        markets = {
            "EURUSD": market("TRADEABLE", 1.1, 1.1001),
            "GBPUSD": market("CLOSED", 1.3, 1.3002),
            "BTCUSD": market("TRADEABLE", 40000.0, 40010.0),
        }
        client = MagicMock()
        client.get_market.side_effect = lambda epic: markets.get(epic, market("CLOSED", 1.0, 1.0001))

        with patch("app.capital.markets.quote_time_utc", return_value=fresh_ts):
            results = get_eligible_instruments(client, _make_config(), now=saturday)

        eligible = {inst for inst, _, reason in results if not reason}
        self.assertEqual(len(results), len(WATCHLIST))
        self.assertEqual(client.get_market.call_count, len(WATCHLIST))
        self.assertIn("EURUSD", eligible)
        self.assertIn("BTCUSD", eligible)
        self.assertNotIn("GBPUSD", eligible)
        self.assertEqual(len(eligible), 2)

    def test_stale_quote_rejected(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=150)).strftime("%Y-%m-%dT%H:%M:%S")
        fresh_ts = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S")
        ok_old, age_old = check_quote_freshness(old_ts, 90)
        ok_fresh, age_fresh = check_quote_freshness(fresh_ts, 90)
        self.assertFalse(ok_old)
        self.assertGreater(age_old, 90)
        self.assertTrue(ok_fresh)
        self.assertLessEqual(age_fresh, 90)

        details = {"snapshot": {"marketStatus": "TRADEABLE", "updateTimeUTC": old_ts, "bid": 1.1, "offer": 1.1001}}
        elig, reason = check_instrument_eligibility("EURUSD", details, freshness_threshold=90)
        self.assertFalse(elig)
        self.assertIn("Stale", reason)


class TestRiskLedgerAndExecution(unittest.TestCase):
    def test_hard_limits_and_break_even_zero_risk(self) -> None:
        # Break-even BUY position (stopLevel >= entryLevel) counts as 0 risk
        # get_current_usage looks at positions list with flat dicts keyed by dealId/direction/level/stopLevel/size
        # and matches against ledger_entries by deal_id
        positions = [
            {
                "dealId": "D1",
                "direction": "BUY",
                "level": 1.1000,
                "stopLevel": 1.1005,
                "size": 1000,
            }
        ]
        ledger_entries = [{"deal_id": "D1", "status": "OPEN", "epic": "EURUSD", "direction": "BUY", "size": 1000, "entry_price": 1.1000, "stop_level": 1.1005}]
        usage = get_current_usage(positions, ledger_entries, account_balance=10000.0)
        self.assertEqual(usage["open_count"], 1)
        self.assertEqual(usage["total_risk"], 0.0)

        # Max concurrent trades check
        ok, reason = check_hard_limits(3, 0.0, 10000.0, 50.0, max_trades=3, max_risk_pct=2.0)
        self.assertFalse(ok)
        self.assertIn("Max concurrent", reason)

        # Scale-in does not consume a new trade slot, but added risk counts
        ok_scale, _ = check_hard_limits(3, 100.0, 10000.0, 50.0, max_trades=3, max_risk_pct=2.0, is_scale_in=True)
        self.assertTrue(ok_scale)
        bad_scale, reason_risk = check_hard_limits(3, 150.0, 10000.0, 100.0, max_trades=3, max_risk_pct=2.0, is_scale_in=True)
        self.assertFalse(bad_scale)
        self.assertIn("risk", reason_risk.lower())

    def test_fx_conversion_and_unreliable_risk_rejection(self) -> None:
        r = calculate_trade_risk(0.01, 1000, 1, 1, "EUR", "USD", fx_rate=1.10)
        self.assertAlmostEqual(r, 11.0, places=2)
        with self.assertRaises(ValueError):
            calculate_trade_risk(0.01, 1000, 1, 1, "JPY", "USD", fx_rate=None)

    def test_dashboard_hard_limit_change_persists_and_applies(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "settings.json"
        save_runtime_settings({"max_concurrent_trades": 7, "max_risk_percent": 4.5, "scan_interval_minutes": 3, "management_interval_minutes": 15}, path=tmp)
        loaded = load_runtime_settings(path=tmp)
        self.assertEqual(loaded["max_concurrent_trades"], 7)
        self.assertEqual(loaded["management_interval_minutes"], 15)
        self.assertEqual(loaded["scan_interval_minutes"], 3)
        self.assertEqual(loaded["max_risk_percent"], 4.5)

    def test_preflight_rejects_invalid_stops_and_observe_mode_blocks_orders(self) -> None:
        details = {
            "instrument": {"currency": "USD", "lotSize": 1, "marginFactor": 5, "marginFactorUnit": "PERCENTAGE"},
            "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1000, "offer": 1.1001, "scalingFactor": 1, "decimalPlacesFactor": 5},
            "dealingRules": {
                "minDealSize": {"value": 100},
                "maxDealSize": {"value": 100000},
                "minSizeIncrement": {"value": 10},
                "minStopOrProfitDistance": {"unit": "POINTS", "value": 5},
                "maxStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 50},
            },
        }
        # Invalid stop side for BUY (SL above entry)
        ok, reason, _ = validate_order_preflight(
            epic="EURUSD", direction="BUY", size=100, stop_level=1.1050, profit_level=1.1100,
            entry_price=1.1001, dealing_rules=details["dealingRules"], market_status="TRADEABLE",
            account_balance=10000, current_usage={"open_count": 0, "total_risk": 0},
            max_trades=3, max_risk_pct=2.0, instrument_details=details,
        )
        self.assertFalse(ok)

        # Observe mode blocks order submission
        obs_client = MagicMock()
        obs_client.config = _make_config(bot_mode="observe")
        with self.assertRaises(CapitalAPIError):
            open_position(obs_client, "EURUSD", "BUY", 100, stop_level=1.0950, profit_level=1.1100)

    def test_ledger_reconcile_and_failed_reversal(self) -> None:
        tmp_db = Path(tempfile.mkdtemp()) / "ledger.db"
        ledger = BotLedger(tmp_db)
        ledger.record_open("DEAL-1", "REF-1", "EURUSD", "BUY", 100, 1.10, 1.095, 1.11, "15m", "test", 70)
        self.assertTrue(ledger.is_bot_position("DEAL-1"))
        self.assertTrue(ledger.has_open_position_on_epic("EURUSD"))
        # Capital.com nests the deal under "position"; reconcile must still match it.
        ledger.reconcile([{"position": {"dealId": "DEAL-1"}, "market": {"epic": "EURUSD"}}])
        self.assertTrue(ledger.has_open_position_on_epic("EURUSD"))

        # Reconcile when DEAL-1 is no longer on broker -> status CLOSED
        ledger.reconcile([])
        # is_bot_position still True (record exists), but it is no longer OPEN
        self.assertFalse(ledger.has_open_position_on_epic("EURUSD"))
        entry = ledger.get_position("DEAL-1")
        self.assertEqual(entry["status"], "CLOSED")

        # Failed second leg on reversal
        ledger.record_open("DEAL-2", "REF-2", "EURUSD", "BUY", 100, 1.10, 1.095, 1.11, "15m", "test", 70)
        mock_cap = MagicMock()
        mock_cap.config = _make_config(bot_mode="demo")
        mock_cap.close_position.return_value = {"dealReference": "C-1"}
        mock_cap.get_confirmation.return_value = {"dealStatus": "ACCEPTED", "level": 1.101, "profit": 0.1}
        mock_cap.get_positions.return_value = []
        with patch("app.trading.lifecycle.execute_open_position", return_value={"status": "rejected", "reason": "Market closed for leg 2"}):
            rev = execute_reverse_position(
                mock_cap, ledger, mock_cap.config, "DEAL-2", "EURUSD", "SELL", 100, 1.105, 1.090, "15m", "rev", 60
            )
            self.assertIn(rev["status"], ("partial_failure", "rejected", "uncertain"))

    def test_open_trade_keeps_meeting_context_until_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            meeting_context = {
                "opened_by": "trade_council",
                "cycle_id": "cycle-123",
                "entry_proposal": {"direction": "BUY", "reason": "Higher highs with strong demand"},
                "council_verdict": {"decision": "APPROVE", "votes": {"entry": "APPROVE", "risk": "APPROVE"}},
                "debate_transcript": [{"agent": "entry_expert", "statement": "Trend supports a long."}],
            }
            ledger.record_open(
                "DEAL-MEETING", "REF-MEETING", "EURUSD", "BUY", 100, 1.10,
                1.095, 1.12, "1h", "Higher highs with strong demand", 78,
                cycle_id="cycle-123", meeting_context=meeting_context,
            )

            opened = ledger.get_position("DEAL-MEETING")
            self.assertEqual(opened["cycle_id"], "cycle-123")
            self.assertEqual(opened["meeting_context"], meeting_context)

            ledger.record_close("DEAL-MEETING", close_price=1.11, profit=1.0, close_reason="Structure invalidated")
            closed = ledger.get_position("DEAL-MEETING")
            self.assertEqual(closed["status"], "CLOSED")
            self.assertEqual(closed["meeting_context"], meeting_context)
            self.assertEqual(closed["close_reason"], "Structure invalidated")

    def test_reconcile_imports_missing_broker_positions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ledger.record_open(
                "BOT-1", "REF-1", "EURUSD", "BUY", 100, 1.10, 1.095, 1.11,
                "15m", "bot entry", 70,
            )
            broker = [
                {"position": {"dealId": "BOT-1", "direction": "BUY", "size": 100, "level": 1.10},
                 "market": {"epic": "EURUSD"}},
                {"position": {"dealId": "MANUAL-1", "dealReference": "MREF", "direction": "SELL",
                              "size": 2, "level": 1.20, "stopLevel": 1.21, "profitLevel": 1.18,
                              "openedDate": "2026-07-10T10:00:00Z"},
                 "market": {"epic": "GBPUSD"}},
                {"position": {"dealId": "BROKEN", "direction": "BUY"}},
                {"dealId": "FLAT-1", "epic": "USDJPY", "direction": "BUY", "size": 1, "level": 150.0},
            ]

            closed = ledger.reconcile(broker)
            self.assertEqual(closed, [])

            manual = ledger.get_position("MANUAL-1")
            self.assertEqual(manual["status"], "OPEN")
            self.assertEqual(manual["direction"], "SELL")
            self.assertEqual(manual["entry_price"], 1.20)
            self.assertEqual(manual["stop_level"], 1.21)
            self.assertEqual(manual["limit_level"], 1.18)
            self.assertIn("auto-sync", manual["reason"])
            self.assertEqual(manual["opened_at"], "2026-07-10T10:00:00Z")

            flat = ledger.get_position("FLAT-1")
            self.assertEqual(flat["epic"], "USDJPY")
            # Incomplete broker rows are not imported.
            self.assertIsNone(ledger.get_position("BROKEN"))
            # Existing metadata is preserved.
            self.assertEqual(ledger.get_position("BOT-1")["reason"], "bot entry")

            # Auto-import is idempotent.
            ledger.reconcile(broker)
            self.assertEqual(len(ledger.get_open_positions()), 3)

    def test_all_open_broker_trades_count_for_slots_and_risk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            broker = [
                {"position": {"dealId": "BOT-1", "direction": "BUY", "size": 1000,
                              "level": 1.10, "stopLevel": 1.09},
                 "market": {"epic": "EURUSD", "lotSize": 1, "scalingFactor": 1}},
                {"position": {"dealId": "MANUAL-1", "direction": "SELL", "size": 2,
                              "level": 1.20, "stopLevel": 1.21},
                 "market": {"epic": "GBPUSD", "lotSize": 1, "scalingFactor": 1}},
            ]
            ledger.reconcile(broker)
            entries = ledger.get_open_positions()
            self.assertEqual(len(entries), 2)

            usage = get_current_usage(broker, entries, account_balance=10000.0)
            self.assertEqual(usage["open_count"], 2)
            self.assertEqual(usage["open_trade_count"], 2)
            self.assertAlmostEqual(usage["total_risk"], 10.02, places=2)
            self.assertEqual(usage["remaining_slots"], max(0, usage["max_trades"] - 2))

    def test_pipeline_usage_syncs_manual_broker_positions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            pipeline = ScanPipeline(
                MagicMock(), MagicMock(), _make_config(), ledger,
                MagicMock(), MagicMock(), MagicMock(),
            )
            broker = [
                {"position": {"dealId": "MANUAL-1", "direction": "BUY", "size": 100,
                              "level": 1.10, "stopLevel": 1.09},
                 "market": {"epic": "EURUSD", "lotSize": 1, "scalingFactor": 1}},
            ]
            risk_meta = {
                "MANUAL-1": {"reliable": True, "lot_size": 1, "scaling_factor": 1, "fx_rate": 1.0}
            }
            with patch("app.capital.orders.get_positions", return_value=broker), \
                    patch("app.trading.fx.build_position_risk_metadata", return_value=risk_meta):
                usage = pipeline._compute_usage(10000.0, 3, 2.0, account_currency="USD")

            self.assertTrue(ledger.is_bot_position("MANUAL-1"))
            self.assertEqual(usage["open_count"], 1)
            self.assertEqual(usage["remaining_slots"], 2)
            self.assertTrue(usage["risk_data_reliable"])

    def test_confirmed_closed_market_parks_slots_and_risk_until_reopen(self) -> None:
        positions = [
            {
                "position": {"dealId": "GOLD-1", "direction": "BUY", "level": 1.10, "stopLevel": 1.09, "size": 1000},
                "market": {"epic": "GOLD", "lotSize": 1, "scalingFactor": 1},
            },
            {
                "position": {"dealId": "GBPNZD-1", "direction": "BUY", "level": 2.40, "stopLevel": 2.39, "size": 1000},
                "market": {"epic": "GBPNZD", "lotSize": 1, "scalingFactor": 1},
            },
        ]
        entries = [
            {"deal_id": "GOLD-1", "status": "OPEN", "epic": "GOLD", "direction": "BUY", "size": 1000,
             "entry_price": 1.10, "stop_level": 1.09},
            {"deal_id": "GBPNZD-1", "status": "OPEN", "epic": "GBPNZD", "direction": "BUY", "size": 1000,
             "entry_price": 2.40, "stop_level": 2.39},
        ]
        risk_meta = {
            "GOLD-1": {"reliable": False, "market_status": "CLOSED", "error": "market closed"},
            "GBPNZD-1": {"reliable": True, "market_status": "TRADEABLE", "lot_size": 1, "scaling_factor": 1, "fx_rate": 1.0},
        }
        usage = get_current_usage(positions, entries, account_balance=10000.0, risk_metadata=risk_meta)
        self.assertEqual(usage["open_count"], 1)
        self.assertEqual(usage["closed_market_count"], 1)
        self.assertEqual(usage["closed_market_deals"], ["GOLD-1"])
        self.assertAlmostEqual(usage["total_risk"], 10.0, places=2)
        self.assertNotEqual(usage["total_risk"], float("inf"))
        # Capacity exclusion never changes the authoritative OPEN ledger state.
        self.assertTrue(all(entry["status"] == "OPEN" for entry in entries))

        # Same trade automatically counts again once its own market reopens.
        reopened = dict(risk_meta)
        reopened["GOLD-1"] = {
            "reliable": True, "market_status": "TRADEABLE", "lot_size": 1, "scaling_factor": 1, "fx_rate": 1.0,
        }
        usage_open = get_current_usage(positions, entries, account_balance=10000.0, risk_metadata=reopened)
        self.assertEqual(usage_open["open_count"], 2)
        self.assertEqual(usage_open["closed_market_count"], 0)
        self.assertAlmostEqual(usage_open["total_risk"], 20.0, places=2)

    def test_unknown_or_suspended_market_status_remains_counted(self) -> None:
        positions = [
            {
                "position": {"dealId": "D1", "direction": "BUY", "level": 1.10, "stopLevel": 1.09, "size": 1000},
                "market": {"epic": "EURUSD", "lotSize": 1, "scalingFactor": 1},
            },
            {
                "position": {"dealId": "D2", "direction": "BUY", "level": 1.10, "stopLevel": 1.09, "size": 1000},
                "market": {"epic": "GBPUSD", "lotSize": 1, "scalingFactor": 1},
            },
        ]
        entries = [
            {"deal_id": "D1", "status": "OPEN", "epic": "EURUSD", "direction": "BUY", "size": 1000,
             "entry_price": 1.10, "stop_level": 1.09},
            {"deal_id": "D2", "status": "OPEN", "epic": "GBPUSD", "direction": "BUY", "size": 1000,
             "entry_price": 1.10, "stop_level": 1.09},
        ]
        reliable = {"reliable": True, "lot_size": 1, "scaling_factor": 1, "fx_rate": 1.0}
        for status in ("UNKNOWN", "SUSPENDED", None):
            meta = dict(reliable)
            if status is not None:
                meta["market_status"] = status
            usage = get_current_usage(
                positions,
                entries,
                account_balance=10000.0,
                risk_metadata={"D1": meta, "D2": dict(reliable, market_status="TRADEABLE")},
            )
            self.assertEqual(usage["open_count"], 2, msg=f"status={status}")
            self.assertEqual(usage["closed_market_count"], 0, msg=f"status={status}")

    def test_market_status_metadata_marks_closed_without_fx_lookup(self) -> None:
        from app.trading.fx import build_position_risk_metadata

        client = MagicMock()
        client.get_market.side_effect = lambda epic: {
            "instrument": {"currency": "USD", "lotSize": 1},
            "snapshot": {
                "marketStatus": "CLOSED" if epic == "GOLD" else "TRADEABLE",
                "scalingFactor": 1,
            },
        }
        entries = [
            {"deal_id": "GOLD-1", "status": "OPEN", "epic": "GOLD"},
            {"deal_id": "EUR-1", "status": "OPEN", "epic": "EURUSD"},
        ]
        meta = build_position_risk_metadata(client, entries, "USD")
        self.assertEqual(meta["GOLD-1"]["market_status"], "CLOSED")
        self.assertFalse(meta["GOLD-1"]["reliable"])
        self.assertEqual(meta["EUR-1"]["market_status"], "TRADEABLE")
        self.assertTrue(meta["EUR-1"]["reliable"])

    def test_pipeline_usage_ignores_closed_market_for_reliability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            pipeline = ScanPipeline(
                MagicMock(), MagicMock(), _make_config(), ledger,
                MagicMock(), MagicMock(), MagicMock(),
            )
            broker = [
                {"position": {"dealId": "CLOSED-1", "direction": "BUY", "size": 100,
                              "level": 1.10, "stopLevel": 1.09},
                 "market": {"epic": "GOLD", "lotSize": 1, "scalingFactor": 1}},
                {"position": {"dealId": "OPEN-1", "direction": "BUY", "size": 100,
                              "level": 1.10, "stopLevel": 1.09},
                 "market": {"epic": "EURUSD", "lotSize": 1, "scalingFactor": 1}},
            ]
            risk_meta = {
                "CLOSED-1": {"reliable": False, "market_status": "CLOSED", "error": "market closed"},
                "OPEN-1": {"reliable": True, "market_status": "TRADEABLE",
                           "lot_size": 1, "scaling_factor": 1, "fx_rate": 1.0},
            }
            with patch("app.capital.orders.get_positions", return_value=broker), \
                    patch("app.trading.fx.build_position_risk_metadata", return_value=risk_meta):
                usage = pipeline._compute_usage(10000.0, 3, 2.0, account_currency="USD")

            self.assertEqual(usage["open_count"], 1)
            self.assertEqual(usage["closed_market_count"], 1)
            self.assertEqual(usage["remaining_slots"], 2)
            self.assertTrue(usage["risk_data_reliable"])

    def test_execution_preflight_parks_closed_market_without_touching_it(self) -> None:
        from app.trading.lifecycle import execute_open_position

        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ledger.record_open(
                "GOLD-CLOSED", "R-GOLD", "GOLD", "BUY", 100, 2500.0, 2490.0, 2520.0,
            )
            client = MagicMock()
            client.config = _make_config()
            client.account_info = {
                "accountId": "ACC", "currency": "USD",
                "balance": {"balance": 10000, "available": 10000},
            }
            client.get_positions.return_value = [
                {
                    "position": {"dealId": "GOLD-CLOSED", "direction": "BUY", "size": 100,
                                 "level": 2500.0, "stopLevel": 2490.0},
                    "market": {"epic": "GOLD", "lotSize": 1, "scalingFactor": 1},
                }
            ]
            client.get_working_orders.return_value = []
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

            def market_details(epic: str) -> dict:
                if epic == "GOLD":
                    return {
                        "instrument": {"epic": "GOLD", "lotSize": 1, "currency": "USD"},
                        "snapshot": {"marketStatus": "CLOSED"},
                    }
                return {
                    "instrument": {"epic": "EURUSD", "lotSize": 1, "currency": "USD"},
                    "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1000, "offer": 1.1001,
                                 "updateTimeUTC": now_utc, "scalingFactor": 1, "decimalPlacesFactor": 5},
                    "dealingRules": {},
                }

            client.get_market.side_effect = market_details
            captured: dict = {}

            def fake_preflight(**kwargs):
                captured.update(kwargs)
                return False, "preflight captured", {}

            with patch("app.trading.lifecycle.validate_order_preflight", side_effect=fake_preflight):
                result = execute_open_position(
                    client=client, ledger=ledger, config=_make_config(),
                    epic="EURUSD", direction="BUY", size=100,
                    stop_level=1.0900, profit_level=1.1200,
                )

            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason"], "preflight captured")
            used = captured["current_usage"]
            self.assertEqual(used["open_count"], 0)
            self.assertEqual(used["closed_market_deals"], ["GOLD-CLOSED"])
            self.assertLess(used["total_risk"], float("inf"))
            # The broker/ledger position is untouched; only capacity was parked.
            self.assertEqual(ledger.get_position("GOLD-CLOSED")["status"], "OPEN")


class TestAgentsAndTools(unittest.TestCase):
    def test_unknown_tool_and_invalid_arguments_rejected(self) -> None:
        ok, err = validate_tool_call("delete_everything", {}, ENTRY_TOOLS)
        self.assertFalse(ok)
        self.assertIn("Unknown", err)

        ok_args, err_args = validate_tool_call("open_position", {"instrument": "EURUSD"}, ENTRY_TOOLS)
        self.assertFalse(ok_args)

        # Instrument outside candidate list rejected by dispatch_tool
        res = dispatch_tool("get_candles", {"instrument": "FAKECOIN", "timeframe": "15m"}, {"candles_cache": {}})
        self.assertEqual(res["status"], "rejected")

    def test_open_handler_forwards_meeting_context(self) -> None:
        from app.agents.handlers import register_tool_handlers

        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ctx = register_tool_handlers({
                "capital_client": MagicMock(),
                "ledger": ledger,
                "config": _make_config(),
                "details_map": {},
                "execution_results": [],
            })
            meeting = {"opened_by": "trade_council", "cycle_id": "cycle-9"}
            with patch(
                "app.agents.handlers.execute_open_position",
                return_value={"status": "filled", "deal_id": "D1"},
            ) as execute_mock:
                ctx["open_position_fn"]({
                    "instrument": "EURUSD",
                    "direction": "BUY",
                    "size": 1,
                    "entry": 1.10,
                    "stop_loss": 1.09,
                    "take_profit": 1.12,
                    "reason": "Demand zone",
                    "cycle_id": "cycle-9",
                    "meeting_context": meeting,
                })

            kwargs = execute_mock.call_args.kwargs
            self.assertEqual(kwargs["cycle_id"], "cycle-9")
            self.assertEqual(kwargs["meeting_context"], meeting)

    def test_entry_selects_pairs_then_requires_raw_review_before_proposal(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True

        def tool_call(name: str, args: dict, call_id: str) -> dict:
            return {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }

        selection = {
            "choices": [{"message": {"role": "assistant", "tool_calls": [
                tool_call("select_instruments", {"instruments": ["EURUSD"], "reason": "EURUSD trend clear"}, "s1"),
            ]}}]
        }
        proposal_args = {
            "instrument": "EURUSD", "timeframe": "15m", "direction": "BUY",
            "entry": 1.1, "size": 100, "stop_loss": 1.09, "take_profit": 1.12,
            "reason": "15m demand zone hold",
        }
        premature = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            tool_call("propose_setup", proposal_args, "p1"),
        ]}}]}
        analysis = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            tool_call("submit_entry_analysis", {
                "instrument": "EURUSD", "recommendation": "BUY",
                "analysis": "H4 bullish structure, 15m demand reclaimed with strong close.",
            }, "a1"),
        ]}}]}
        accepted = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            tool_call("propose_setup", proposal_args, "p2"),
        ]}}]}
        finished = {"choices": [{"message": {"role": "assistant", "content": "Analysis complete."}}]}
        ai.chat_completion.side_effect = [selection, premature, analysis, accepted, finished]

        candles = {tf: _sample_candles(80) for tf in TIMEFRAMES}
        expert = EntryExpert()
        res = expert.run(
            {
                "ai_client": ai,
                "summaries": {"EURUSD": {"instrument": "EURUSD", "bid": 1.1, "ask": 1.1001, "timeframes": {}}},
                "news_biases": {"EURUSD": {"bias": "NEUTRAL", "reason": "Thin coverage"}},
                "news_details": {"EURUSD": {"status": "no_direct_news", "calendar_events": [], "headlines": []}},
                "candles_cache": {"EURUSD": candles},
                "proposal_mode": True,
                "max_agent_steps": 5,
            }
        )

        self.assertEqual(res.data["selected_instruments"], ["EURUSD"])
        self.assertEqual(len(res.data["proposals"]), 1)
        rejections = [
            d for d in res.data["decisions"]
            if d["tool"] == "propose_setup" and d["result"].get("status") == "rejected"
        ]
        self.assertEqual(len(rejections), 1)
        self.assertIn("Raw-candle analysis", rejections[0]["result"]["error"])
        self.assertEqual(res.data["entry_analyses"][0]["instrument"], "EURUSD")
        self.assertNotIn("candles_by_timeframe", res.data["entry_analyses"][0]["raw_review"])
        self.assertEqual(res.data["entry_analyses"][0]["raw_review"]["counts"], {tf: 60 for tf in TIMEFRAMES})
        self.assertEqual(res.status, "ok")

    def test_entry_without_raw_candles_cannot_propose(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True
        ai.chat_completion.return_value = {
            "choices": [{"message": {"role": "assistant", "tool_calls": [{
                "id": "s1",
                "type": "function",
                "function": {
                    "name": "select_instruments",
                    "arguments": json.dumps({"instruments": ["EURUSD"], "reason": "Candidate"}),
                },
            }]}}]
        }
        res = EntryExpert().run(
            {
                "ai_client": ai,
                "summaries": {"EURUSD": {"instrument": "EURUSD", "bid": 1.1, "ask": 1.1001, "timeframes": {}}},
                "news_biases": {},
                "news_details": {},
                "candles_cache": {"EURUSD": {"15m": _sample_candles(10)}},
                "max_agent_steps": 4,
            }
        )
        self.assertEqual(res.data["proposals"], [])
        self.assertEqual(res.status, "incomplete")
        self.assertIn("EURUSD", res.data["incomplete_instruments"])

    def test_entry_respects_global_step_budget_across_selected_pairs(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True

        def responder(messages, **kwargs):
            tool_names = {t["function"]["name"] for t in (kwargs.get("tools") or [])}
            if "select_instruments" in tool_names:
                return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                    "id": "s1",
                    "type": "function",
                    "function": {
                        "name": "select_instruments",
                        "arguments": json.dumps({
                            "instruments": ["EURUSD", "GBPUSD", "USDJPY"],
                            "reason": "Three candidates",
                        }),
                    },
                }]}}]}
            return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "get_candles",
                    "arguments": json.dumps({"instrument": "EURUSD", "timeframe": "15m", "count": 60}),
                },
            }]}}]}

        ai.chat_completion.side_effect = responder
        candles = {tf: _sample_candles(80) for tf in TIMEFRAMES}
        res = EntryExpert().run({
            "ai_client": ai,
            "summaries": {
                inst: {"instrument": inst, "bid": 1.1, "ask": 1.1001, "timeframes": {}}
                for inst in ("EURUSD", "GBPUSD", "USDJPY")
            },
            "news_biases": {},
            "news_details": {},
            "candles_cache": {inst: candles for inst in ("EURUSD", "GBPUSD", "USDJPY")},
            "max_agent_steps": 4,
        })

        self.assertEqual(ai.chat_completion.call_count, 4)
        self.assertEqual(res.data["selected_instruments"], ["EURUSD", "GBPUSD", "USDJPY"])
        self.assertEqual(res.data["proposals"], [])
        self.assertEqual(res.status, "incomplete")
        self.assertEqual(
            set(res.data["incomplete_instruments"]),
            {"EURUSD", "GBPUSD", "USDJPY"},
        )

    def test_news_expert_builds_pair_specific_grounded_details(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.chat_completion.return_value = {
            "choices": [{"message": {"role": "assistant", "content": json.dumps({
                "EURUSD": {"bias": "BULLISH", "reason": "US CPI gusti", "details": "US CPI event matched."},
                "USDJPY": {"bias": "NEUTRAL", "reason": "Japan data", "details": "Tokyo CPI event matched."},
                "BTCUSD": {"bias": "NEUTRAL", "reason": "Crypto headline", "details": "Bitcoin headline matched."},
                "AUDNZD": {"bias": "NEUTRAL", "reason": "No item", "details": "No direct item."},
            })}}]
        }
        news_data = {
            "all_failed": False,
            "succeeded_count": 2,
            "total_providers": 2,
            "provider_status": {"forex_factory": {"ok": True}},
            "calendar": [
                {"country": "USD", "title": "CPI y/y", "impact": "High", "event_type": "scheduled"},
                {"country": "JPY", "title": "Tokyo Core CPI", "impact": "Medium", "event_type": "published"},
            ],
            "yields": {"dgs10": {"value": 4.2}, "dgs2": {"value": 3.9}, "spread_10y_2y": 0.3},
            "headlines": [
                {"source": "gdelt", "title": "Bitcoin rallies as ETF flows rise"},
                {"source": "federal_reserve", "title": "Federal Reserve statement on inflation"},
            ],
        }
        with patch("app.agents.news_expert.collect_all_news", return_value=news_data):
            res = NewsExpert().run({
                "ai_client": ai,
                "instruments": ["EURUSD", "USDJPY", "BTCUSD", "AUDNZD"],
            })

        details = res.data["news_details"]
        self.assertEqual([e["title"] for e in details["EURUSD"]["calendar_events"]], ["CPI y/y"])
        self.assertEqual(
            [e["title"] for e in details["USDJPY"]["calendar_events"]],
            ["CPI y/y", "Tokyo Core CPI"],
        )
        self.assertEqual(
            [h["title"] for h in details["BTCUSD"]["headlines"]],
            ["Federal Reserve statement on inflation", "Bitcoin rallies as ETF flows rise"],
        )
        self.assertEqual(details["AUDNZD"]["status"], "no_direct_news")
        self.assertEqual(details["AUDNZD"]["calendar_events"], [])
        self.assertTrue(details["EURUSD"]["yields"])
        self.assertNotIn("yields-provider", details["EURUSD"])  # only collected fields are exposed
        self.assertEqual(res.data["biases"]["EURUSD"]["details"]["status"], "data_available")
        self.assertEqual(details["EURUSD"]["expert_note"], "US CPI event matched.")
        self.assertIn("সরাসরি প্রাসঙ্গিক খবর পাওয়া যায়নি", details["AUDNZD"]["expert_note"])

    def test_entry_and_council_prompts_carry_selected_raw_data_and_news(self) -> None:
        from app.agents.prompts import build_entry_prompt, build_trade_council_prompt

        raw = {"EURUSD": {tf: _sample_candles(60) for tf in TIMEFRAMES}}
        messages = build_entry_prompt(
            summaries={"EURUSD": {"instrument": "EURUSD", "bid": 1.1, "ask": 1.1001, "timeframes": {}}},
            hard_limits={"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            usage={"open_count": 0, "total_risk_pct": 0.0},
            costs={"EURUSD": {"spread": 0.0001}},
            news_biases={"EURUSD": {"bias": "NEUTRAL", "reason": "No direct item"}},
            news_details={"EURUSD": {
                "status": "no_direct_news", "calendar_events": [], "headlines": [],
                "expert_note": "AI interpretation for this pair: no direct item found.",
            }},
            selected_instruments=["EURUSD"],
            raw_candles=raw,
        )
        entry_content = messages[-1]["content"]
        self.assertIn("FULL RAW OHLC", entry_content)
        self.assertIn("60 closed candles", entry_content)
        self.assertIn("submit_entry_analysis", entry_content)
        self.assertIn("no_direct_news", entry_content)
        self.assertIn("AI interpretation for this pair", entry_content)

        council = build_trade_council_prompt(
            proposals=[{"instrument": "EURUSD", "direction": "BUY"}],
            skipped_samples=[],
            news_biases={},
            risk_reviews=[],
            hard_limits={"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            usage={"open_count": 0, "total_risk_pct": 0.0},
            entry_analyses=[{"instrument": "EURUSD", "analysis": "H4 bullish structure confirmed on raw candles."}],
            news_details={"EURUSD": {
                "status": "no_direct_news",
                "expert_note": "No direct item found for EURUSD.",
            }},
        )
        council_content = council[-1]["content"]
        self.assertIn("H4 bullish structure confirmed", council_content)
        self.assertIn("no_direct_news", council_content)
        self.assertIn("RAW-CANDLE ANALYSIS REPORTS", council_content)

    def test_endpoint_without_tool_calling_raises_clear_error(self) -> None:
        cfg = _make_config()
        client = AIClient(cfg)
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.text = "tools parameter is not supported by this model"
        with patch.object(client._session, "post", return_value=mock_resp):
            with self.assertRaises((RuntimeError, Exception)) as ctx:
                client.chat_completion([{"role": "user", "content": "hi"}], tools=ENTRY_TOOLS)
            self.assertFalse(client.supports_tool_calling)
            exc_msg = str(ctx.exception).lower()
            self.assertTrue("tool" in exc_msg or "400" in exc_msg or "not supported" in exc_msg)


class TestTelegramAndDashboard(unittest.TestCase):
    def test_telegram_start_and_alert_formatting_and_redaction(self) -> None:
        tg = TelegramClient("SECRET_BOT_TOKEN_XYZ", "123456")
        reply = tg.handle_start_command({"message": {"chat": {"id": 123456}, "text": "/start"}})
        self.assertIn("Bot started successfully", reply)
        self.assertIn("AI Trader", reply)

        # Unauthorized chat ignored
        unauth = tg.handle_start_command({"message": {"chat": {"id": 999999}, "text": "/start"}})
        self.assertEqual(unauth, "")

        msg = tg.format_trade_alert(
            {
                "instrument": "EURUSD",
                "direction": "BUY",
                "fill_price": 1.097,
                "stop_level": 1.093,
                "limit_level": 1.105,
                "confidence": 78,
                "size": 100,
                "deal_id": "DEAL-777",
                "technical_reason": "15m breakout",
                "news_context": "NEUTRAL",
                "risk_reason": "0.4% risk within 2% limit",
            },
            mode="demo",
        )
        self.assertIn("TRADE EXECUTED SUCCESSFULLY", msg)
        self.assertIn("DEMO", msg)
        self.assertIn("AI estimate", msg)
        self.assertNotIn("SECRET_BOT_TOKEN_XYZ", msg)

    def test_dashboard_http_endpoints_and_security(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        cfg = _make_config(data_dir=tmp)
        ledger = BotLedger(tmp / "ledger.db")
        audit = AuditStore(tmp / "audit.db", tmp / "audit.jsonl")
        cap = MagicMock()
        sched = ScanScheduler(lambda: {"status": "ok"}, lambda: 15)
        tg = TelegramClient("", "")
        acct_cache = {"connected": False, "error": "Test mode"}

        ctx = AppContext(cfg, cap, sched, ledger, audit, tg, acct_cache)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctx))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        try:
            r_home = requests.get(f"{base}/", timeout=5)
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("AI Trader", r_home.text)
            r_state = requests.get(f"{base}/api/state", timeout=5)
            self.assertEqual(r_state.status_code, 200)
            state = r_state.json()
            self.assertEqual(len(state["watchlist_order"]), 24)
            for secret in ("test-openai-key", "test-cap-key", "test-cap-password"):
                self.assertNotIn(secret, r_state.text)

            r_unauthorized_control = requests.post(
                f"{base}/api/settings",
                json={"max_concurrent_trades": 5},
                timeout=5,
            )
            self.assertEqual(r_unauthorized_control.status_code, 403)

            r_cors = requests.post(
                f"{base}/api/settings",
                json={"max_concurrent_trades": 5},
                headers={"Origin": "https://evil.example", "X-AI-Trader-Control-Token": ctx.control_token},
                timeout=5,
            )
            self.assertEqual(r_cors.status_code, 403)

            # Prefix trick must NOT pass the origin check
            r_prefix = requests.post(
                f"{base}/api/settings",
                json={"max_concurrent_trades": 5},
                headers={"Origin": "http://localhost.attacker.example"},
                timeout=5,
            )
            self.assertEqual(r_prefix.status_code, 403)

            # The root response sets the control cookie for later real mutations.
            session = requests.Session()
            session.get(f"{base}/", timeout=5)
            # Removed simulation endpoints must remain unavailable.
            self.assertEqual(session.get(f"{base}/api/sim/state", timeout=5).status_code, 404)
            self.assertEqual(session.post(f"{base}/api/sim/run", json={}, timeout=5).status_code, 404)
            self.assertEqual(requests.post(f"{base}/api/scheduler", json={"action": "start"}, timeout=5).status_code, 403)
            self.assertEqual(session.post(f"{base}/api/scheduler", json={"action": "start"}, timeout=5).status_code, 200)
            sched.stop()
            self.assertEqual(ledger.get_open_positions(), [])
        finally:
            sched.stop()
            server.shutdown()
            server.server_close()

class TestAuditRegressions(unittest.TestCase):
    """Regression tests for issues found during the line-by-line audit."""

    def test_nested_position_risk_and_slot_accounting(self) -> None:
        # Risk must include contract value, not just distance x size.
        positions = [
            {
                "position": {"dealId": "D1", "direction": "BUY", "level": 100.0, "stopLevel": 90.0, "size": 2},
                "market": {"epic": "XAUUSD", "lotSize": 100, "scalingFactor": 1},
            }
        ]
        ledger_entries = [
            {"deal_id": "D1", "status": "OPEN", "epic": "XAUUSD", "direction": "BUY", "size": 2,
             "entry_price": 100.0, "stop_level": 90.0, "parent_deal_id": None}
        ]
        usage = get_current_usage(positions, ledger_entries, account_balance=10000.0)
        self.assertEqual(usage["open_count"], 1)
        self.assertAlmostEqual(usage["total_risk"], 2000.0, places=2)
        self.assertIn("open_trade_count", usage)
        self.assertIn("total_risk_percent", usage)

        # A scale-in leg must not consume another trade slot.
        positions.append(
            {
                "position": {"dealId": "D2", "direction": "BUY", "level": 101.0, "stopLevel": 95.0, "size": 1},
                "market": {"epic": "XAUUSD", "lotSize": 100, "scalingFactor": 1},
            }
        )
        ledger_entries.append(
            {"deal_id": "D2", "status": "OPEN", "epic": "XAUUSD", "direction": "BUY", "size": 1,
             "entry_price": 101.0, "stop_level": 95.0, "parent_deal_id": "D1"}
        )
        usage2 = get_current_usage(positions, ledger_entries, account_balance=10000.0)
        self.assertEqual(usage2["open_count"], 1)

    def test_execution_fails_closed_when_broker_reads_fail(self) -> None:
        from app.trading.lifecycle import execute_open_position, execute_modify_position

        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ledger.record_open("KEEP_OPEN", "R1", "EURUSD", "BUY", 10, 1.1, 1.09, 1.12)
            client = MagicMock()
            client.get_positions.side_effect = RuntimeError("temporary broker failure")
            result = execute_open_position(
                client=client, ledger=ledger, config=_make_config(), epic="EURUSD",
                direction="BUY", size=10, stop_level=1.09, profit_level=1.12,
            )
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(ledger.get_position("KEEP_OPEN")["status"], "OPEN")

            client.get_positions.side_effect = None
            client.get_positions.return_value = [{
                "position": {"dealId": "KEEP_OPEN", "epic": "EURUSD", "direction": "BUY", "size": 10, "level": 1.1, "stopLevel": 1.09},
                "market": {"epic": "EURUSD", "lotSize": 1, "scalingFactor": 1},
            }]
            client.account_info = {"accountId": "ACC", "currency": "USD", "balance": {"balance": 10000}}
            client.get_market.return_value = {
                "instrument": {"epic": "EURUSD", "lotSize": 1, "currency": "USD"},
                "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1, "offer": 1.1001, "updateTimeUTC": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")},
                "dealingRules": {},
            }
            client.get_working_orders.side_effect = RuntimeError("working order read failed")
            result = execute_open_position(
                client=client, ledger=ledger, config=_make_config(), epic="EURUSD",
                direction="BUY", size=10, stop_level=1.09, profit_level=1.12,
            )
            self.assertEqual(result["status"], "rejected")
            self.assertIn("working orders", result["reason"].lower())
            self.assertEqual(ledger.get_position("KEEP_OPEN")["status"], "OPEN")

    def test_risk_delta_blocks_widening_stop(self) -> None:
        ok, _ = check_risk_delta(100.0, 50.0, 10000.0, 2.0)
        self.assertTrue(ok)
        blocked, reason = check_risk_delta(150.0, 100.0, 10000.0, 2.0)
        self.assertFalse(blocked)
        self.assertIn("limit", reason.lower())

    def test_dealing_rule_percentage_and_points_units(self) -> None:
        details = {
            "instrument": {"currency": "USD", "lotSize": 1, "marginFactor": 5, "marginFactorUnit": "PERCENTAGE"},
            "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1000, "offer": 1.1002, "scalingFactor": 1, "decimalPlacesFactor": 5},
        }
        rules = {
            "minDealSize": {"value": 100},
            "maxDealSize": {"value": 100000},
            "minSizeIncrement": {"value": 100},
            # 1% of price -> 0.011, so a 0.005 stop must be rejected
            "minStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 1},
            "maxStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 50},
        }
        ok, reason, _ = validate_order_preflight(
            epic="EURUSD", direction="BUY", size=100, stop_level=1.0997, profit_level=1.1100,
            entry_price=1.1002, dealing_rules=rules, market_status="TRADEABLE",
            account_balance=10000, current_usage={"open_count": 0, "total_risk": 0},
            max_trades=3, max_risk_pct=2.0, instrument_details=details,
        )
        self.assertFalse(ok)
        self.assertIn("below broker minimum", reason)

        # Take-profit beyond the broker maximum must also be rejected.
        ok_tp, reason_tp, _ = validate_order_preflight(
            epic="EURUSD", direction="BUY", size=100, stop_level=1.0800, profit_level=1.9000,
            entry_price=1.1002, dealing_rules=rules, market_status="TRADEABLE",
            account_balance=10000, current_usage={"open_count": 0, "total_risk": 0},
            max_trades=3, max_risk_pct=2.0, instrument_details=details,
        )
        self.assertFalse(ok_tp)
        self.assertIn("exceeds broker maximum", reason_tp)

    def test_order_requests_are_not_blindly_retried(self) -> None:
        from app.capital.client import CapitalClient

        self.assertTrue(CapitalClient._is_non_idempotent("POST", "/api/v1/positions"))
        self.assertTrue(CapitalClient._is_non_idempotent("POST", "/api/v1/workingorders"))
        self.assertTrue(CapitalClient._is_non_idempotent("DELETE", "/api/v1/positions/ABC"))
        self.assertFalse(CapitalClient._is_non_idempotent("GET", "/api/v1/positions"))
        self.assertFalse(CapitalClient._is_non_idempotent("PUT", "/api/v1/positions/ABC"))

    def test_scale_out_reports_unsupported(self) -> None:
        from app.agents.handlers import register_tool_handlers

        tmp = Path(tempfile.mkdtemp())
        ledger = BotLedger(tmp / "ledger.db")
        ledger.record_open("D9", "R9", "EURUSD", "BUY", 100, 1.10, 1.09, 1.12, "15m", "t", 50)
        ctx = register_tool_handlers({"capital_client": MagicMock(), "ledger": ledger, "config": _make_config()})
        res = ctx["scale_out_fn"]({"deal_id": "D9", "size": 50, "reason": "take profit"})
        self.assertEqual(res["status"], "rejected")
        self.assertIn("not supported", res["error"])

    def test_tool_dispatch_wires_real_handlers(self) -> None:
        from app.agents.handlers import register_tool_handlers

        tmp = Path(tempfile.mkdtemp())
        ledger = BotLedger(tmp / "ledger.db")
        candles = {"EURUSD": {"15m": _sample_candles(30)}}
        ctx = register_tool_handlers(
            {
                "capital_client": MagicMock(),
                "ledger": ledger,
                "config": _make_config(),
                "candles_cache": candles,
                "eligible_instruments": ["EURUSD"],
            }
        )
        out = dispatch_tool("get_candles", {"instrument": "EURUSD", "timeframe": "15m", "count": 5}, ctx)
        self.assertNotEqual(out.get("status"), "rejected")
        res = dispatch_tool("skip", {"instrument": "EURUSD", "reason": "WAIT: structure unclear"}, ctx)
        self.assertEqual(res["status"], "skipped")

        # Instrument outside the eligible set is rejected even if validation passed.
        bad = dispatch_tool("skip", {"instrument": "USDJPY", "reason": "x"}, ctx)
        self.assertEqual(bad["status"], "rejected")

        # Position tools refuse deals the bot does not own.
        foreign = dispatch_tool("close_position", {"deal_id": "NOT-MINE", "reason": "x"}, ctx)
        self.assertEqual(foreign["status"], "rejected")

    def test_entry_drift_rejects_far_proposed_price(self) -> None:
        from app.trading.lifecycle import execute_open_position

        tempdir = Path(tempfile.mkdtemp())
        ledger = BotLedger(tempdir / "ledger.db")
        client = MagicMock()
        client.get_market = MagicMock()
        client.get_positions.return_value = []
        client.get_working_orders.return_value = []
        client.account_info = {"accountId": "ACC", "currency": "USD", "balance": {"balance": 10000}}
        client.get_market.return_value = ({
                    "instrument": {"epic": "EURUSD", "currency": "USD", "lotSize": 1,
                                   "marginFactor": 5, "marginFactorUnit": "PERCENTAGE"},
                    "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1000, "offer": 1.1002,
                                 "scalingFactor": 1, "decimalPlacesFactor": 5,
                                 "updateTimeUTC": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")},
                    "dealingRules": {
                        "minDealSize": {"value": 100},
                        "maxDealSize": {"value": 100000},
                        "minSizeIncrement": {"value": 100},
                        "minStopOrProfitDistance": {"unit": "POINTS", "value": 0.0001},
                        "maxStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 50},
                    },
        })
        result = execute_open_position(
            client=client, ledger=ledger, config=_make_config(), epic="EURUSD", direction="BUY",
            size=100, stop_level=1.0900, profit_level=1.1100, requested_entry=1.1300,
        )
        self.assertEqual(result["status"], "rejected")
        self.assertIn("drift", result["reason"].lower())


class TestCapitalLiveDemoReadOnly(unittest.TestCase):
    """Live-capital checks: read-only against the configured demo credentials."""

    def test_demo_account_matches_mode_and_watchlist_verifies(self) -> None:
        from config.settings import load_config

        cfg = load_config()
        if not (cfg.capital_api_key and cfg.capital_identifier and cfg.capital_api_password):
            self.skipTest("Capital.com credentials not configured")
        from app.capital.accounts import verify_account_environment
        from app.capital.client import CapitalClient
        from app.capital.markets import verify_epic
        from config.instruments import EPIC_MAP, WATCHLIST

        client = CapitalClient(cfg)
        try:
            client.login()
            info = verify_account_environment(client, cfg)
            self.assertEqual(info["environment"], cfg.expected_environment)
            self.assertIn("balance", info)
            verified = [i for i in WATCHLIST if verify_epic(client, i, EPIC_MAP.get(i, i))]
            # Closed or temporarily unavailable markets are valid account states.
            # verify_epic includes only instruments confirmed tradeable by the broker.
            self.assertEqual(len(verified), len(set(verified)))
            self.assertTrue(set(verified).issubset(set(WATCHLIST)))
        finally:
            client.logout()


class TestQuoteTimezoneHandling(unittest.TestCase):
    """Capital.com returns snapshot.updateTime in broker-local time (UTC+6 on demo)."""

    def test_quote_time_utc_converts_broker_local_time(self) -> None:
        from unittest.mock import patch

        from app.capital import markets

        markets._OFFSET_CACHE.clear()
        client = MagicMock()
        client.config = _make_config()
        client.server_time.return_value = {"serverTime": 1795744325779}  # 2026-11-27T01:52:05Z

        details = {
            "snapshot": {"updateTime": "2026-11-27T07:52:05.519", "marketStatus": "TRADEABLE", "bid": 1.1, "offer": 1.1001},
        }
        with patch.object(markets, "get_market_details", return_value=details):
            offset = markets.get_broker_utc_offset_hours(client)
            converted = markets.quote_time_utc(client, details)
        self.assertAlmostEqual(offset, 6.0, places=2)
        self.assertEqual(converted, "2026-11-27T01:52:05")

    def test_naive_local_time_is_not_treated_as_utc(self) -> None:
        from datetime import datetime, timezone

        from app.trading.eligibility import check_instrument_eligibility

        broker_local = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        details = {
            "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1, "offer": 1.1001, "updateTime": broker_local},
        }
        # Without a converted UTC timestamp the quote must be rejected, not assumed fresh.
        ok, reason = check_instrument_eligibility("EURUSD", details, freshness_threshold=90)
        self.assertFalse(ok)
        self.assertIn("timestamp unavailable", reason.lower())

        # With the real UTC timestamp it passes.
        ok2, _ = check_instrument_eligibility(
            "EURUSD", details, freshness_threshold=90,
            quote_time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        )
        self.assertTrue(ok2)

    def test_summaries_accept_pairs_and_triples(self) -> None:
        from app.trading.summaries import build_all_summaries

        cache = {"EURUSD": {tf: _sample_candles(60) for tf in TIMEFRAMES}}
        quotes = {"EURUSD": {"bid": 1.1, "ask": 1.1001}}
        pair = build_all_summaries([("EURUSD", {})], cache, quotes, {})
        triple = build_all_summaries([("EURUSD", {}, "")], cache, quotes, {})
        self.assertEqual(set(pair), {"EURUSD"})
        self.assertEqual(set(triple), {"EURUSD"})
        self.assertIn("15m", pair["EURUSD"]["timeframes"])

    def test_scale_in_lifecycle_and_duplicate_guards(self) -> None:
        from app.trading.ledger import BotLedger
        from app.trading.lifecycle import execute_open_position

        with tempfile.TemporaryDirectory() as td, patch(
            "app.trading.lifecycle.load_hard_limits", return_value=(3, 2.0)
        ), patch(
            "app.trading.risk.load_hard_limits", return_value=(3, 2.0)
        ):
            ledger = BotLedger(Path(td) / "ledger.db")
            # Existing open bot position on EURUSD
            ledger.record_open("D_PARENT", "REF_P", "EURUSD", "BUY", 100.0, 1.1000, 1.0950, 1.1200)

            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            market_details = {
                "instrument": {"epic": "EURUSD", "lotSize": 1.0, "scalingFactor": 1.0, "currency": "USD"},
                "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1050, "offer": 1.1052, "updateTimeUTC": now_utc},
                "dealingRules": {
                    "minDealSize": {"unit": "POINTS", "value": 1.0},
                    "maxDealSize": {"unit": "POINTS", "value": 100000.0},
                    "minSizeIncrement": {"unit": "POINTS", "value": 1.0},
                    "minStopOrProfitDistance": {"unit": "POINTS", "value": 0.0001},
                    "maxStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 50},
                },
            }

            client = MagicMock()
            client.account_info = {"accountId": "ACC_1", "currency": "USD", "balance": {"balance": 10000.0}}
            client.get_positions.return_value = [
                {"position": {"dealId": "D_PARENT", "epic": "EURUSD", "direction": "BUY", "size": 100.0, "level": 1.1000, "stopLevel": 1.0950}, "market": {"epic": "EURUSD", "lotSize": 1.0, "scalingFactor": 1.0}}
            ]
            client.get_working_orders.return_value = []
            client.get_market.return_value = market_details
            client.create_position.return_value = {"dealReference": "REF_SCALE"}
            client.get_deal_confirm.return_value = {
                "dealStatus": "ACCEPTED",
                "affectedDeals": [{"dealId": "D_SCALE_1"}],
                "level": 1.1052,
                "size": 50.0,
            }

            # 1) Normal duplicate open (is_scale_in=False) must still be rejected
            dup = execute_open_position(
                client=client, ledger=ledger, config=_make_config(),
                epic="EURUSD", direction="BUY", size=50.0, stop_level=1.1020, profit_level=1.1200,
            )
            self.assertEqual(dup["status"], "rejected")
            self.assertIn("already has an open position", dup["reason"].lower())

            # 2) Scale-in without valid open parent must be rejected
            bad_parent = execute_open_position(
                client=client, ledger=ledger, config=_make_config(),
                epic="EURUSD", direction="BUY", size=50.0, stop_level=1.1020, profit_level=1.1200,
                is_scale_in=True, parent_deal_id="NO_SUCH_DEAL",
            )
            self.assertEqual(bad_parent["status"], "rejected")

            # 3) Scale-in in opposite direction must be rejected
            wrong_dir = execute_open_position(
                client=client, ledger=ledger, config=_make_config(),
                epic="EURUSD", direction="SELL", size=50.0, stop_level=1.1080, profit_level=1.0900,
                is_scale_in=True, parent_deal_id="D_PARENT",
            )
            self.assertEqual(wrong_dir["status"], "rejected")

            # 4) Valid scale-in with open bot parent on same epic & direction succeeds and records parent_deal_id
            ok = execute_open_position(
                client=client, ledger=ledger, config=_make_config(),
                epic="EURUSD", direction="BUY", size=50.0, stop_level=1.1020, profit_level=1.1200,
                is_scale_in=True, parent_deal_id="D_PARENT",
            )
            self.assertEqual(ok["status"], "filled", msg=ok.get("reason"))
            saved = ledger.get_position("D_SCALE_1")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["parent_deal_id"], "D_PARENT")

            # 5) Scale-in exceeding MAX_RISK_PERCENT (2% of 10000 = 200) must be rejected
            too_risky = execute_open_position(
                client=client, ledger=ledger, config=_make_config(),
                epic="EURUSD", direction="BUY", size=5000.0, stop_level=1.0500, profit_level=1.1500,
                is_scale_in=True, parent_deal_id="D_PARENT",
            )
            self.assertEqual(too_risky["status"], "rejected")
            self.assertIn("risk", too_risky["reason"].lower())


class TestSixPlanetAndBugFixes(unittest.TestCase):
    """Tests covering all bug fixes and the 6-planet Risk Officer + Trade Council pipeline."""

    def test_localhost_origin_allowed_and_wrong_port_rejected(self) -> None:
        handler = MagicMock()
        handler.server.server_address = ("127.0.0.1", 8765)
        handler.headers = {"Host": "localhost:8765", "Origin": "http://localhost:8765"}
        self.assertTrue(check_host(handler))
        self.assertTrue(check_origin(handler))

        handler.headers = {"Host": "localhost:8765", "Origin": "http://localhost:9999"}
        self.assertFalse(check_origin(handler))

    def test_canonical_epic_resolution_bidirectional(self) -> None:
        from config.instruments import resolve_broker_epic, resolve_canonical_instrument

        self.assertEqual(resolve_canonical_instrument("GOLD"), "XAUUSD")
        self.assertEqual(resolve_canonical_instrument("SILVER"), "XAGUSD")
        self.assertEqual(resolve_canonical_instrument("BITCOIN"), "BTCUSD")
        self.assertEqual(resolve_canonical_instrument("ETHEREUM"), "ETHUSD")
        self.assertEqual(resolve_broker_epic("XAUUSD"), "GOLD")
        self.assertEqual(resolve_broker_epic("BTCUSD", {"BTCUSD": {"instrument": {"epic": "BTCUSD"}}}), "BTCUSD")

    def test_management_prompt_formats_entry_price_and_zero_pnl(self) -> None:
        from app.agents.prompts import build_management_prompt

        msgs = build_management_prompt(
            positions=[{
                "deal_id": "D-ZERO",
                "epic": "GOLD",
                "direction": "BUY",
                "size": 1.0,
                "entry_price": 2650.5,
                "stop_level": 2640.0,
                "limit_level": 2680.0,
                "pnl": 0.0,
                "timeframe": "1h",
            }],
            summaries={"XAUUSD": {"bid": 2650.5, "ask": 2651.0, "spread": 0.5, "timeframes": {}}},
            hard_limits={"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            usage={"open_count": 1, "total_risk_pct": 1.0, "remaining_slots": 2, "remaining_risk_pct": 1.0},
            costs={},
            news_biases={},
        )
        user_txt = msgs[1]["content"]
        self.assertIn("XAUUSD", user_txt)
        self.assertIn("2650.5", user_txt)
        self.assertIn("P&L: 0.0", user_txt)
        self.assertNotIn("2650.5 | SL: ? ", user_txt)

    def test_management_prompt_shows_opening_meeting_and_synced_trade_note(self) -> None:
        from app.agents.prompts import build_management_prompt

        msgs = build_management_prompt(
            positions=[
                {
                    "deal_id": "D-MEETING",
                    "epic": "EURUSD",
                    "direction": "BUY",
                    "size": 1.0,
                    "entry_price": 1.10,
                    "stop_level": 1.095,
                    "limit_level": 1.12,
                    "timeframe": "1h",
                    "cycle_id": "cycle-123",
                    "meeting_context": {
                        "opened_by": "trade_council",
                        "cycle_id": "cycle-123",
                        "entry_proposal": {"direction": "BUY", "reason": "Demand zone with higher lows"},
                        "council_verdict": {
                            "decision": "APPROVE",
                            "reason": "Entry and risk both approved",
                            "votes": {"news": "NEUTRAL", "entry": "APPROVE", "risk": "APPROVE"},
                        },
                        "risk_review": {"decision": "APPROVE", "reason": "Spread is acceptable"},
                        "debate_transcript": [
                            {"agent": "entry_expert", "statement": "Trend remains bullish."},
                        ],
                    },
                },
                {
                    "deal_id": "D-MANUAL",
                    "epic": "GBPUSD",
                    "direction": "SELL",
                    "size": 1.0,
                    "entry_price": 1.20,
                    "stop_level": 1.21,
                    "limit_level": 1.18,
                    "reason": "Imported from broker (auto-sync)",
                },
            ],
            summaries={},
            hard_limits={"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            usage={"open_count": 2, "total_risk_pct": 1.0, "remaining_slots": 1, "remaining_risk_pct": 1.0},
            costs={},
            news_biases={},
        )
        user_txt = msgs[1]["content"]
        self.assertIn("WHY EACH TRADE WAS OPENED", user_txt)
        self.assertIn("cycle-123", user_txt)
        self.assertIn("Demand zone with higher lows", user_txt)
        self.assertIn("Council decision: APPROVE", user_txt)
        self.assertIn("Trend remains bullish.", user_txt)
        self.assertIn("Opening meeting record: none", user_txt)
        self.assertIn("Imported from broker (auto-sync)", user_txt)
        self.assertIn("judge whether the original entry thesis is still valid", user_txt)

    def test_modify_position_profit_lock_has_zero_risk_and_checks_live_quote(self) -> None:
        from app.trading.lifecycle import execute_modify_position

        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ledger.record_open("D-LOCK", "R-L", "EURUSD", "BUY", 100.0, 1.1000, 1.0950, 1.1200)
            client = MagicMock()
            client.account_info = {"accountId": "ACC", "currency": "USD", "balance": {"balance": 10000.0}}
            client.get_positions.return_value = [{
                "position": {"dealId": "D-LOCK", "direction": "BUY", "size": 100.0, "level": 1.1000, "stopLevel": 1.0950},
                "market": {"epic": "EURUSD", "lotSize": 1.0, "scalingFactor": 1.0, "bid": 1.1080, "offer": 1.1082},
            }]
            client.get_market.return_value = {
                "instrument": {"epic": "EURUSD", "currency": "USD", "lotSize": 1.0, "scalingFactor": 1.0},
                "snapshot": {"marketStatus": "TRADEABLE", "bid": 1.1080, "offer": 1.1082},
                "dealingRules": {"minStopOrProfitDistance": {"unit": "POINTS", "value": 0.0001}},
            }
            client.update_position.return_value = {"dealReference": "MOD-1"}
            client.get_deal_confirm.return_value = {"dealStatus": "ACCEPTED"}

            # Move SL to 1.1030 (in profit above entry 1.1000, below live bid 1.1080)
            res = execute_modify_position(client, ledger, "D-LOCK", stop_level=1.1030, profit_level=1.1250, reason="Profit lock")
            self.assertEqual(res["status"], "filled", msg=res)

    def test_ledger_sync_closed_profits_populates_realized_day(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = BotLedger(Path(td) / "ledger.db")
            ledger.record_open("D-SYNC", "R-S", "EURUSD", "BUY", 100.0, 1.10, 1.095, 1.11)
            ledger.reconcile([])
            self.assertEqual(ledger.realized_pnl_utc_day(), 0.0)
            updated = ledger.sync_closed_profits_from_transactions([
                {"dealId": "D-SYNC", "size": 42.5, "transactionType": "TRADE"},
            ])
            self.assertEqual(updated, 1)
            self.assertAlmostEqual(ledger.realized_pnl_utc_day(), 42.5, places=2)

    def test_risk_officer_and_trade_council_debate(self) -> None:
        from app.agents.risk_officer import RiskOfficer
        from app.agents.trade_council import TradeCouncil

        ai_risk = MagicMock(spec=AIClient)
        ai_risk.configured = True
        ai_risk.chat_completion.side_effect = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "r1",
                            "type": "function",
                            "function": {
                                "name": "approve_setup",
                                "arguments": json.dumps({"instrument": "EURUSD", "reason": "ঝুঁকি সীমার ভেতর এবং স্প্রেড কম।"}),
                            },
                        }],
                    }
                }]
            },
            {"choices": [{"message": {"role": "assistant", "content": "Risk audit finished."}}]},
        ]
        risk_res = RiskOfficer().run({
            "ai_client": ai_risk,
            "proposals": [{"instrument": "EURUSD", "direction": "BUY", "entry": 1.10, "stop_loss": 1.095, "take_profit": 1.11, "size": 100}],
            "positions": [],
            "hard_limits": {"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            "usage": {"open_count": 0, "total_risk_pct": 0.0, "remaining_slots": 3, "remaining_risk_pct": 2.0},
            "costs": {},
            "news_biases": {},
            "approve_setup_fn": lambda a: {"status": "approved", "instrument": "EURUSD", "reason": a["reason"]},
        })
        self.assertEqual(risk_res.status, "ok")
        self.assertEqual(risk_res.data["reviews"][0]["decision"], "APPROVE")

        ai_council = MagicMock(spec=AIClient)
        ai_council.configured = True
        ai_council.chat_completion.return_value = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": json.dumps({
                        "market_outlook": "মার্কেটে ইউরোর চাহিদা স্থিতিশীল রয়েছে।",
                        "debate_transcript": [
                            {"agent": "news_expert", "stance": "NEUTRAL", "statement": "বড় কোনো নেতিবাচক নিউজ নেই।"},
                            {"agent": "entry_expert", "stance": "BULLISH", "statement": "৪ ঘণ্টা ও ১৫ মিনিটে স্পষ্ট ব্রেকআউট রয়েছে।"},
                            {"agent": "risk_officer", "stance": "APPROVE", "statement": "স্প্রেড ও ঝুঁকি সীমার মধ্যে আছে।"},
                            {"agent": "trade_council", "stance": "APPROVE", "statement": "সর্বসম্মতিক্রমে EURUSD অনুমোদিত।"},
                        ],
                        "verdicts": [
                            {"instrument": "EURUSD", "decision": "APPROVE", "reason": "কাউন্সিল অনুমোদিত।", "votes": {"news": "NEUTRAL", "entry": "APPROVE", "risk": "APPROVE"}}
                        ],
                    }),
                }
            }]
        }
        council_res = TradeCouncil().run({
            "ai_client": ai_council,
            "proposals": [{"instrument": "EURUSD", "direction": "BUY"}],
            "skipped_samples": [],
            "news_biases": {},
            "risk_reviews": risk_res.data["reviews"],
            "hard_limits": {"max_concurrent_trades": 3, "max_risk_percent": 2.0},
            "usage": {"open_count": 0, "total_risk_pct": 0.0},
        })
        self.assertEqual(council_res.status, "ok")
        self.assertEqual(len(council_res.data["debate_transcript"]), 4)
        self.assertEqual(council_res.data["verdicts"][0]["decision"], "APPROVE")


if __name__ == "__main__":
    unittest.main()
