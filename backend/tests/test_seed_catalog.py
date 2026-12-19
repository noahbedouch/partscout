"""Sanity checks on the hand-entered catalog. The verifier trusts this data, so guard it."""

from app.catalog import MemoryCatalog
from app.models import Category, InterfaceType


def test_catalog_loads_and_is_reasonably_sized(catalog: MemoryCatalog) -> None:
    assert len(catalog) >= 40


def test_core_categories_are_covered(catalog: MemoryCatalog) -> None:
    present = {p.category for p in catalog.all()}
    for needed in [
        Category.MICROCONTROLLER,
        Category.SBC,
        Category.SERVO,
        Category.SERVO_DRIVER,
        Category.REGULATOR,
        Category.BATTERY,
        Category.SENSOR,
        Category.MOTOR,
        Category.MOTOR_DRIVER,
    ]:
        assert needed in present, f"no {needed} parts in catalog"


def test_electrical_parts_have_power_data(catalog: MemoryCatalog) -> None:
    passive = {Category.CONNECTOR, Category.STRUCTURAL, Category.BATTERY, Category.POWER_SUPPLY}
    for part in catalog.all():
        if part.category in passive:
            continue
        assert part.specs.power_inputs, f"{part.id} has no power_inputs"
        assert part.specs.current_typical_ma is not None, f"{part.id} has no typical current"


def test_peak_current_is_at_least_typical(catalog: MemoryCatalog) -> None:
    for part in catalog.all():
        typ, peak = part.specs.current_typical_ma, part.specs.current_peak_ma
        if typ is not None and peak is not None:
            assert peak >= typ, f"{part.id}: peak {peak} < typical {typ}"


def test_power_parts_have_outputs(catalog: MemoryCatalog) -> None:
    for part in catalog.all():
        if part.category in (Category.REGULATOR, Category.BATTERY, Category.POWER_SUPPLY):
            assert part.specs.power_outputs, f"{part.id} has no power_outputs"
        if part.category == Category.BATTERY:
            assert part.specs.power_outputs[0].capacity_mah, f"{part.id} has no capacity"


def test_drivers_provide_what_their_loads_require(catalog: MemoryCatalog) -> None:
    """Every load (servo, motor, ...) needs a channel type that some catalog part provides."""
    provided = {i.type for p in catalog.all() for i in p.specs.interfaces_provided}
    for part in catalog.all():
        for req in part.specs.interfaces_required:
            assert req.type in provided, f"{part.id} requires {req.type}, nothing provides it"
    assert InterfaceType.DC_MOTOR in provided
    assert InterfaceType.STEPPER in provided
