"""Load and validate config.toml."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

POE2_EXCHANGE_TYPES = [
    "Currency", "Fragments", "Abyss", "UncutGems", "LineageSupportGems",
    "Essences", "SoulCores", "Idols", "Runes", "Ritual", "Expedition",
    "Delirium", "Breach", "Verisium", "Forgemarks",
]
POE2_ITEM_TYPES = [
    "UniqueWeapons", "UniqueArmours", "UniqueAccessories", "UniqueFlasks",
    "UniqueCharms", "UniqueJewels", "UniqueSanctumRelics", "UniqueTablets",
    "PrecursorTablets",
]

PLACEHOLDER_CONTACTS = {"", "you@example.com", "<your email>"}


class ConfigError(Exception):
    pass


@dataclass
class SafetyConfig:
    max_retries: int = 3
    max_consecutive_errors: int = 3   # circuit breaker trips after this many
    breaker_hours: float = 24.0       # how long a tripped source stays off
    request_timeout_seconds: float = 30.0


@dataclass
class CxConfig:
    enabled: bool = True
    realm: str = "poe2"
    base_url: str = "https://web.poecdn.com/api/currency-exchange"
    backfill_hours: int = 48
    max_pages_per_run: int = 72
    min_interval_seconds: float = 5.0


@dataclass
class NinjaConfig:
    enabled: bool = True
    base_url: str = "https://poe.ninja/poe2/api/economy"
    league: str = ""                  # blank = current challenge league
    exchange_types: list[str] = field(default_factory=lambda: list(POE2_EXCHANGE_TYPES))
    item_types: list[str] = field(default_factory=lambda: list(POE2_ITEM_TYPES))
    min_interval_seconds: float = 5.0


@dataclass
class PublishConfig:
    history_days: int = 14
    trend_days: int = 7
    icon_budget: int = 400             # new icons downloaded per run (each one only ever once)
    icon_interval_seconds: float = 0.5


@dataclass
class Config:
    app_name: str
    app_version: str
    contact: str
    db_path: Path
    run_minute: int
    safety: SafetyConfig
    cx: CxConfig
    ninja: NinjaConfig
    publish: PublishConfig = field(default_factory=PublishConfig)

    @property
    def user_agent(self) -> str:
        return f"{self.app_name}/{self.app_version} (contact: {self.contact})"


def _section(raw: dict, name: str, cls):
    data = raw.get(name, {}) or {}
    known = {f for f in cls.__dataclass_fields__}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"Unknown keys in [{name}]: {', '.join(sorted(unknown))}")
    return cls(**data)


def load_config(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"{path} not found. Use publisher.toml from the repo root, or pass --config."
        )
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    return config_from_dict(raw)


def config_from_dict(raw: dict) -> Config:
    general = raw.get("general", {})
    # On GitHub Actions the contact comes from the repo variable POE2SA_CONTACT,
    # so the email never has to be committed to the repo.
    contact = (os.environ.get("POE2SA_CONTACT") or str(general.get("contact", ""))).strip()
    if contact in PLACEHOLDER_CONTACTS or "@" not in contact:
        raise ConfigError(
            "No contact email. Set the POE2SA_CONTACT repository variable on GitHub "
            "(or [general] contact for local runs). GGG and poe.ninja ask every tool to "
            "identify itself with a contact in its User-Agent."
        )
    run_minute = int(general.get("run_minute", 10))
    if not 0 <= run_minute <= 59:
        raise ConfigError("[general] run_minute must be 0-59")

    cfg = Config(
        app_name=general.get("app_name", "poe2-strat-analyzer"),
        app_version=general.get("app_version", "0.1"),
        contact=contact,
        db_path=Path(general.get("db_path", "data/poe2sa.sqlite")),
        run_minute=run_minute,
        safety=_section(raw, "safety", SafetyConfig),
        cx=_section(raw, "cx", CxConfig),
        ninja=_section(raw, "ninja", NinjaConfig),
        publish=_section(raw, "publish", PublishConfig),
    )
    # Floors that keep us polite even if someone edits the config aggressively.
    cfg.cx.min_interval_seconds = max(cfg.cx.min_interval_seconds, 2.0)
    cfg.ninja.min_interval_seconds = max(cfg.ninja.min_interval_seconds, 2.0)
    return cfg
