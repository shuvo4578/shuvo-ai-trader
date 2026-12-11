"""OpenAI function-calling tool schemas and dispatch for all expert agents."""

from __future__ import annotations

import json
import logging
from typing import Any

from config.instruments import WATCHLIST, resolve_canonical_instrument

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tool JSON schemas (OpenAI function-calling format)
# ---------------------------------------------------------------------------

GET_CANDLES_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_candles",
        "description": (
            "Fetch up to 300 closed OHLC candles for a specific instrument and timeframe. "
            "Returns timestamps, open, high, low, close, and volume. Data-only: never trades."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {
                    "type": "string",
                    "description": "Canonical instrument name, e.g. EURUSD, XAUUSD, BTCUSD.",
                },
                "timeframe": {
                    "type": "string",
                    "enum": ["1m", "5m", "15m", "30m", "1h", "4h", "1d"],
                    "description": "Candle timeframe.",
                },
                "count": {
                    "type": "integer",
                    "description": "Number of closed candles to return (1-300).",
                    "minimum": 1,
                    "maximum": 300,
                },
            },
            "required": ["instrument", "timeframe"],
        },
    },
}

GET_CANDLES_MTF_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_candles_mtf",
        "description": (
            "Fetch closed OHLC candles across multiple timeframes for ONE instrument in a single call "
            "for Top-Down Multi-Timeframe (MTF) Price Action / ICT / Structure analysis."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {
                    "type": "string",
                    "description": "Canonical instrument name, e.g. EURUSD, XAUUSD.",
                },
                "timeframes": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["1m", "5m", "15m", "30m", "1h", "4h", "1d"],
                    },
                    "description": "List of timeframes to pull together (e.g. ['1d','4h','1h','15m','5m']).",
                },
                "count": {
                    "type": "integer",
                    "description": "Closed candles per timeframe (1-150, default 60).",
                    "minimum": 1,
                    "maximum": 150,
                },
            },
            "required": ["instrument", "timeframes"],
        },
    },
}

_SETUP_PARAMETERS = {
    "type": "object",
    "properties": {
        "instrument": {"type": "string", "description": "Canonical instrument name."},
        "timeframe": {
            "type": "string",
            "enum": ["1m", "5m", "15m", "30m", "1h", "4h", "1d"],
            "description": "Primary execution timeframe.",
        },
        "direction": {"type": "string", "enum": ["BUY", "SELL"], "description": "Trade direction."},
        "entry": {"type": "number", "description": "Desired entry price (market order near current quote)."},
        "size": {"type": "number", "description": "Position size in instrument units."},
        "stop_loss": {"type": "number", "description": "Broker-side stop loss level."},
        "take_profit": {"type": "number", "description": "Broker-side take profit level."},
        "reason": {"type": "string", "description": "Specific multi-timeframe reasoning in simple Bangla."},
        "confidence": {"type": "integer", "description": "Optional 0-100 AI confidence estimate.", "minimum": 0, "maximum": 100},
    },
    "required": ["instrument", "timeframe", "direction", "entry", "size", "stop_loss", "take_profit", "reason"],
}

OPEN_POSITION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "open_position",
        "description": (
            "Open a new trade position. Python validates MAX_CONCURRENT_TRADES, MAX_RISK_PERCENT, "
            "dealing rules, stop distances, spread, margin, and account/mode checks."
        ),
        "parameters": _SETUP_PARAMETERS,
    },
}

PROPOSE_SETUP_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "propose_setup",
        "description": (
            "Submit a validated candidate trade setup to the Risk & Portfolio Officer and Trade Council "
            "meeting before Capital.com Execution."
        ),
        "parameters": _SETUP_PARAMETERS,
    },
}

SELECT_INSTRUMENTS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "select_instruments",
        "description": "Select the eligible instruments that deserve mandatory raw-candle research, based on the supplied summaries and pair-specific news.",
        "parameters": {
            "type": "object",
            "properties": {
                "instruments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Canonical eligible instruments selected for deep analysis; an empty list is allowed.",
                },
                "reason": {"type": "string", "description": "Bangla explanation of the selection criteria and chosen instruments."},
            },
            "required": ["instruments", "reason"],
        },
    },
}

