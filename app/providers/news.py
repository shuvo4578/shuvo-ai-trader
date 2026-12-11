"""Macro & market news collectors with per-provider caching and error isolation."""

from __future__ import annotations

import csv
import io
import logging
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

import requests

from config.settings import (
    ECB_RSS_URL,
    EIA_RSS_URL,
    FED_RSS_URL,
    FOREX_FACTORY_FEED_URL,
    FRED_DGS10_CSV_URL,
    FRED_DGS2_CSV_URL,
    GDELT_DOC_API_URL,
)

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": "AITraderBot/1.0 (+local-termux)",
    "Accept": "application/json, application/xml, text/xml, text/csv, */*",
}

_CACHE: dict[str, tuple[float, Any]] = {}
_PROVIDER_TTL_SECONDS: dict[str, int] = {
    "forex_factory": 900,
    "fred_yields": 1800,
    "gdelt": 300,
    "fed_rss": 900,
    "ecb_rss": 900,
    "eia_rss": 900,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_cached(key: str) -> Any | None:
    entry = _CACHE.get(key)
    if not entry:
        return None
    ts, value = entry
    ttl = _PROVIDER_TTL_SECONDS.get(key, 300)
    if (time.monotonic() - ts) < ttl:
        return value
    return None


def _set_cached(key: str, value: Any) -> None:
    _CACHE[key] = (time.monotonic(), value)


def _fresh_cache_age(key: str, ttl: int) -> float | None:
    """Return a cache entry's age before a fetch starts, or None if absent/expired."""
    entry = _CACHE.get(key)
    if not entry:
        return None
    age = time.monotonic() - entry[0]
    if age >= ttl:
        return None
    return age


def clear_news_cache() -> None:
    _CACHE.clear()


def _parse_rss_items(xml_text: str | bytes, source_name: str, limit: int = 12) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    # Parse raw bytes when available: XML declarations and UTF-8 BOMs are handled
    # correctly there, while a mis-decoded str (BOM shown as "ï»¿") is not well-formed.
    if isinstance(xml_text, bytes):
        payload: bytes | str = xml_text
    else:
        text = (xml_text or "").lstrip("﻿ \t\r\n")
        if text.startswith("ï»¿"):
            text = text[3:]
        payload = text
    root = ET.fromstring(payload)

    # Standard RSS 2.0 <channel><item>
    for item in root.findall(".//item")[:limit]:
        title = (item.findtext("title") or "").strip()
        pub_date = (item.findtext("pubDate") or item.findtext("dc:date") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if title:
            items.append(
                {
                    "source": source_name,
                    "title": title[:220],
                    "published_at": pub_date or _utc_now_iso(),
                    "event_type": "published",
                    "url": link,
                    "summary": desc[:240],
                }
            )

    if items:
        return items

    # Atom fallback <entry>
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//atom:entry", ns)[:limit]:
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        updated = (entry.findtext("atom:updated", default="", namespaces=ns) or "").strip()
        summary = (entry.findtext("atom:summary", default="", namespaces=ns) or "").strip()
        if title:
            items.append(
                {
                    "source": source_name,
                    "title": title[:220],
                    "published_at": updated or _utc_now_iso(),
                    "event_type": "published",
                    "url": "",
                    "summary": summary[:240],
                }
            )
    return items


def fetch_forex_factory_calendar(timeout: int = 15) -> list[dict[str, Any]]:
    """Fetch weekly Forex Factory economic calendar JSON."""
    cached = _get_cached("forex_factory")
    if cached is not None:
        return cached

    resp = requests.get(FOREX_FACTORY_FEED_URL, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    raw = resp.json()
    if not isinstance(raw, list):
        raise ValueError("Unexpected Forex Factory response format")

    events: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        events.append(
            {
                "source": "forex_factory",
                "title": str(row.get("title") or "").strip()[:180],
                "country": str(row.get("country") or "").strip().upper(),
                "date": str(row.get("date") or "").strip(),
                "impact": str(row.get("impact") or "").strip(),
                "forecast": str(row.get("forecast") or "").strip(),
                "previous": str(row.get("previous") or "").strip(),
                "actual": str(row.get("actual") or "").strip(),
                "event_type": "published" if row.get("actual") else "scheduled",
            }
        )

    _set_cached("forex_factory", events)
    return events


def _fetch_fred_series_latest(url: str, series_id: str, timeout: int = 15) -> dict[str, Any]:
    resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    reader = csv.DictReader(io.StringIO(resp.text))
    latest_date = ""
    latest_val: float | None = None
    prev_val: float | None = None

    for row in reader:
        val_str = (row.get(series_id) or "").strip()
        date_str = (row.get("DATE") or row.get("observation_date") or "").strip()
        if not val_str or val_str == ".":
            continue
        try:
            num = float(val_str)
        except ValueError:
            continue
        prev_val = latest_val
        latest_val = num
        latest_date = date_str

    return {
        "series": series_id,
        "date": latest_date,
        "value": latest_val,
        "previous": prev_val,
        "event_type": "published",
    }


def fetch_fred_yields(timeout: int = 15) -> dict[str, Any]:
    """Fetch daily U.S. 2Y (DGS2) and 10Y (DGS10) Treasury yields from FRED CSV."""
    cached = _get_cached("fred_yields")
    if cached is not None:
        return cached

    dgs2 = _fetch_fred_series_latest(FRED_DGS2_CSV_URL, "DGS2", timeout=timeout)
    dgs10 = _fetch_fred_series_latest(FRED_DGS10_CSV_URL, "DGS10", timeout=timeout)
    spread_10_2: float | None = None
    if dgs10["value"] is not None and dgs2["value"] is not None:
        spread_10_2 = round(dgs10["value"] - dgs2["value"], 4)

    result = {
        "source": "fred",
        "fetched_at": _utc_now_iso(),
        "dgs2": dgs2,
        "dgs10": dgs10,
        "spread_10y_2y": spread_10_2,
    }
    _set_cached("fred_yields", result)
    return result


def fetch_gdelt_headlines(query: str, max_results: int = 10, timeout: int = 15) -> list[dict[str, Any]]:
    """Fetch recent headlines from the GDELT DOC 2.0 API."""
    cache_key = f"gdelt:{query}:{max_results}"
    entry = _CACHE.get(cache_key)
    if entry and (time.monotonic() - entry[0]) < _PROVIDER_TTL_SECONDS["gdelt"]:
        return entry[1]

    params = {
        "query": query,
        "mode": "ArtList",
        "maxrecords": str(max(1, min(max_results, 25))),
        "format": "json",
        "sort": "DateDesc",
    }
    resp = requests.get(GDELT_DOC_API_URL, params=params, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    try:
        data = resp.json()
    except requests.JSONDecodeError as exc:
        raise ValueError("GDELT returned non-JSON content") from exc
    articles = data.get("articles") if isinstance(data, dict) else None
    if not isinstance(articles, list):
        articles = []

    headlines: list[dict[str, Any]] = []
    for art in articles[:max_results]:
        if not isinstance(art, dict):
            continue
        title = str(art.get("title") or "").strip()
        if not title:
            continue
        headlines.append(
            {
                "source": "gdelt",
                "title": title[:220],
                "published_at": str(art.get("seendate") or _utc_now_iso()),
                "domain": str(art.get("domain") or ""),
                "event_type": "published",
            }
        )

    _CACHE[cache_key] = (time.monotonic(), headlines)
    return headlines


def fetch_fed_rss(timeout: int = 15) -> list[dict[str, Any]]:
    cached = _get_cached("fed_rss")
    if cached is not None:
        return cached
    resp = requests.get(FED_RSS_URL, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    items = _parse_rss_items(resp.content, "federal_reserve")
    _set_cached("fed_rss", items)
    return items


def fetch_ecb_rss(timeout: int = 15) -> list[dict[str, Any]]:
    cached = _get_cached("ecb_rss")
    if cached is not None:
        return cached
    resp = requests.get(ECB_RSS_URL, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    items = _parse_rss_items(resp.content, "ecb")
    _set_cached("ecb_rss", items)
    return items


def fetch_eia_rss(timeout: int = 15) -> list[dict[str, Any]]:
    cached = _get_cached("eia_rss")
    if cached is not None:
        return cached
    resp = requests.get(EIA_RSS_URL, headers=_DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    items = _parse_rss_items(resp.content, "eia")
    _set_cached("eia_rss", items)
    return items


def _build_gdelt_query(instruments: list[str]) -> str:
    terms = ["forex", "central bank", "interest rate", "inflation"]
    joined = " ".join(instruments)
    if "BTCUSD" in joined or "ETHUSD" in joined:
        terms.extend(["Bitcoin", "Ethereum"])
    if "XAUUSD" in joined:
        terms.append("gold")
    if "XAGUSD" in joined:
        terms.append("silver")
    return " OR ".join(f'"{t}"' if " " in t else t for t in terms)


def collect_all_news(instruments: list[str]) -> dict[str, Any]:
    """Collect all macro/news sources independently, isolating provider failures."""
    collected_at = _utc_now_iso()
    provider_status: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}

    calendar: list[dict[str, Any]] = []
    yields: dict[str, Any] = {}
    headlines: list[dict[str, Any]] = []

    gdelt_query = _build_gdelt_query(instruments)
    providers = [
        ("forex_factory", fetch_forex_factory_calendar, "forex_factory"),
        ("fred_yields", fetch_fred_yields, "fred_yields"),
        ("gdelt", lambda: fetch_gdelt_headlines(gdelt_query, max_results=12), f"gdelt:{gdelt_query}:12"),
        ("fed_rss", fetch_fed_rss, "fed_rss"),
        ("ecb_rss", fetch_ecb_rss, "ecb_rss"),
        ("eia_rss", fetch_eia_rss, "eia_rss"),
    ]

    succeeded = 0
    fresh_succeeded = 0
    for name, fn, cache_key in providers:
        # Measure cache age before calling; a cache hit may be refreshed by the fetch helper.
        pre_age = _fresh_cache_age(cache_key, _PROVIDER_TTL_SECONDS[name])
        try:
            data = fn()
            succeeded += 1
            cached = pre_age is not None
            if not cached:
                fresh_succeeded += 1
            if name == "forex_factory":
                calendar = data
                count = len(data)
            elif name == "fred_yields":
                yields = data
                count = 1
            else:
                headlines.extend(data)
                count = len(data)
            provider_status[name] = {
                "ok": True,
                "count": count,
                "fetched_at": collected_at,
                "cached": cached,
                "cache_age_seconds": round(pre_age, 3) if cached else 0,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.warning("News provider %s failed: %s", name, err_msg)
            errors[name] = err_msg[:200]
            provider_status[name] = {
                "ok": False,
                "error": err_msg[:200],
                "fetched_at": collected_at,
                "cached": False,
                "cache_age_seconds": 0,
            }

    return {
        "collected_at": collected_at,
        "all_failed": succeeded == 0,
        "succeeded_count": succeeded,
        "fresh_succeeded_count": fresh_succeeded,
        "total_providers": len(providers),
        "provider_status": provider_status,
        "errors": errors,
        "calendar": calendar,
        "yields": yields,
        "headlines": headlines,
    }
