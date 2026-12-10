from datetime import date, datetime

from ilgp.config import AppConfig, load_config
from ilgp.db import connect, replace_stores
from ilgp.models import Store
from ilgp.rawstore import prune_raw, store_raw
from ilgp.status_view import format_status, status_payload
from ilgp.timeutil import TZ
from ilgp.update import update_prices, update_stores
from tests.test_cache import NOW, FakeChain


def test_keep_raw_days_writes_and_prunes(tmp_path) -> None:
    db = tmp_path / "prices.db"
    cfg = AppConfig(db_path=db, keep_raw_days=2)
    old = tmp_path / "raw" / "2026-11-01"
    old.mkdir(parents=True)
    (old / "stale.xml").write_text("<Root/>", encoding="utf-8")
    recent = tmp_path / "raw" / "2026-11-04"
    recent.mkdir()
    (recent / "keep.xml").write_text("<Root/>", encoding="utf-8")

    conn = connect(cfg)
    client = FakeChain()
    assert update_stores(cfg, conn, [client], [], now=NOW).exit_code == 0
    assert update_prices(cfg, conn, [client], today=NOW.date(), now=NOW).exit_code == 0
    assert not old.exists()
    assert recent.is_dir()
    kept = list((tmp_path / "raw" / "2026-11-05").iterdir())
    names = {path.name for path in kept}
    assert any(name.startswith("shufersal-stores-") for name in names)
    assert any(name.startswith("shufersal-pricefull-") for name in names)
    assert any("Price-1.xml" in name for name in names)

    disabled = AppConfig(db_path=db, keep_raw_days=0)
    assert (
        store_raw(
            disabled,
            when=NOW,
            chain="shufersal",
            kind="pricefull",
            filename="skip.xml",
            content=b"<Root/>",
        )
        is None
    )
    prune_raw(disabled, today=date(2026, 11, 5))
    assert recent.is_dir()


def test_status_lists_branches_with_no_price_file(tmp_path) -> None:
    cfg = AppConfig(db_path=tmp_path / "prices.db")
    conn = connect(cfg)
    moment = datetime(2026, 11, 5, 8, 0, tzinfo=TZ)
    replace_stores(
        conn,
        cfg,
        "cofix",
        [
            Store(
                store_id="12",
                store_id_raw="012",
                subchain_id="1",
                name="סניף דוגמה",
                address="",
                city="5000",
                city_id="5000",
                zipcode="",
            )
        ],
        moment,
    )
    payload = status_payload(conn, cfg)
    assert payload["no_price_data"][0]["chain"] == "cofix"
    assert payload["no_price_data"][0]["store_id"] == "12"
    assert payload["no_price_data"][0]["city"] == "תל אביב"
    assert payload["no_price_data"][0]["status"] == "no price data"
    text = format_status(payload)
    assert "no price data: cofix 12 (תל אביב)" in text


def test_config_keep_raw_days(tmp_path) -> None:
    path = tmp_path / "ilgp.toml"
    path.write_text("keep_raw_days = 0\n[home]\nchain = 'shufersal'\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.keep_raw_days == 0