ENTRY_ANALYSIS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_entry_analysis",
        "description": "Submit the completed raw OHLC analysis for one selected instrument. This is required before any setup or skip decision.",
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string", "description": "Selected canonical instrument."},
                "recommendation": {"type": "string", "enum": ["BUY", "SELL", "WAIT"], "description": "Technical direction after inspecting all supplied raw timeframes."},
                "analysis": {"type": "string", "description": "Detailed Bangla price-action and multi-timeframe analysis grounded in the supplied OHLC candles."},
            },
            "required": ["instrument", "recommendation", "analysis"],
        },
    },
}

SKIP_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "skip",
        "description": "Declare that an eligible instrument will not be traded this cycle with a clear Bangla reason.",
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string", "description": "Canonical instrument name."},
                "reason": {"type": "string", "description": "Specific reason in simple Bangla (WAIT, structure, spread, etc.)."},
            },
            "required": ["instrument", "reason"],
        },
    },
}

# Risk Officer tools
GET_PORTFOLIO_EXPOSURE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_portfolio_exposure",
        "description": "Read current open positions, currency bucket exposure, remaining slots, and remaining risk percent.",
        "parameters": {"type": "object", "properties": {}},
    },
}

AUDIT_SETUP_RISK_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "audit_setup_risk",
        "description": "Audit a proposed setup for spread friction, overnight swap rates, correlation overlap, and estimated portfolio risk.",
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string"},
                "direction": {"type": "string", "enum": ["BUY", "SELL"]},
                "entry": {"type": "number"},
                "stop_loss": {"type": "number"},
                "take_profit": {"type": "number"},
                "size": {"type": "number"},
            },
            "required": ["instrument", "direction", "entry", "stop_loss", "take_profit"],
        },
    },
}

APPROVE_SETUP_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "approve_setup",
        "description": "Recommend APPROVE for a proposed setup with a concise Bangla risk & correlation explanation.",
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string"},
                "reason": {"type": "string", "description": "Bangla risk audit summary."},
            },
            "required": ["instrument", "reason"],
        },
    },
}

VETO_SETUP_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "veto_setup",
        "description": "Recommend VETO for a proposed setup citing concrete correlation, cost, margin, or hard-limit risk in Bangla.",
        "parameters": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string"},
                "reason": {"type": "string", "description": "Specific Bangla veto justification."},
            },
            "required": ["instrument", "reason"],
        },
    },
}

KEEP_POSITION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "keep_position",
        "description": "Leave an existing open position unchanged.",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string", "description": "Deal ID of the open position from the ledger."},
                "reason": {"type": "string", "description": "Specific Bangla reason for keeping."},
            },
            "required": ["deal_id", "reason"],
        },
    },
}

MODIFY_POSITION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "modify_position",
        "description": "Modify stop_loss and/or take_profit of an existing open position (trailing, break-even, profit lock, TP expansion).",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string"},
                "stop_loss": {"type": "number"},
                "take_profit": {"type": "number"},
                "reason": {"type": "string", "description": "Specific Bangla reason for modification."},
            },
            "required": ["deal_id", "reason"],
        },
    },
}

SCALE_IN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "scale_in",
        "description": "Add size to a winning existing open position (added risk counts toward MAX_RISK_PERCENT).",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string"},
                "size": {"type": "number"},
                "stop_loss": {"type": "number"},
                "take_profit": {"type": "number"},
                "reason": {"type": "string", "description": "Specific Bangla reason for scaling in."},
            },
            "required": ["deal_id", "size", "stop_loss", "reason"],
        },
    },
}

SCALE_OUT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "scale_out",
        "description": "Request partial close on an existing open position.",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string"},
                "size": {"type": "number"},
                "reason": {"type": "string"},
            },
            "required": ["deal_id", "size", "reason"],
        },
    },
}

CLOSE_POSITION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "close_position",
        "description": "Exit an existing open position entirely.",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string"},
                "reason": {"type": "string", "description": "Specific Bangla reason for closing."},
            },
            "required": ["deal_id", "reason"],
        },
    },
}

REVERSE_POSITION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "reverse_position",
        "description": "Close the bot's current position, confirm flat exposure, then open the opposite direction.",
        "parameters": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string"},
                "new_direction": {"type": "string", "enum": ["BUY", "SELL"]},
                "size": {"type": "number"},
                "stop_loss": {"type": "number"},
                "take_profit": {"type": "number"},
                "reason": {"type": "string", "description": "Specific Bangla reason for reversal."},
            },
            "required": ["deal_id", "new_direction", "size", "stop_loss", "take_profit", "reason"],
        },
    },
}

