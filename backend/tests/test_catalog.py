import pytest

from app.catalog import MemoryCatalog
from app.models import Category, InterfaceType, LogicLevel


def test_get_known_and_unknown(catalog: MemoryCatalog) -> None:
    part = catalog.get("adafruit-pca9685")
    assert part is not None
    assert part.category == Category.SERVO_DRIVER
    assert catalog.get("does-not-exist") is None


def test_search_by_category_sorted_cheapest_first(catalog: MemoryCatalog) -> None:
    servos = catalog.search(category=Category.SERVO)
    assert servos and all(p.category == Category.SERVO for p in servos)
    prices = [p.price_usd for p in servos]
    assert prices == sorted(prices)


def test_search_keyword_matches_all_words(catalog: MemoryCatalog) -> None:
    results = catalog.search(query="time of flight")
    assert {p.id for p in results} >= {"adafruit-vl53l0x", "pololu-vl53l1x"}
    assert all("ultrasonic" not in p.name.lower() for p in results)


def test_search_max_price(catalog: MemoryCatalog) -> None:
    assert all(p.price_usd <= 5 for p in catalog.search(max_price_usd=5))


def test_search_logic_level_includes_tolerant_parts(catalog: MemoryCatalog) -> None:
    results = catalog.search(category=Category.SENSOR, logic_level=LogicLevel.V3_3)
    ids = {p.id for p in results}
    assert "adafruit-vl53l0x" in ids  # 3.3V/5V tolerant
    assert "hc-sr04" not in ids  # 5V only


def test_search_by_provided_interface(catalog: MemoryCatalog) -> None:
    results = catalog.search(provides=InterfaceType.DC_MOTOR)
    assert results and all(p.category == Category.MOTOR_DRIVER for p in results)


def test_search_limit(catalog: MemoryCatalog) -> None:
    assert len(catalog.search(limit=3)) == 3


def test_duplicate_ids_rejected(catalog: MemoryCatalog) -> None:
    part = catalog.all()[0]
    with pytest.raises(ValueError, match="duplicate"):
        MemoryCatalog([part, part])
