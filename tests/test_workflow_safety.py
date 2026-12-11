from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

from app.agents.management_expert import ManagementExpert
from app.agents.news_expert import NewsExpert
from app.agents.tools import MANAGEMENT_TOOLS, dispatch_tool
from app.providers.openai_compatible import AIClient
from app.scheduler.pipeline import ScanPipeline, _dedupe_proposals_by_instrument, _execution_evidence_ready
from app.scheduler.runner import ScanScheduler
from app.storage.audit import AuditStore
from app.trading.ledger import BotLedger
from config.settings import AppConfig


def _config(data_dir: Path) -> AppConfig:
    return AppConfig(
        openai_api_key="test",
        openai_base_url="https://api.openai.com/v1",
        openai_model="gpt-4o-mini",
        capital_api_key="test",
        capital_identifier="test",
        capital_api_password="test",
        bot_mode="demo",
        observe_host="demo",
        bot_host="127.0.0.1",
        bot_port=0,
        telegram_bot_token="",
        telegram_chat_id="",
        auto_start_scheduler=False,
        max_agent_steps=5,
        quote_freshness_seconds=90,
        data_dir=data_dir,
        logs_dir=data_dir,
    )


class _FakeLedger:
    def __init__(self, owned: set[str] | None = None) -> None:
        self.owned = owned or set()

    def is_bot_position(self, deal_id: str) -> bool:
        return deal_id in self.owned

    def get_position(self, deal_id: str) -> dict:
        return {}


