"""Canonical 24-instrument watchlist, epic mapping, and market metadata."""

from __future__ import annotations

WATCHLIST: tuple[str, ...] = (
    "AUDCAD",
    "AUDJPY",
    "AUDUSD",
    "BTCUSD",
    "ETHUSD",
    "EURAUD",
    "EURCAD",
    "EURCHF",
    "EURGBP",
    "EURJPY",
    "EURNZD",
    "EURUSD",
    "GBPAUD",
    "GBPCAD",
    "GBPCHF",
    "GBPJPY",
    "GBPNZD",
    "GBPUSD",
    "NZDUSD",
    "USDCAD",
    "USDCHF",
    "USDJPY",
    "XAGUSD",
    "XAUUSD",
)

# Explicit canonical display name -> Capital.com epic mapping
EPIC_MAP: dict[str, str] = {
    "AUDCAD": "AUDCAD",
    "AUDJPY": "AUDJPY",
    "AUDUSD": "AUDUSD",
    "BTCUSD": "BTCUSD",
    "ETHUSD": "ETHUSD",
    "EURAUD": "EURAUD",
    "EURCAD": "EURCAD",
    "EURCHF": "EURCHF",
    "EURGBP": "EURGBP",
    "EURJPY": "EURJPY",
    "EURNZD": "EURNZD",
    "EURUSD": "EURUSD",
    "GBPAUD": "GBPAUD",
    "GBPCAD": "GBPCAD",
    "GBPCHF": "GBPCHF",
    "GBPJPY": "GBPJPY",
    "GBPNZD": "GBPNZD",
    "GBPUSD": "GBPUSD",
    "NZDUSD": "NZDUSD",
    "USDCAD": "USDCAD",
    "USDCHF": "USDCHF",
    "USDJPY": "USDJPY",
    "XAGUSD": "SILVER",
    "XAUUSD": "GOLD",
}

# Fallback candidate epics when verifying against Capital.com account
EPIC_CANDIDATES: dict[str, tuple[str, ...]] = {
    "XAGUSD": ("SILVER", "XAGUSD"),
    "XAUUSD": ("GOLD", "XAUUSD"),
    "BTCUSD": ("BTCUSD", "BITCOIN"),
    "ETHUSD": ("ETHUSD", "ETHEREUM"),
}

ASSET_CLASS: dict[str, str] = {
    "BTCUSD": "CRYPTO",
    "ETHUSD": "CRYPTO",
    "XAGUSD": "COMMODITY",
    "XAUUSD": "COMMODITY",
}


def get_asset_class(instrument: str) -> str:
    return ASSET_CLASS.get(instrument, "FX")


def get_base_quote(instrument: str) -> tuple[str, str]:
    if len(instrument) == 6:
        return instrument[:3], instrument[3:]
    return instrument, "USD"


BROKER_TO_CANONICAL: dict[str, str] = {
    **{epic.upper(): inst for inst, epic in EPIC_MAP.items()},
    **{
        cand.upper(): inst
        for inst, cands in EPIC_CANDIDATES.items()
        for cand in cands
    },
}


def resolve_canonical_instrument(symbol: str, details_map: dict[str, dict] | None = None) -> str:
    """Resolve any broker epic or canonical symbol back to canonical watchlist symbol."""
    clean = str(symbol or "").strip().upper()
    if not clean:
        return ""
    if clean in WATCHLIST:
        return clean
    if clean in BROKER_TO_CANONICAL:
        return BROKER_TO_CANONICAL[clean]
    if details_map:
        for inst, details in details_map.items():
            if not isinstance(details, dict):
                continue
            resolved = str(
                details.get("resolved_epic")
                or (details.get("instrument") or {}).get("epic")
                or ""
            ).strip().upper()
            if resolved == clean:
                return inst
    return clean


def resolve_broker_epic(instrument: str, details_map: dict[str, dict] | None = None) -> str:
    """Resolve a canonical instrument to the verified Capital.com epic when available."""
    canonical = resolve_canonical_instrument(instrument, details_map=details_map)
    if details_map and canonical in details_map:
        details = details_map[canonical] or {}
        resolved = str(
            details.get("resolved_epic")
            or (details.get("instrument") or {}).get("epic")
            or ""
        ).strip()
        if resolved:
            return resolved
    return EPIC_MAP.get(canonical, canonical or str(instrument or "").strip().upper())

