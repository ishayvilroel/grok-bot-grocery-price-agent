from datetime import datetime

from ilgp.chains import registry_by_key
from ilgp.config import AppConfig
from ilgp.db import connect
from ilgp.errors import MissingFile
from ilgp.models import FetchedFile
from ilgp.timeutil import TZ
from ilgp.update import update_prices, update_stores
from tests.conftest import FIXTURES

NOW = datetime(2026, 11, 5, 9, 0, tzinfo=TZ)


class FakeChain:
    def __init__(self) -> None:
        self.spec = registry_by_key()["shufersal"]
        self.store_calls = 0
        self.price_calls = 0
        self.promo_calls = 0
        self.stores = (FIXTURES / "stores_basket.xml").read_bytes()
        self.prices = {
            "1": (FIXTURES / "price_1.xml").read_bytes(),
            "2": (FIXTURES / "price_2.xml").read_bytes(),
        }
        self.promos = {
            "1": (FIXTURES / "promo_1.xml").read_bytes(),
            "2": (FIXTURES / "promo_empty.xml").read_bytes(),
        }

    def fetch_stores(self) -> FetchedFile:
        self.store_calls += 1
        return FetchedFile("Stores.xml", self.stores)

    def fetch_price(self, store) -> FetchedFile:
        self.price_calls += 1
        payload = self.prices.get(store.store_id)
        if payload is None:
            raise MissingFile(store.store_id)
        return FetchedFile(f"Price-{store.store_id}.xml", payload)

    def fetch_promo(self, store) -> FetchedFile:
        self.promo_calls += 1
        payload = self.promos.get(store.store_id)
        if payload is None:
            raise MissingFile(store.store_id)
        return FetchedFile(f"Promo-{store.store_id}.xml", payload)


def test_second_run_same_day_uses_cache(tmp_path) -> None:
    cfg = AppConfig(db_path=tmp_path / "prices.db")
    conn = connect(cfg)
    client = FakeChain()
    summary = update_stores(cfg, conn, [client], [], now=NOW)
    assert summary.exit_code == 0
    assert client.store_calls == 1
    kept = conn.execute("SELECT store_id FROM stores ORDER BY store_id").fetchall()
    assert [row["store_id"] for row in kept] == ["1", "2"]

    first = update_prices(cfg, conn, [client], today=NOW.date(), now=NOW)
    assert first.exit_code == 0
    assert client.price_calls == 2
    assert client.promo_calls == 2

    second = update_prices(cfg, conn, [client], today=NOW.date(), now=NOW)
    assert second.exit_code == 0
    assert client.price_calls == 2
    assert client.promo_calls == 2
    assert any("cache" in line for line in second.lines)

    forced = update_prices(cfg, conn, [client], force=True, today=NOW.date(), now=NOW)
    assert forced.exit_code == 0
    assert client.price_calls == 4
    assert client.promo_calls == 4
