"""Hand-built designs for verifier tests, written as the agent would submit them."""

from typing import Any

from app.catalog import Catalog
from app.models import Design


def line(part_id: str, quantity: int = 1, subsystem: str = "main") -> dict[str, Any]:
    return {"part_id": part_id, "quantity": quantity, "subsystem": subsystem, "reason": "test"}


def power(
    source: str,
    output: str,
    load: str,
    inp: str,
    quantity: int | None = None,
    unit: int | None = None,
) -> dict[str, Any]:
    conn: dict[str, Any] = {
        "source": source,
        "source_output": output,
        "load": load,
        "load_input": inp,
    }
    if quantity is not None:
        conn["quantity"] = quantity
    if unit is not None:
        conn["source_unit"] = unit
    return conn


def signal(
    provider: str, consumer: str, interface: str, quantity: int | None = None
) -> dict[str, Any]:
    conn: dict[str, Any] = {"provider": provider, "consumer": consumer, "interface": interface}
    if quantity is not None:
        conn["quantity"] = quantity
    return conn


def submission(
    bom: list[dict[str, Any]],
    power_connections: list[dict[str, Any]],
    signal_connections: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "subsystems": [{"name": "main", "purpose": "everything"}],
        "bom_lines": bom,
        "power_connections": power_connections,
        "signal_connections": signal_connections,
        "notes": [],
    }


def robot_car() -> dict[str, Any]:
    """Pico + DRV8833 + two TT motors on one 18650 cell. Passes, with two warnings about
    the cell sagging near empty: the DRV8833 may cut out and the motors may stall."""
    return submission(
        [
            line("raspberry-pi-pico"),
            line("adafruit-drv8833"),
            line("adafruit-tt-motor-200rpm", 2),
            line("samsung-18650-25r"),
        ],
        [
            power("samsung-18650-25r", "Cell", "raspberry-pi-pico", "VSYS pin"),
            power("samsung-18650-25r", "Cell", "adafruit-drv8833", "VM (motor supply)"),
        ],
        [
            signal("raspberry-pi-pico", "adafruit-drv8833", "pwm"),
            signal("adafruit-drv8833", "adafruit-tt-motor-200rpm", "dc_motor"),
        ],
    )


def quadruped(regulators: int = 1, assign_units: bool = True) -> dict[str, Any]:
    """The design from the first live run. With one 5.5A regulator, 12 stalled servos
    (8.4A) overload it. With two, each regulator takes 6 servos (4.2A) and passes, as
    long as the connections say which regulator unit feeds what."""
    if regulators == 1:
        rails = [
            power("pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+"),
            power("pololu-d36v50f5", "VOUT", "raspberry-pi-pico", "VSYS pin"),
        ]
    else:
        u1, u2 = (1, 2) if assign_units else (None, None)
        rails = [
            power("pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+", 6, unit=u1),
            power("pololu-d36v50f5", "VOUT", "towerpro-mg90s", "V+", 6, unit=u2),
            power("pololu-d36v50f5", "VOUT", "raspberry-pi-pico", "VSYS pin", unit=u2),
        ]
    return submission(
        [
            line("raspberry-pi-pico"),
            line("adafruit-pca9685"),
            line("towerpro-mg90s", 12),
            line("lipo-2s-2200-25c"),
            line("pololu-d36v50f5", regulators),
            line("adafruit-vl53l0x"),
        ],
        [
            power("lipo-2s-2200-25c", "Pack", "pololu-d36v50f5", "VIN"),
            *rails,
            power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-pca9685", "VCC (logic)"),
            power("raspberry-pi-pico", "3V3(OUT) pin", "adafruit-vl53l0x", "VIN"),
        ],
        [
            signal("raspberry-pi-pico", "adafruit-pca9685", "i2c"),
            signal("adafruit-pca9685", "towerpro-mg90s", "pwm"),
            signal("raspberry-pi-pico", "adafruit-vl53l0x", "i2c"),
        ],
    )


def draft(submission: dict[str, Any]) -> dict[str, Any]:
    """The check_power input for a submission: parts, power wiring, and settings."""
    return {
        "bom_lines": [
            {"part_id": ln["part_id"], "quantity": ln["quantity"]} for ln in submission["bom_lines"]
        ],
        "power_connections": submission["power_connections"],
        "output_settings": submission.get("output_settings", []),
        "signal_connections": submission.get("signal_connections", []),
    }


def priced(sub: dict[str, Any], catalog: Catalog, project: str = "test") -> Design:
    """A submission as the Design submit_design would accept, with its catalog total."""
    total = 0.0
    for b in sub["bom_lines"]:
        part = catalog.get(b["part_id"])
        assert part is not None, b["part_id"]
        total += part.price_usd * b["quantity"]
    return Design.model_validate({**sub, "project": project, "total_cost_usd": round(total, 2)})
