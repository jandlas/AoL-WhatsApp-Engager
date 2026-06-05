"""Configuration loading: .env + config.yaml + programs.yaml.

Both YAML files reload on file mtime change so coordinator edits take effect
without an engine restart. ``.env`` is loaded once per process.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv

from modules.exceptions import ConfigError

CONFIG_PATH = Path("config.yaml")
PROGRAMS_PATH = Path("programs.yaml")

LLMProvider = Literal["auto", "gemini", "claude", "openai", "stub"]
_VALID_PROVIDERS: tuple[str, ...] = ("auto", "gemini", "claude", "openai", "stub")


@dataclass
class AppConfig:
    """Strongly-typed view of config.yaml.

    Lead eligibility is not configurable: the engine processes any row whose
    ``engager_status`` cell is blank and flags it once handled. See
    :mod:`modules.sheet_watcher`.
    """

    initial_message: str
    persona: str
    max_turns: int
    tone: str
    language: str
    handoff_message: str
    poll_interval_minutes: int
    reply_check_interval_minutes: int
    active_prompt_version: str
    browser_idle_timeout_minutes: int
    # Operator-supplied reference facts the responder may state confidently
    # (calling window + per-program format/description/eligibility). Shape:
    # {"calling_window": str, "programs": {name: {...}}, "default": {...}}.
    # Empty by default → the responder defers everything (its prior behavior).
    known_facts: dict


# Module-level caches keyed by file mtime
_config_cache: dict[str, Any] = {"mtime": None, "value": None}
_programs_cache: dict[str, Any] = {"mtime": None, "value": None}
_env_loaded = False


def _ensure_env_loaded() -> None:
    """Idempotent .env load — first call reads .env, subsequent calls no-op."""
    global _env_loaded
    if not _env_loaded:
        load_dotenv()
        _env_loaded = True


def get_config() -> AppConfig:
    """Load and validate config.yaml. Cached until file mtime changes."""
    _ensure_env_loaded()
    if not CONFIG_PATH.exists():
        raise ConfigError(f"Configuration not found: {CONFIG_PATH}")
    mtime = CONFIG_PATH.stat().st_mtime
    if _config_cache["mtime"] == mtime and _config_cache["value"] is not None:
        return _config_cache["value"]
    with CONFIG_PATH.open() as f:
        raw = yaml.safe_load(f) or {}
    try:
        config = AppConfig(
            initial_message=raw["initial_message"],
            persona=raw["persona"],
            max_turns=int(raw.get("max_turns", 5)),
            tone=raw.get("tone", "warm_and_brief"),
            language=raw.get("language", "auto"),
            handoff_message=raw["handoff_message"],
            poll_interval_minutes=int(raw.get("poll_interval_minutes", 2)),
            reply_check_interval_minutes=int(
                raw.get("reply_check_interval_minutes", 3)
            ),
            active_prompt_version=raw.get("active_prompt_version", "v3"),
            browser_idle_timeout_minutes=int(
                raw.get("browser_idle_timeout_minutes", 10)
            ),
            known_facts=raw.get("known_facts", {}) or {},
        )
    except KeyError as e:
        raise ConfigError(f"Missing required config field: {e}") from e
    _config_cache["mtime"] = mtime
    _config_cache["value"] = config
    return config


def get_programs() -> dict[str, Any]:
    """Load programs.yaml. Cached until file mtime changes."""
    if not PROGRAMS_PATH.exists():
        raise ConfigError(f"Programs file not found: {PROGRAMS_PATH}")
    mtime = PROGRAMS_PATH.stat().st_mtime
    if _programs_cache["mtime"] == mtime and _programs_cache["value"] is not None:
        return _programs_cache["value"]
    with PROGRAMS_PATH.open() as f:
        raw = yaml.safe_load(f) or {}
    _programs_cache["mtime"] = mtime
    _programs_cache["value"] = raw
    return raw


def get_llm_provider() -> LLMProvider:
    """Return the configured LLM provider. Defaults to 'auto'."""
    _ensure_env_loaded()
    value = os.getenv("LLM_PROVIDER", "auto").strip().lower()
    if value not in _VALID_PROVIDERS:
        raise ConfigError(
            f"Invalid LLM_PROVIDER: {value!r}. Must be one of: {_VALID_PROVIDERS}"
        )
    return value  # type: ignore[return-value]


def get_demo_mode() -> bool:
    """Return True if running in demo mode (default true)."""
    _ensure_env_loaded()
    value = os.getenv("DEMO_MODE", "true").strip().lower()
    return value in ("true", "1", "yes", "on")
