"""Application configuration loaded from .env and constants."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"

CAPITAL_DEMO_BASE_URL = "https://demo-api-capital.backend-capital.com"
CAPITAL_LIVE_BASE_URL = "https://api-capital.backend-capital.com"

VALID_BOT_MODES = ("observe", "demo", "live")

FOREX_FACTORY_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FRED_DGS2_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2"
FRED_DGS10_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
GDELT_DOC_API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
FED_RSS_URL = "https://www.federalreserve.gov/feeds/press_all.xml"
ECB_RSS_URL = "https://www.ecb.europa.eu/rss/press.html"
EIA_RSS_URL = "https://www.eia.gov/rss/press_rss.xml"

DEFAULT_SCAN_INTERVAL_MINUTES = 15
DEFAULT_MANAGEMENT_INTERVAL_MINUTES = 1
DEFAULT_MAX_CONCURRENT_TRADES = 3
DEFAULT_MAX_RISK_PERCENT = 2.0
DEFAULT_MAX_AGENT_STEPS = 20
DEFAULT_QUOTE_FRESHNESS_SECONDS = 90
MIN_CLOSED_CANDLES_REQUIRED = 60


def normalize_openai_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    is_local = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and is_local):
        raise ValueError("OPENAI_BASE_URL must use https (http allowed only for localhost)")
    return url


@dataclass(frozen=True)
class AppConfig:
    openai_api_key: str
    openai_base_url: str
    openai_model: str
    capital_api_key: str
    capital_identifier: str
    capital_api_password: str
    bot_mode: str
    observe_host: str
    bot_host: str
    bot_port: int
    telegram_bot_token: str
    telegram_chat_id: str
    auto_start_scheduler: bool
    max_agent_steps: int
    quote_freshness_seconds: int
    data_dir: Path
    logs_dir: Path

    @property
    def capital_base_url(self) -> str:
        if self.bot_mode == "live":
            return CAPITAL_LIVE_BASE_URL
        if self.bot_mode == "observe" and self.observe_host == "live":
            return CAPITAL_LIVE_BASE_URL
        return CAPITAL_DEMO_BASE_URL

    @property
    def expected_environment(self) -> str:
        if self.bot_mode == "live":
            return "live"
        if self.bot_mode == "observe" and self.observe_host == "live":
            return "live"
        return "demo"

    @property
    def trading_enabled(self) -> bool:
        return self.bot_mode in {"demo", "live"}

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)


def load_config(env_path: Path | None = None) -> AppConfig:
    load_dotenv(dotenv_path=env_path or (BASE_DIR / ".env"), override=False)

    bot_mode = os.getenv("BOT_MODE", "observe").strip().lower()
    if bot_mode not in VALID_BOT_MODES:
        raise ValueError(f"Invalid BOT_MODE={bot_mode!r}. Expected one of {VALID_BOT_MODES}.")

    observe_host = os.getenv("OBSERVE_HOST", "demo").strip().lower()
    if observe_host not in {"demo", "live"}:
        observe_host = "demo"

    raw_openai_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip()
    openai_base_url = normalize_openai_base_url(raw_openai_url) if raw_openai_url else ""

    port_str = os.getenv("BOT_PORT", "8765").strip() or "8765"
    bot_port = int(port_str)

    max_steps = int(os.getenv("MAX_AGENT_STEPS", str(DEFAULT_MAX_AGENT_STEPS)).strip() or DEFAULT_MAX_AGENT_STEPS)
    freshness = int(os.getenv("QUOTE_FRESHNESS_SECONDS", str(DEFAULT_QUOTE_FRESHNESS_SECONDS)).strip() or DEFAULT_QUOTE_FRESHNESS_SECONDS)
    auto_start = os.getenv("AUTO_START_SCHEDULER", "true").strip().lower() in {"1", "true", "yes", "on"}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    return AppConfig(
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        openai_base_url=openai_base_url,
        openai_model=os.getenv("OPENAI_MODEL", "").strip(),
        capital_api_key=os.getenv("CAPITAL_API_KEY", "").strip(),
        capital_identifier=os.getenv("CAPITAL_IDENTIFIER", "").strip(),
        capital_api_password=os.getenv("CAPITAL_API_PASSWORD", "").strip(),
        bot_mode=bot_mode,
        observe_host=observe_host,
        bot_host="127.0.0.1",
        bot_port=bot_port,
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        auto_start_scheduler=auto_start,
        max_agent_steps=max(1, max_steps),
        quote_freshness_seconds=max(10, freshness),
        data_dir=DATA_DIR,
        logs_dir=LOGS_DIR,
    )