def _tool_call(name: str, args: dict) -> dict:
    return {
        "id": f"call-{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class TestWorkflowSafety(unittest.TestCase):
    def test_capital_report_summary_redacts_sensitive_nested_fields(self) -> None:
        from scripts.test_capital_api import summarise

        summary = summarise({
            "encryptionKey": "private-key",
            "accountId": "account-123",
            "accountInfo": {"balance": 18.19, "currency": "USD"},
            "market": {"epic": "BTCUSD", "marketStatus": "TRADEABLE"},
        }, limit=1000)
        self.assertNotIn("private-key", summary)
        self.assertNotIn("account-123", summary)
        self.assertNotIn("18.19", summary)
        self.assertIn("BTCUSD", summary)
        self.assertIn("TRADEABLE", summary)

    def test_capital_action_plan_has_45_unique_rows(self) -> None:
        from scripts.test_capital_api import ACTION_PLAN

        self.assertEqual(len(ACTION_PLAN), 45)
        self.assertEqual([int(action[0]) for action in ACTION_PLAN], list(range(1, 46)))

    def test_proposal_dedupe_and_fail_closed_evidence_gate(self) -> None:
        proposals = [
            {"instrument": "EURUSD", "direction": "BUY"},
            {"instrument": "EURUSD", "direction": "SELL"},
            {"instrument": "GOLD", "direction": "BUY"},
        ]
        kept, superseded = _dedupe_proposals_by_instrument(proposals)
        self.assertEqual([p["instrument"] for p in kept], ["EURUSD", "GOLD"])
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["result"]["status"], "superseded")

        self.assertFalse(_execution_evidence_ready(kept, "ok", "skip"))
        self.assertFalse(_execution_evidence_ready(kept, "stale-cache", "done"))
        self.assertFalse(_execution_evidence_ready(kept, "ok", "error"))
        self.assertFalse(_execution_evidence_ready(kept, "ok", "incomplete"))
        self.assertTrue(_execution_evidence_ready(kept, "ok", "done"))
        self.assertFalse(_execution_evidence_ready([], "stale-cache", "skip"))
        self.assertTrue(_execution_evidence_ready([], "ok", "skip"))

    def test_risk_officer_rejected_approval_is_not_review_evidence(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True
        ai.chat_completion.side_effect = [
            {"choices": [{"message": {"role": "assistant", "tool_calls": [
                _tool_call("approve_setup", {"instrument": "EURUSD", "reason": "Approve without audit"}),
            ]}}]},
            {"choices": [{"message": {"role": "assistant", "content": "Review complete."}}]},
        ]
        from app.agents.risk_officer import RiskOfficer

        result = RiskOfficer().run({
            "ai_client": ai,
            "proposals": [{"instrument": "EURUSD", "direction": "BUY", "entry": 1.1, "size": 1, "stop_loss": 1.09, "take_profit": 1.12}],
            "approve_setup_fn": lambda args: {"status": "rejected", "error": "No matching risk audit."},
            "max_agent_steps": 3,
        })
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.data["reviews"][0]["decision"], "VETO")
        self.assertIn("did not emit", result.data["reviews"][0]["reason"])

    def test_news_expert_marks_cache_only_news_stale(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.chat_completion.return_value = {"choices": [{"message": {
            "role": "assistant",
            "content": json.dumps({"EURUSD": {"bias": "NEUTRAL", "reason": "No catalyst."}}),
        }}]}
        with mock.patch(
            "app.agents.news_expert.collect_all_news",
            return_value={
                "all_failed": False,
                "fresh_succeeded_count": 0,
                "succeeded_count": 2,
                "total_providers": 6,
                "provider_status": {},
                "calendar": [],
                "yields": {},
                "headlines": [],
            },
        ):
            result = NewsExpert().run({"ai_client": ai, "instruments": ["EURUSD"]})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.data["news_status"], "stale-cache")

    def test_serial_cycle_lock_is_only_released_by_its_owner(self) -> None:
        scheduler = ScanScheduler(lambda: {}, lambda: 15)
        self.assertTrue(scheduler.try_acquire_serial_cycle())

        def foreign_release() -> None:
            scheduler.release_serial_cycle()

        worker = threading.Thread(target=foreign_release)
        worker.start()
        worker.join()
        self.assertTrue(scheduler.scan_running())

        scheduler.release_serial_cycle()
        self.assertFalse(scheduler.scan_running())

        # A second release must be harmless.
        scheduler.release_serial_cycle()
        self.assertFalse(scheduler.scan_running())

    def test_dispatch_enforces_candidate_and_broker_verification_guards(self) -> None:
        open_calls: list[dict] = []
        base = {
            "open_position_fn": lambda args: open_calls.append(args) or {"status": "filled"},
            "eligible_instruments": ["EURUSD"],
        }
        invalid_candidate = dispatch_tool("open_position", {"instrument": "BTCUSD"}, base)
        self.assertEqual(invalid_candidate["status"], "rejected")
        self.assertFalse(open_calls)

        unverified = dispatch_tool(
            "open_position",
            {"instrument": "EURUSD"},
            {**base, "broker_positions_verified": False},
        )
        self.assertEqual(unverified["status"], "rejected")
        self.assertFalse(open_calls)

        accepted = dispatch_tool(
            "open_position",
            {"instrument": "EURUSD"},
            {**base, "broker_positions_verified": True},
        )
        self.assertEqual(accepted["status"], "filled")
        self.assertEqual(len(open_calls), 1)

    def test_news_provider_cache_age_is_measured_before_helper_refresh(self) -> None:
        from app.providers import news

        now = time.monotonic()
        key = "gdelt:known-query:12"
        news._CACHE[key] = (now - 30, [{"title": "cached"}])
        with (
            mock.patch.object(news, "_build_gdelt_query", return_value="known-query"),
            mock.patch.object(news, "fetch_forex_factory_calendar", return_value=[]),
            mock.patch.object(news, "fetch_fred_yields", return_value={}),
            mock.patch.object(news, "fetch_gdelt_headlines", return_value=[{"title": "cached"}]),
            mock.patch.object(news, "fetch_fed_rss", return_value=[]),
            mock.patch.object(news, "fetch_ecb_rss", return_value=[]),
            mock.patch.object(news, "fetch_eia_rss", return_value=[]),
        ):
            collected = news.collect_all_news(["EURUSD"])
        self.assertTrue(collected["provider_status"]["gdelt"]["cached"])
        self.assertGreaterEqual(collected["provider_status"]["gdelt"]["cache_age_seconds"], 29)
        self.assertEqual(collected["fresh_succeeded_count"], 5)
        news._CACHE.pop(key, None)

    def test_stale_quote_blocks_modify_but_allows_keep(self) -> None:
        calls: list[str] = []
        base = {
            "ledger": _FakeLedger({"D1"}),
            "positions": [{"deal_id": "D1", "instrument": "EURUSD"}],
            "quote_meta": {"EURUSD": {"status": "stale"}},
            "modify_position_fn": lambda args: calls.append("modify") or {"status": "filled"},
            "keep_position_fn": lambda args: calls.append("keep") or {"status": "kept"},
        }
        stale = dispatch_tool(
            "modify_position",
            {"deal_id": "D1", "take_profit": 1.2, "reason": "Move TP only"},
            base,
        )
        self.assertEqual(stale["status"], "rejected")
        self.assertIn("stale", stale["error"].lower())
        self.assertEqual(calls, [])

        kept = dispatch_tool("keep_position", {"deal_id": "D1", "reason": "Hold"}, base)
        self.assertEqual(kept["status"], "kept")

        fresh = dispatch_tool(
            "modify_position",
            {"deal_id": "D1", "take_profit": 1.2, "reason": "Move TP only"},
            {**base, "quote_meta": {"EURUSD": {"status": "fresh"}}},
        )
        self.assertEqual(fresh["status"], "filled")
        self.assertEqual(calls, ["keep", "modify"])

    def test_management_one_action_per_deal_and_final_step_not_false_incomplete(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True
        ai.chat_completion.side_effect = [
            {"choices": [{"message": {"role": "assistant", "tool_calls": [
                _tool_call("keep_position", {"deal_id": "D1", "reason": "Hold structure"}),
            ]}}]},
            {"choices": [{"message": {"role": "assistant", "tool_calls": [
                _tool_call("close_position", {"deal_id": "D1", "reason": "Second action must be blocked"}),
                _tool_call("keep_position", {"deal_id": "D2", "reason": "Hold structure"}),
            ]}}]},
            {"choices": [{"message": {"role": "assistant", "content": "Review complete."}}]},
        ]
        calls: list[str] = []
        result = ManagementExpert().run({
            "ai_client": ai,
            "positions": [
                {"deal_id": "D1", "instrument": "EURUSD", "origin": "bot"},
                {"deal_id": "D2", "instrument": "BTCUSD", "origin": "bot"},
            ],
            "ledger": _FakeLedger({"D1", "D2"}),
            "max_agent_steps": 3,
            "keep_position_fn": lambda args: calls.append(f"keep:{args['deal_id']}") or {"status": "kept"},
            "close_position_fn": lambda args: calls.append(f"close:{args['deal_id']}") or {"status": "filled"},
        })
        self.assertEqual(result.status, "ok")
        self.assertFalse(result.data["hit_step_cap"])
        self.assertEqual(result.data["unreviewed_deals"], [])
        self.assertEqual(calls, ["keep:D1", "keep:D2"])
        self.assertEqual(
            {tool["function"]["name"] for tool in MANAGEMENT_TOOLS} & {"scale_out"},
            set(),
        )

    def test_management_step_cap_and_broker_verification(self) -> None:
        ai = MagicMock(spec=AIClient)
        ai.configured = True
        ai.supports_tool_calling = True
        ai.chat_completion.return_value = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            _tool_call("get_candles", {"instrument": "EURUSD", "timeframe": "15m", "count": 10}),
        ]}}]}
        result = ManagementExpert().run({
            "ai_client": ai,
            "positions": [{"deal_id": "D1", "instrument": "EURUSD"}],
            "max_agent_steps": 1,
            "get_candles_fn": lambda *args: [],
        })
        self.assertEqual(result.status, "incomplete")
        self.assertTrue(result.data["hit_step_cap"])
        self.assertEqual(result.data["unreviewed_deals"], ["D1"])

        blocked = ManagementExpert().run({
            "ai_client": ai,
            "positions": [{"deal_id": "D1", "instrument": "EURUSD"}],
            "broker_positions_verified": False,
        })
        self.assertEqual(blocked.status, "error")
        ai.chat_completion.assert_called_once()

    def _run_pipeline(
        self,
        *,
        news_status: str = "ok",
        proposals: list[dict] | None = None,
        entry_steps: int = 1,
        hit_step_cap: bool = False,
        risk_reviews: list[dict] | None = None,
        risk_steps: int = 1,
        council_status: str = "ok",
        council_verdicts: list[dict] | None = None,
        prior_execution_results: list[dict] | None = None,
    ):
        proposals = proposals if proposals is not None else [{
            "instrument": "EURUSD", "direction": "BUY", "timeframe": "15m",
            "entry": 1.1, "size": 1, "stop_loss": 1.09, "take_profit": 1.12,
            "reason": "test", "confidence": 80,
        }]
        reviews = risk_reviews if risk_reviews is not None else [
            {"instrument": p["instrument"], "decision": "APPROVE", "reason": "Within limits."}
            for p in proposals
        ]
        verdicts = council_verdicts if council_verdicts is not None else [
            {"instrument": p["instrument"], "decision": "APPROVE", "reason": "Approved."}
            for p in proposals
        ]

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            cfg = _config(data_dir)
            ledger = BotLedger(data_dir / "ledger.db")
            audit = AuditStore(data_dir / "audit.db", data_dir / "audit.jsonl")
            scheduler = ScanScheduler(lambda: {}, lambda: 15)
            pipeline = ScanPipeline(MagicMock(), MagicMock(), cfg, ledger, audit, MagicMock(), scheduler)
            pipeline._get_agents = lambda: None
            pipeline._build_costs = lambda eligible: {}
            pipeline._publish_watchlist = lambda *args: None

            def fake_usage(*args, **kwargs):
                pipeline._broker_positions_verified = True
                pipeline._open_positions_snapshot = []
                return {"open_count": 0, "total_risk_pct": 0, "remaining_slots": 3, "remaining_risk_pct": 2.0}

            pipeline._compute_usage = fake_usage
            pipeline._news_expert = MagicMock()
            pipeline._news_expert.run.return_value = MagicMock(
                status="ok",
                data={"biases": {}, "news_status": news_status},
                summary="news", latency_ms=0,
            )
            pipeline._entry_expert = MagicMock()
            pipeline._entry_expert.run.return_value = MagicMock(
                status="ok",
                data={
                    "decisions": [],
                    "proposals": proposals,
                    "steps_used": entry_steps,
                    "hit_step_cap": hit_step_cap,
                },
                summary="entry", latency_ms=0,
            )
            pipeline._risk_officer = MagicMock()
            pipeline._risk_officer.run.return_value = MagicMock(
                status="ok",
                data={"reviews": reviews, "steps_used": risk_steps},
                summary="risk", latency_ms=0,
            )
            pipeline._trade_council = MagicMock()
            pipeline._trade_council.run.return_value = MagicMock(
                status=council_status,
                data={"verdicts": verdicts},
                summary="council", latency_ms=0,
            )
            config = MagicMock()
            config.quote_freshness_seconds = 90
            config.max_agent_steps = 3
            config.bot_mode = "demo"
            pipeline.config = config
            if prior_execution_results:
                pipeline._execution_results = list(prior_execution_results)
                scheduler.set_execution_results(prior_execution_results)

            open_calls: list[dict] = []
            with mock.patch("app.capital.accounts.verify_account_environment", return_value={"balance": {"balance": 10000}, "currency": "USD"}), \
                 mock.patch("app.trading.eligibility.get_eligible_instruments", return_value=[("EURUSD", {"snapshot": {"bid": 1.1, "offer": 1.1001}, "instrument": {}}, "")]), \
                 mock.patch("app.capital.prices.get_closed_candles", return_value=[{"close": 1.1}] * 220), \
                 mock.patch("app.trading.summaries.build_all_summaries", return_value={}), \
                 mock.patch("app.storage.settings_store.load_runtime_settings", return_value={"max_concurrent_trades": 3, "max_risk_percent": 2.0}), \
                 mock.patch("app.scheduler.pipeline.register_tool_handlers", side_effect=lambda c: {**c, "open_position_fn": lambda args: open_calls.append(args) or {"status": "filled"}}):
                pipeline.capital.ensure_session = MagicMock()
                pipeline.ledger.reconcile = MagicMock()
                result = pipeline.run()

        return result, open_calls, scheduler

    def test_pipeline_blocks_proposal_without_risk_review_or_fresh_news(self) -> None:
        result, open_calls, scheduler = self._run_pipeline(risk_steps=0, risk_reviews=[])
        self.assertEqual(open_calls, [])
        self.assertEqual(result["agent_statuses"]["execution"]["status"], "error")
        self.assertEqual(result["execution_results"], [])
        stage_info = scheduler.status()["stage_info"]
        self.assertIn("blocked", json.dumps(stage_info).lower())

        result, open_calls, _ = self._run_pipeline(news_status="stale-cache")
        self.assertEqual(open_calls, [])
        self.assertEqual(result["agent_statuses"]["execution"]["status"], "error")
        self.assertEqual(result["execution_results"], [])

    def test_pipeline_entry_step_cap_dedupe_and_cycle_result_reset(self) -> None:
        duplicate_proposals = [
            {"instrument": "EURUSD", "direction": "BUY", "entry": 1.1, "size": 1, "stop_loss": 1.09, "take_profit": 1.12, "reason": "Buy first"},
            {"instrument": "EURUSD", "direction": "SELL", "entry": 1.1, "size": 1, "stop_loss": 1.11, "take_profit": 1.08, "reason": "Duplicate"},
        ]
        result, open_calls, scheduler = self._run_pipeline(
            proposals=duplicate_proposals,
            entry_steps=3,
            hit_step_cap=True,
            prior_execution_results=[{"status": "filled", "deal_id": "OLD"}],
        )
        self.assertEqual(len(result["proposals"]), 1)
        self.assertEqual(len(open_calls), 1)
        self.assertEqual(result["agent_statuses"]["entry_expert"]["status"], "incomplete")
        self.assertNotIn("OLD", json.dumps(result["execution_results"]))
        self.assertEqual(scheduler.status()["execution_results"], [])

    def test_council_error_never_executes_approved_proposal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            cfg = _config(data_dir)
            ledger = BotLedger(data_dir / "ledger.db")
            audit = AuditStore(data_dir / "audit.db", data_dir / "audit.jsonl")
            scheduler = ScanScheduler(lambda: {}, lambda: 15)
            pipeline = ScanPipeline(MagicMock(), MagicMock(), cfg, ledger, audit, MagicMock(), scheduler)
            pipeline._get_agents = lambda: None
            pipeline._build_costs = lambda eligible: {}
            pipeline._publish_watchlist = lambda *args: None
            pipeline._compute_usage = lambda *args, **kwargs: {"open_count": 0, "total_risk_pct": 0}
            pipeline._news_expert = MagicMock()
            pipeline._news_expert.run.return_value = MagicMock(
                status="ok", data={"biases": {}, "news_status": "ok"}, summary="news", latency_ms=0
            )
            pipeline._entry_expert = MagicMock()
            pipeline._entry_expert.run.return_value = MagicMock(
                status="ok",
                data={"decisions": [], "proposals": [{
                    "instrument": "EURUSD", "direction": "BUY", "timeframe": "15m",
                    "entry": 1.1, "size": 1, "stop_loss": 1.09, "take_profit": 1.12,
                    "reason": "test", "confidence": 80,
                }], "steps_used": 1},
                summary="proposal", latency_ms=0,
            )
            pipeline._risk_officer = MagicMock()
            pipeline._risk_officer.run.return_value = MagicMock(
                status="ok", data={"reviews": [{"instrument": "EURUSD", "decision": "APPROVE"}]},
                summary="risk approved", latency_ms=0,
            )
            pipeline._trade_council = MagicMock()
            pipeline._trade_council.run.return_value = MagicMock(
                status="error", data={"verdicts": [{"instrument": "EURUSD", "decision": "APPROVE"}]},
                summary="council failed", latency_ms=0,
            )
            config = MagicMock()
            config.quote_freshness_seconds = 90
            config.max_agent_steps = 3
            config.bot_mode = "demo"
            pipeline.config = config

            with mock.patch("app.capital.accounts.verify_account_environment", return_value={"balance": {"balance": 10000}, "currency": "USD"}), \
                 mock.patch("app.trading.eligibility.get_eligible_instruments", return_value=[("EURUSD", {"snapshot": {"bid": 1.1, "offer": 1.1001}, "instrument": {}}, "")]), \
                 mock.patch("app.capital.prices.get_closed_candles", return_value=[{"close": 1.1}] * 220), \
                 mock.patch("app.trading.summaries.build_all_summaries", return_value={"EURUSD": {"timeframes": {}}}), \
                 mock.patch("app.storage.settings_store.load_runtime_settings", return_value={"max_concurrent_trades": 3, "max_risk_percent": 2.0}):
                pipeline.capital.ensure_session = MagicMock()
                pipeline.capital.get_positions.return_value = []
                pipeline.ledger.reconcile = MagicMock()
                open_calls: list[dict] = []
                with mock.patch("app.scheduler.pipeline.register_tool_handlers", side_effect=lambda c: {**c, "open_position_fn": lambda args: open_calls.append(args) or {"status": "filled"}}):
                    result = pipeline.run()

            self.assertEqual(open_calls, [])
            self.assertEqual(result["agent_statuses"]["trade_council"]["status"], "error")
            self.assertEqual(result["agent_statuses"]["execution"]["status"], "error")
            self.assertEqual(result["execution_results"], [])


if __name__ == "__main__":
    unittest.main()
