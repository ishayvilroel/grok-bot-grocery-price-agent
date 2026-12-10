from datetime import datetime
from decimal import Decimal

from ilgp.config import AppConfig
from ilgp.db import connect, replace_promos
from ilgp.models import BranchState, ItemPrice, Promo, Store
from ilgp.money import shekel_text
from ilgp.parse import parse_promos
from ilgp.promo import classify, price_line, promo_line_total
from ilgp.timeutil import TZ
from tests.conftest import FIXTURES

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)
MILK = "7290000000001"
BREAD = "7290000000002"


def _promo(**kwargs) -> Promo:
    base = dict(
        promo_id="p",
        description="",
        start=None,
        end=None,
        reward_type=None,
        discount_type="",
        discount_rate=None,
        discounted_price=None,
        price_per_mida=None,
        min_qty=Decimal(1),
        max_qty=None,
        min_purchase=Decimal(0),
        club_ids=(),
        is_coupon=False,
        is_total=False,
        is_active=True,
        allow_multiple=True,
        barcodes=(MILK,),
        gift_barcodes=(),
    )
    base.update(kwargs)
    return Promo(**base)


def test_quantity_bundle_fixed_percent_and_amount() -> None:
    unit = 600  # 6.00
    bundle = _promo(description="2 ב-10", min_qty=Decimal(2), discounted_price=Decimal(10), reward_type=10)
    assert promo_line_total(unit, Decimal(1), bundle, NOW) is None
    assert promo_line_total(unit, Decimal(3), bundle, NOW) == 1600  # 10 + 6
    assert promo_line_total(unit, Decimal(4), bundle, NOW) == 2000

    once = _promo(
        description="2 ב-10",
        min_qty=Decimal(2),
        discounted_price=Decimal(10),
        allow_multiple=False,
    )
    assert promo_line_total(unit, Decimal(4), once, NOW) == 2200  # one bundle + two shelf

    unit_deal = _promo(
        min_qty=Decimal(2),
        discounted_price=Decimal(4),
        price_per_mida=Decimal(4),
        reward_type=3,
    )
    assert promo_line_total(unit, Decimal(2), unit_deal, NOW) == 800

    fixed = _promo(discounted_price=Decimal("5.90"), reward_type=3)
    assert promo_line_total(1000, Decimal(2), fixed, NOW) == 1180

    percent = _promo(reward_type=2, discount_rate=Decimal(10))
    assert promo_line_total(735, Decimal(1), percent, NOW) == 662

    amount = _promo(reward_type=1, discount_rate=Decimal("1.50"))
    assert promo_line_total(1000, Decimal(2), amount, NOW) == 1700


def test_club_versus_public_and_complex_flags() -> None:
    public = _promo(promo_id="pub", reward_type=2, discount_rate=Decimal(10), description="10%")
    club = _promo(
        promo_id="club",
        discounted_price=Decimal(7),
        club_ids=("1",),
        description="מועדון",
        reward_type=3,
    )
    credit = _promo(
        promo_id="card",
        discounted_price=Decimal(1),
        club_ids=("2",),
        description="אשראי",
        reward_type=3,
    )
    coupon = _promo(
        promo_id="c", is_coupon=True, reward_type=2, discount_rate=Decimal(50), description="קופון"
    )
    threshold = _promo(
        promo_id="t",
        min_purchase=Decimal(100),
        reward_type=1,
        discount_rate=Decimal(3),
        description="מעל 100",
    )
    expired = _promo(
        promo_id="old",
        reward_type=2,
        discount_rate=Decimal(90),
        end=datetime(2020, 1, 1, 23, 59, 59, tzinfo=TZ),
        description="ישן",
    )
    gift = _promo(promo_id="g", gift_barcodes=("9",), description="מתנה", discounted_price=Decimal(1))
    priced = price_line(
        1000,
        Decimal(2),
        [public, club, credit, coupon, threshold, expired, gift],
        NOW,
    )
    assert priced.regular == 2000
    assert priced.promo == 1800  # 10% and not the club price
    assert priced.club == 1400  # 7 each
    assert priced.promo_applied == "10%"
    assert priced.club_applied == "מועדון"
    reasons = {reason for _desc, reason in priced.complex}
    assert reasons == {"credit-card", "coupon", "basket-threshold", "gift-item"}
    assert classify(expired, NOW)[0] == "expired"


def test_fixture_promos_round_trip_through_sqlite(tmp_path) -> None:
    cfg = AppConfig(db_path=tmp_path / "prices.db")
    conn = connect(cfg)
    promos = parse_promos((FIXTURES / "promo_1.xml").read_bytes())
    replace_promos(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        promos=promos,
        now=NOW,
    )
    from ilgp.db import load_branches

    replace_from = Store("1", "1", "1", "שלי", "רחוב לדוגמה", "תל אביב", "5000", "")
    from ilgp.db import replace_stores

    replace_stores(conn, cfg, "shufersal", [replace_from], NOW)
    from ilgp.db import apply_price_snapshot

    apply_price_snapshot(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        items=[
            ItemPrice(MILK, 1000, "חלב תנובה 3%"),
            ItemPrice(BREAD, 800, "לחם אחיד פרוס"),
        ],
        now=NOW,
    )
    branch = load_branches(conn)[0]
    assert isinstance(branch, BranchState)
    milk = price_line(1000, Decimal(2), branch.promos_by_barcode[MILK], NOW)
    bread = price_line(800, Decimal(1), branch.promos_by_barcode[BREAD], NOW)
    assert shekel_text(milk.promo) == "15.00"
    assert shekel_text(milk.club) == "12.00"
    assert shekel_text(bread.promo) == "8.00"
    assert {reason for _d, reason in bread.complex} >= {"coupon", "credit-card", "basket-threshold"}