ENTRY_SELECTION_TOOLS: list[dict[str, Any]] = [SELECT_INSTRUMENTS_TOOL]
ENTRY_TOOLS: list[dict[str, Any]] = [GET_CANDLES_TOOL, GET_CANDLES_MTF_TOOL, OPEN_POSITION_TOOL, SKIP_TOOL]
ENTRY_COUNCIL_TOOLS: list[dict[str, Any]] = [GET_CANDLES_TOOL, GET_CANDLES_MTF_TOOL, PROPOSE_SETUP_TOOL, SKIP_TOOL]
ENTRY_ANALYSIS_TOOLS: list[dict[str, Any]] = [
    GET_CANDLES_TOOL,
    GET_CANDLES_MTF_TOOL,
    ENTRY_ANALYSIS_TOOL,
    OPEN_POSITION_TOOL,
    SKIP_TOOL,
]
ENTRY_COUNCIL_ANALYSIS_TOOLS: list[dict[str, Any]] = [
    GET_CANDLES_TOOL,
    GET_CANDLES_MTF_TOOL,
    ENTRY_ANALYSIS_TOOL,
    PROPOSE_SETUP_TOOL,
    SKIP_TOOL,
]
RISK_TOOLS: list[dict[str, Any]] = [
    GET_PORTFOLIO_EXPOSURE_TOOL,
    AUDIT_SETUP_RISK_TOOL,
    APPROVE_SETUP_TOOL,
    VETO_SETUP_TOOL,
]
MANAGEMENT_TOOLS: list[dict[str, Any]] = [
    GET_CANDLES_TOOL,
    GET_CANDLES_MTF_TOOL,
    KEEP_POSITION_TOOL,
    MODIFY_POSITION_TOOL,
    SCALE_IN_TOOL,
    CLOSE_POSITION_TOOL,
    REVERSE_POSITION_TOOL,
]

_VALID_TIMEFRAMES = frozenset(["1m", "5m", "15m", "30m", "1h", "4h", "1d"])


