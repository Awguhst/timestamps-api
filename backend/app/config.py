"""Environment-driven settings. Only the provider keys have no usable default."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
PLACEHOLDERS = {"", "your_api_key_here", "your_anthropic_secret_here", "replace_me", "changeme"}
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
EFFORTS = ("low", "medium", "high")
AUTO_LANGUAGE = {"", "auto", "detect"}
MAX_BUDGET_USD = 20.0


def _resolve(value: str) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve()


def _int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name} must be a whole number.") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false.")


def _list(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _language(value: str) -> str:
    value = value.strip().lower()
    if value in AUTO_LANGUAGE:
        return "auto"
    if not re.fullmatch(r"[a-z]{2,3}", value):
        raise ValueError("TRANSCRIPTION_LANGUAGE must be an ISO 639 code such as bul or eng, or auto.")
    return value


@dataclass(frozen=True)
class Settings:
    elevenlabs_api_key: str = field(default="", repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    data_dir: Path = ROOT / "data"
    analysis_minutes: int = 30              # at most this much of every recording is transcribed and analysed
    analysis_step_minutes: int = 15         # transcribed in steps of this length; the next step only if the show has not started
    transcription_language: str = "bul"     # ISO 639-3 code for Scribe, or "auto"
    anthropic_model: str = DEFAULT_MODEL    # must be in the price list (costs.py)
    anthropic_effort: str = DEFAULT_EFFORT  # how much Claude may think: low is cheapest, high most thorough
    max_upload_mb: int = 2048
    max_concurrent_jobs: int = 2
    anthropic_budget_usd: float = MAX_BUDGET_USD
    cache_ttl_hours: int = 168
    elevenlabs_timeout_seconds: int = 1800
    anthropic_timeout_seconds: int = 300
    elevenlabs_usd_per_hour: float = 0.20   # Scribe v2 list price, USD per audio hour
    cors_origins: tuple[str, ...] = ("*",)
    web_ui: bool = True
    frontend_dir: Path = ROOT / "frontend"

    @classmethod
    def from_env(cls) -> "Settings":
        # A local .env wins over stale shell variables; deployments (Docker,
        # Railway) have no .env file and use their environment directly.
        load_dotenv(ROOT / ".env", override=True)
        data_dir = os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "./data"
        # The cap used to be the translation budget; an existing setting keeps working.
        raw_budget = (os.getenv("ANTHROPIC_BUDGET_USD", "").strip()
                      or os.getenv("TRANSLATION_BUDGET_USD", "").strip() or str(MAX_BUDGET_USD))
        try:
            budget = float(raw_budget)
        except ValueError:
            raise ValueError("ANTHROPIC_BUDGET_USD must be a number.") from None
        if not math.isfinite(budget) or not 0 < budget <= MAX_BUDGET_USD:
            raise ValueError(f"ANTHROPIC_BUDGET_USD must be above 0 and at most the app's ${MAX_BUDGET_USD:.0f} safety cap.")
        try:
            scribe_rate = float(os.getenv("ELEVENLABS_STT_USD_PER_HOUR", "").strip() or "0.20")
        except ValueError:
            raise ValueError("ELEVENLABS_STT_USD_PER_HOUR must be a number.") from None
        if not math.isfinite(scribe_rate) or scribe_rate < 0:
            raise ValueError("ELEVENLABS_STT_USD_PER_HOUR must be 0 or more.")
        effort = os.getenv("ANTHROPIC_EFFORT", "").strip().lower() or DEFAULT_EFFORT
        if effort not in EFFORTS:
            raise ValueError(f"ANTHROPIC_EFFORT must be one of: {', '.join(EFFORTS)}.")
        minutes = _int("ANALYSIS_MINUTES", 30, 1, 240)
        step = _int("ANALYSIS_STEP_MINUTES", min(15, minutes), 1, 240)
        if step > minutes:
            raise ValueError("ANALYSIS_STEP_MINUTES cannot be larger than ANALYSIS_MINUTES.")
        return cls(
            elevenlabs_api_key=os.getenv("ELEVENLABS_API_KEY", "").strip(),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            api_keys=_list(os.getenv("API_KEYS", "") or os.getenv("API_KEY", "")),
            data_dir=_resolve(data_dir),
            analysis_minutes=minutes,
            analysis_step_minutes=step,
            transcription_language=_language(os.getenv("TRANSCRIPTION_LANGUAGE", "bul")),
            anthropic_model=os.getenv("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL,
            anthropic_effort=effort,
            max_upload_mb=_int("MAX_UPLOAD_MB", 2048, 1, 20_480),
            max_concurrent_jobs=_int("MAX_CONCURRENT_JOBS", 2, 1, 32),
            anthropic_budget_usd=budget,
            cache_ttl_hours=_int("CACHE_TTL_HOURS", 168, 0, 24 * 365),
            elevenlabs_timeout_seconds=_int("ELEVENLABS_TIMEOUT_SECONDS", 1800, 30, 7200),
            anthropic_timeout_seconds=_int("ANTHROPIC_TIMEOUT_SECONDS", 300, 10, 900),
            elevenlabs_usd_per_hour=scribe_rate,
            cors_origins=_list(os.getenv("CORS_ORIGINS", "*")) or ("*",),
            web_ui=_bool("ENABLE_WEB_UI", True),
        )

    @property
    def analysis_seconds(self) -> int:
        return self.analysis_minutes * 60

    @property
    def analysis_step_seconds(self) -> int:
        return min(self.analysis_step_minutes, self.analysis_minutes) * 60

    @property
    def language_code(self) -> str | None:
        """The language sent to Scribe; None lets it detect the language."""
        return None if self.transcription_language in AUTO_LANGUAGE else self.transcription_language

    @property
    def transcription_configured(self) -> bool:
        return self.elevenlabs_api_key not in PLACEHOLDERS

    @property
    def anthropic_configured(self) -> bool:
        return self.anthropic_api_key not in PLACEHOLDERS

    @property
    def auth_required(self) -> bool:
        return bool(self.api_keys)

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def ledger_path(self) -> Path:
        # Earlier versions kept the lifetime spending ledger under other names.
        # Keep using an existing one so a redeploy can never reset recorded spend.
        for legacy in (self.data_dir / "jobs" / ".translation-budget.json",
                       self.data_dir / "translation-budget.json"):
            if legacy.exists():
                return legacy
        return self.data_dir / "claude-budget.json"

    @property
    def costs_path(self) -> Path:
        """Append-only record of what every provider request cost (JSON Lines)."""
        return self.data_dir / "costs.jsonl"

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.elevenlabs_api_key, self.anthropic_api_key, *self.api_keys) if s)

    def redact(self, message: str) -> str:
        for secret in self.secrets:
            message = message.replace(secret, "[redacted]")
        return message
