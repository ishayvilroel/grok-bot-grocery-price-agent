"""Keep a few days of downloaded price files next to the database."""

from __future__ import annotations

import logging
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

from ilgp.config import AppConfig
from ilgp.timeutil import as_local

logger = logging.getLogger("ilgp")


def raw_root(cfg: AppConfig) -> Path:
    return cfg.db_path.parent / "raw"


def _local_day(when: datetime | date) -> date:
    if isinstance(when, datetime):
        return as_local(when).date()
    return when


def prune_raw(cfg: AppConfig, *, today: date) -> None:
    """Delete date folders older than the retention window. Zero days keeps nothing new."""
    if cfg.keep_raw_days <= 0:
        return
    root = raw_root(cfg)
    if not root.is_dir():
        return
    earliest = today - timedelta(days=cfg.keep_raw_days - 1)
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            folder_day = date.fromisoformat(child.name)
        except ValueError:
            continue
        if folder_day < earliest:
            shutil.rmtree(child)
            logger.info("pruned raw %s", child)


def store_raw(
    cfg: AppConfig,
    *,
    when: datetime,
    chain: str,
    kind: str,
    filename: str,
    content: bytes,
) -> Path | None:
    """Write one download under raw/<YYYY-MM-DD>/. Disabled when keep_raw_days is 0."""
    if cfg.keep_raw_days <= 0 or not content:
        return None
    day = _local_day(when).isoformat()
    safe_name = filename.replace("\\", "/").split("/")[-1].replace("..", ".")
    if not safe_name:
        safe_name = "download.bin"
    dest_dir = raw_root(cfg) / day
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{chain}-{kind}-{safe_name}"
        path.write_bytes(content)
    except OSError as exc:
        logger.warning("could not keep raw file %s: %s", filename, exc)
        return None
    return path
