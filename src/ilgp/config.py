"""TOML config. ILGP_DB overrides the database path. No secrets are read."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ilgp.errors import ConfigError

DEFAULT_CITIES = ("Tel Aviv", "תל אביב")
DEFAULT_CITY_IDS = ("5000",)
DEFAULT_HOME_STORE_ID = "1"
DEFAULT_HOME_LABEL = "My home branch"
CITY_NAMES = {"5000": "תל אביב"}


def norm_store_id(value: str) -> str:
    text = str(value).strip()
    if text.isdigit():
        return str(int(text))
    return text


def norm_city_id(value: str) -> str:
    text = str(value).strip()
    if text.isdigit():
        return str(int(text))
    return text


def display_city(city: str, city_id: str = "") -> str:
    """Show a Hebrew name when the file stored only a known city code."""
    raw = str(city or "").strip()
    cid = norm_city_id(city_id)
    if not cid and raw.isdigit():
        cid = norm_city_id(raw)
    if raw and not raw.isdigit():
        return raw
    return CITY_NAMES.get(cid, raw)


def norm_city_name(value: str) -> str:
    text = str(value).strip().casefold()
    for src, dst in (
        ("׳", "'"),
        ("`", "'"),
        ("’", "'"),
        ("־", " "),
        ("-", " "),
        ("–", " "),
        ("—", " "),
    ):
        text = text.replace(src, dst)
    text = text.replace("'", "")
    return "".join(text.split())


@dataclass
class AppConfig:
    db_path: Path
    cities: tuple[str, ...] = DEFAULT_CITIES
    city_ids: tuple[str, ...] = DEFAULT_CITY_IDS
    home_chain: str = "shufersal"
    home_store_id: str = DEFAULT_HOME_STORE_ID
    home_label: str = DEFAULT_HOME_LABEL
    timeout_seconds: float = 40.0
    retries: int = 3
    delay_seconds: float = 0.8
    priceil_enabled: bool = False
    priceil_base_url: str = "https://priceil.dev/api"
    keep_raw_days: int = 2
    disabled_chains: tuple[str, ...] = ()
    config_path: Path | None = None
    sekershook: bool = False
    _city_names: set[str] = field(default_factory=set, repr=False)
    _city_ids: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        self.home_store_id = norm_store_id(self.home_store_id)
        self._city_names = {norm_city_name(c) for c in self.cities if norm_city_name(c)}
        self._city_ids = {norm_city_id(c) for c in self.city_ids if str(c).strip()}

    def city_matches(self, city: str, city_id: str = "") -> bool:
        if city_id and norm_city_id(city_id) in self._city_ids:
            return True
        raw = str(city).strip()
        if raw.isdigit() and norm_city_id(raw) in self._city_ids:
            return True
        name = norm_city_name(raw)
        if not name:
            return False
        if name in self._city_names:
            return True
        return any(len(known) >= 4 and name.startswith(known) for known in self._city_names)

    def is_home(self, chain_key: str, store_id: str) -> bool:
        return chain_key == self.home_chain and norm_store_id(store_id) == self.home_store_id


def default_config() -> AppConfig:
    db = Path(os.environ["ILGP_DB"]) if os.environ.get("ILGP_DB") else Path("data/prices.db")
    return AppConfig(db_path=db)


def _as_tuple(value: object, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return fallback
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, list):
        return tuple(str(part).strip() for part in value if str(part).strip())
    raise ConfigError(f"expected a list of strings, got {type(value).__name__}")


def config_from_mapping(data: dict, path: Path | None = None) -> AppConfig:
    ingredients = data.get("ingredients", {})
    if not isinstance(ingredients, dict) or not isinstance(ingredients.get("sekershook", False), bool):
        raise ConfigError("[ingredients] sekershook must be a boolean")
    region = data.get("region") or {}
    home = data.get("home") or {}
    http = data.get("http") or {}
    priceil = data.get("priceil") or {}
    database = data.get("database") or {}
    if not isinstance(region, dict) or not isinstance(home, dict):
        raise ConfigError("region and home must be tables")
    if not isinstance(http, dict) or not isinstance(priceil, dict) or not isinstance(database, dict):
        raise ConfigError("http, priceil, and database must be tables")

    env_db = os.environ.get("ILGP_DB", "").strip()
    file_db = str(database.get("path") or "").strip()
    if env_db:
        db_path = Path(env_db)
    elif file_db:
        db_path = Path(file_db)
    else:
        db_path = Path("data/prices.db")

    try:
        timeout = float(http.get("timeout_seconds", 40))
        retries = int(http.get("retries", 3))
        delay = float(http.get("delay_seconds", 0.8))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid http settings: {exc}") from exc
    if timeout <= 0 or retries < 0 or delay < 0:
        raise ConfigError("http timeout must be positive and retries/delay cannot be negative")

    raw_days = data.get("keep_raw_days", database.get("keep_raw_days", 2))
    try:
        keep_raw_days = int(raw_days)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"keep_raw_days must be an integer: {exc}") from exc
    if keep_raw_days < 0:
        raise ConfigError("keep_raw_days cannot be negative")

    disabled = _as_tuple(data.get("disabled_chains"), ())
    return AppConfig(
        db_path=db_path,
        cities=_as_tuple(region.get("cities"), DEFAULT_CITIES),
        city_ids=_as_tuple(region.get("city_ids"), DEFAULT_CITY_IDS),
        home_chain=str(home.get("chain") or "shufersal").strip(),
        home_store_id=str(home.get("store_id") or DEFAULT_HOME_STORE_ID).strip(),
        home_label=str(home.get("label") or DEFAULT_HOME_LABEL).strip(),
        timeout_seconds=timeout,
        retries=retries,
        delay_seconds=delay,
        priceil_enabled=bool(priceil.get("enabled", False)),
        priceil_base_url=str(priceil.get("base_url") or "https://priceil.dev/api").rstrip("/"),
        keep_raw_days=keep_raw_days,
        disabled_chains=disabled,
        config_path=path,
        sekershook=ingredients.get("sekershook", False),
    )


def discover_config_path(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    env = os.environ.get("ILGP_CONFIG", "").strip()
    if env:
        return Path(env)
    for candidate in (Path("ilgp.toml"), Path("config.toml")):
        if candidate.is_file():
            return candidate
    return None


def load_config(explicit: Path | None = None) -> AppConfig:
    path = discover_config_path(explicit)
    if path is None:
        return default_config()
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"invalid TOML in {path}")
    return config_from_mapping(data, path)