def _is_canonical_instrument(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return resolve_canonical_instrument(value) in set(WATCHLIST)


def _get_allowed_names(allowed_tools: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(t["function"]["name"] for t in allowed_tools)


def validate_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    allowed_tools: list[dict[str, Any]],
) -> tuple[bool, str]:
    allowed_names = _get_allowed_names(allowed_tools)
    if tool_name not in allowed_names:
        return False, f"Unknown or disallowed tool '{tool_name}'. Allowed: {sorted(allowed_names)}"

    if not isinstance(arguments, dict):
        return False, f"Tool arguments must be a JSON object, got {type(arguments).__name__}"

    if tool_name == "get_candles":
        return _validate_get_candles(arguments)
    if tool_name == "get_candles_mtf":
        return _validate_get_candles_mtf(arguments)
    if tool_name in {"open_position", "propose_setup"}:
        return _validate_open_position(arguments, prefix=tool_name)
    if tool_name == "skip":
        return _validate_skip(arguments)
    if tool_name == "select_instruments":
        instruments = arguments.get("instruments")
        if not isinstance(instruments, list) or any(not _is_canonical_instrument(inst) for inst in instruments):
            return False, "select_instruments: 'instruments' must be a list of canonical watchlist symbols."
        if not str(arguments.get("reason") or "").strip():
            return False, "select_instruments: 'reason' is required."
        return True, ""
    if tool_name == "submit_entry_analysis":
        if not _is_canonical_instrument(arguments.get("instrument")):
            return False, "submit_entry_analysis: invalid canonical instrument."
        if str(arguments.get("recommendation") or "").upper() not in {"BUY", "SELL", "WAIT"}:
            return False, "submit_entry_analysis: recommendation must be BUY, SELL, or WAIT."
        if not str(arguments.get("analysis") or "").strip():
            return False, "submit_entry_analysis: 'analysis' is required."
        return True, ""
    if tool_name in {"get_portfolio_exposure"}:
        return True, ""
    if tool_name == "audit_setup_risk":
        if not _is_canonical_instrument(arguments.get("instrument")):
            return False, "audit_setup_risk: invalid canonical instrument."
        return True, ""
    if tool_name in {"approve_setup", "veto_setup"}:
        if not _is_canonical_instrument(arguments.get("instrument")):
            return False, f"{tool_name}: invalid canonical instrument."
        if not str(arguments.get("reason") or "").strip():
            return False, f"{tool_name}: 'reason' is required."
        return True, ""
    if tool_name in {"keep_position", "close_position"}:
        return _validate_deal_id_reason(arguments, tool_name)
    if tool_name == "modify_position":
        return _validate_modify_position(arguments)
    if tool_name == "scale_in":
        return _validate_scale_in(arguments)
    if tool_name == "scale_out":
        return _validate_scale_out(arguments)
    if tool_name == "reverse_position":
        return _validate_reverse_position(arguments)
    return True, ""


def _validate_get_candles(args: dict[str, Any]) -> tuple[bool, str]:
    inst = args.get("instrument")
    if not _is_canonical_instrument(inst):
        return False, "get_candles: 'instrument' must be a configured canonical watchlist symbol."
    tf = args.get("timeframe")
    if not tf or tf not in _VALID_TIMEFRAMES:
        return False, f"get_candles: 'timeframe' must be one of {sorted(_VALID_TIMEFRAMES)}."
    count = args.get("count")
    if count is not None:
        try:
            c = int(count)
            if c < 1 or c > 300:
                return False, "get_candles: 'count' must be 1-300."
        except (ValueError, TypeError):
            return False, "get_candles: 'count' must be an integer."
    return True, ""


def _validate_get_candles_mtf(args: dict[str, Any]) -> tuple[bool, str]:
    if not _is_canonical_instrument(args.get("instrument")):
        return False, "get_candles_mtf: 'instrument' must be a configured canonical watchlist symbol."
    tfs = args.get("timeframes")
    if not isinstance(tfs, list) or not tfs:
        return False, "get_candles_mtf: 'timeframes' must be a non-empty list."
    for tf in tfs:
        if tf not in _VALID_TIMEFRAMES:
            return False, f"get_candles_mtf: invalid timeframe '{tf}'."
    count = args.get("count")
    if count is not None:
        try:
            c = int(count)
            if c < 1 or c > 150:
                return False, "get_candles_mtf: 'count' must be 1-150."
        except (ValueError, TypeError):
            return False, "get_candles_mtf: 'count' must be an integer."
    return True, ""


def _validate_open_position(args: dict[str, Any], prefix: str = "open_position") -> tuple[bool, str]:
    required = ("instrument", "timeframe", "direction", "entry", "size", "stop_loss", "take_profit", "reason")
    if not _is_canonical_instrument(args.get("instrument")):
        return False, f"{prefix}: 'instrument' must be a configured canonical watchlist symbol."
    for key in required:
        if key not in args or args[key] is None:
            return False, f"{prefix}: missing required '{key}'."
    if args["timeframe"] not in _VALID_TIMEFRAMES:
        return False, f"{prefix}: invalid timeframe '{args['timeframe']}'."
    if str(args["direction"]).upper() not in ("BUY", "SELL"):
        return False, f"{prefix}: direction must be BUY or SELL, got '{args['direction']}'."
    for price_key in ("entry", "size", "stop_loss", "take_profit"):
        try:
            val = float(args[price_key])
            if not (val > 0 and val == val):
                return False, f"{prefix}: '{price_key}' must be a positive finite number."
        except (ValueError, TypeError):
            return False, f"{prefix}: '{price_key}' must be a number."
    direction = str(args["direction"]).upper()
    entry = float(args["entry"])
    sl = float(args["stop_loss"])
    tp = float(args["take_profit"])
    if direction == "BUY":
        if sl >= entry:
            return False, f"{prefix}: BUY stop_loss ({sl}) must be below entry ({entry})."
        if tp <= entry:
            return False, f"{prefix}: BUY take_profit ({tp}) must be above entry ({entry})."
    else:
        if sl <= entry:
            return False, f"{prefix}: SELL stop_loss ({sl}) must be above entry ({entry})."
        if tp >= entry:
            return False, f"{prefix}: SELL take_profit ({tp}) must be below entry ({entry})."
    conf = args.get("confidence")
    if conf is not None:
        try:
            c = int(conf)
            if c < 0 or c > 100:
                return False, f"{prefix}: 'confidence' must be 0-100."
        except (ValueError, TypeError):
            return False, f"{prefix}: 'confidence' must be an integer."
    if not str(args.get("reason") or "").strip():
        return False, f"{prefix}: 'reason' must be a non-empty string."
    return True, ""


def _validate_skip(args: dict[str, Any]) -> tuple[bool, str]:
    if not _is_canonical_instrument(args.get("instrument")):
        return False, "skip: 'instrument' must be a configured canonical watchlist symbol."
    if not str(args.get("reason") or "").strip():
        return False, "skip: 'reason' is required."
    return True, ""


def _validate_deal_id_reason(args: dict[str, Any], tool_name: str) -> tuple[bool, str]:
    if not str(args.get("deal_id") or "").strip():
        return False, f"{tool_name}: 'deal_id' is required."
    if not str(args.get("reason") or "").strip():
        return False, f"{tool_name}: 'reason' is required."
    return True, ""


def _validate_modify_position(args: dict[str, Any]) -> tuple[bool, str]:
    if not str(args.get("deal_id") or "").strip():
        return False, "modify_position: 'deal_id' is required."
    if not str(args.get("reason") or "").strip():
        return False, "modify_position: 'reason' is required."
    sl = args.get("stop_loss")
    tp = args.get("take_profit")
    if sl is None and tp is None:
        return False, "modify_position: at least one of 'stop_loss' or 'take_profit' must be provided."
    for key, val in [("stop_loss", sl), ("take_profit", tp)]:
        if val is not None:
            try:
                v = float(val)
                if not (v > 0 and v == v):
                    return False, f"modify_position: '{key}' must be a positive finite number."
            except (ValueError, TypeError):
                return False, f"modify_position: '{key}' must be a number."
    return True, ""


def _validate_scale_in(args: dict[str, Any]) -> tuple[bool, str]:
    if not str(args.get("deal_id") or "").strip():
        return False, "scale_in: 'deal_id' is required."
    if not str(args.get("reason") or "").strip():
        return False, "scale_in: 'reason' is required."
    for key in ("size", "stop_loss"):
        val = args.get(key)
        if val is None:
            return False, f"scale_in: '{key}' is required."
        try:
            v = float(val)
            if not (v > 0 and v == v):
                return False, f"scale_in: '{key}' must be a positive finite number."
        except (ValueError, TypeError):
            return False, f"scale_in: '{key}' must be a number."
    tp = args.get("take_profit")
    if tp is not None:
        try:
            v = float(tp)
            if not (v > 0 and v == v):
                return False, "scale_in: 'take_profit' must be a positive finite number."
        except (ValueError, TypeError):
            return False, "scale_in: 'take_profit' must be a number."
    return True, ""


def _validate_scale_out(args: dict[str, Any]) -> tuple[bool, str]:
    if not str(args.get("deal_id") or "").strip():
        return False, "scale_out: 'deal_id' is required."
    if not str(args.get("reason") or "").strip():
        return False, "scale_out: 'reason' is required."
    size = args.get("size")
    if size is None:
        return False, "scale_out: 'size' is required."
    try:
        v = float(size)
        if not (v > 0 and v == v):
            return False, "scale_out: 'size' must be a positive finite number."
    except (ValueError, TypeError):
        return False, "scale_out: 'size' must be a number."
    return True, ""


def _validate_reverse_position(args: dict[str, Any]) -> tuple[bool, str]:
    if not str(args.get("deal_id") or "").strip():
        return False, "reverse_position: 'deal_id' is required."
    if str(args.get("new_direction") or "").upper() not in ("BUY", "SELL"):
        return False, "reverse_position: 'new_direction' must be BUY or SELL."
    if not str(args.get("reason") or "").strip():
        return False, "reverse_position: 'reason' is required."
    for key in ("size", "stop_loss", "take_profit"):
        val = args.get(key)
        if val is None:
            return False, f"reverse_position: '{key}' is required."
        try:
            v = float(val)
            if not (v > 0 and v == v):
                return False, f"reverse_position: '{key}' must be a positive finite number."
        except (ValueError, TypeError):
            return False, f"reverse_position: '{key}' must be a number."
    return True, ""


def parse_tool_arguments(raw_arguments: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
    return {}


def _instrument_for_deal(context: dict[str, Any], deal_id: str) -> str:
    """Resolve a deal's canonical instrument from live positions or the ledger."""
    details_map = context.get("details_map")
    for pos in context.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        if str(pos.get("deal_id") or pos.get("dealId") or "") == deal_id:
            return resolve_canonical_instrument(
                str(pos.get("instrument") or pos.get("epic") or ""), details_map,
            )
    ledger = context.get("ledger")
    if ledger is not None and hasattr(ledger, "get_position"):
        entry = ledger.get_position(deal_id) or {}
        if isinstance(entry, dict) and entry.get("epic"):
            return resolve_canonical_instrument(str(entry["epic"]), details_map)
    return ""


def dispatch_tool(
    tool_name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    fn_map: dict[str, str] = {
        "get_candles": "get_candles_fn",
        "get_candles_mtf": "get_candles_mtf_fn",
        "select_instruments": "select_instruments_fn",
        "submit_entry_analysis": "submit_entry_analysis_fn",
        "open_position": "open_position_fn",
        "propose_setup": "propose_setup_fn",
        "skip": "skip_fn",
        "get_portfolio_exposure": "get_portfolio_exposure_fn",
        "audit_setup_risk": "audit_setup_risk_fn",
        "approve_setup": "approve_setup_fn",
        "veto_setup": "veto_setup_fn",
        "keep_position": "keep_position_fn",
        "modify_position": "modify_position_fn",
        "scale_in": "scale_in_fn",
        "scale_out": "scale_out_fn",
        "close_position": "close_position_fn",
        "reverse_position": "reverse_position_fn",
    }

    context_key = fn_map.get(tool_name)
    if not context_key:
        return {"status": "rejected", "error": f"Unknown tool '{tool_name}'"}

    if tool_name in {"get_candles", "get_candles_mtf", "open_position", "propose_setup", "skip", "submit_entry_analysis"}:
        instrument = resolve_canonical_instrument(str(arguments.get("instrument") or ""), context.get("details_map"))
        allowed_raw = context.get("eligible_instruments")
        allowed = (
            {resolve_canonical_instrument(x, context.get("details_map")) for x in allowed_raw}
            if allowed_raw is not None
            else set(WATCHLIST)
        )
        if instrument not in allowed:
            return {"status": "rejected", "error": f"Instrument '{instrument}' is not in the eligible candidate set"}

        # Selected pairs must be deeply analysed on raw candles before any final decision.
        if tool_name in {"propose_setup", "open_position", "skip"} and context.get("require_raw_review"):
            reviewed = context.get("analyzed_instruments") or set()
            if instrument not in reviewed:
                return {
                    "status": "rejected",
                    "error": (
                        f"Raw-candle analysis for '{instrument}' is missing. Call submit_entry_analysis "
                        "after inspecting all supplied timeframes before proposing or skipping."
                    ),
                }

    if tool_name in {"open_position", "propose_setup"} and context.get("broker_positions_verified") is False:
        return {"status": "rejected", "error": "Broker positions are not verified; new trades are blocked."}

    if tool_name in {"keep_position", "modify_position", "scale_in", "scale_out", "close_position", "reverse_position"}:
        ledger = context.get("ledger")
        deal_id = str(arguments.get("deal_id") or "")
        if ledger is None or not ledger.is_bot_position(deal_id):
            return {"status": "rejected", "error": f"Deal '{deal_id}' is not owned by the bot ledger"}

        if tool_name in {"modify_position", "scale_in", "reverse_position"}:
            instrument = _instrument_for_deal(context, deal_id)
            quote_meta = context.get("quote_meta") or {}
            quote = quote_meta.get(instrument) or {}
            if str(quote.get("status") or "").lower() == "stale":
                return {"status": "rejected", "error": f"Cannot {tool_name}: quote for {instrument} is stale."}

    handler = context.get(context_key)
    if handler is None:
        return {"status": "rejected", "error": f"No handler registered for '{tool_name}'"}

    try:
        if tool_name == "get_candles":
            instrument = resolve_canonical_instrument(str(arguments.get("instrument") or ""), context.get("details_map"))
            timeframe = str(arguments.get("timeframe") or "")
            count = int(arguments.get("count") or 200)
            result = handler(instrument, timeframe, count)
        elif tool_name == "get_candles_mtf":
            instrument = resolve_canonical_instrument(str(arguments.get("instrument") or ""), context.get("details_map"))
            tfs = [str(x) for x in (arguments.get("timeframes") or [])]
            count = int(arguments.get("count") or 60)
            result = handler(instrument, tfs, count)
        else:
            result = handler(arguments)

        if isinstance(result, dict):
            return result
        return {"status": "ok", "data": result}
    except Exception as exc:
        logger.warning("Tool dispatch error for %s (%s)", tool_name, type(exc).__name__)
        return {"status": "error", "error": f"{type(exc).__name__}: tool execution failed"}
