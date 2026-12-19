"""Shared state for one verification run."""

from dataclasses import dataclass, field

from app.catalog import Catalog
from app.models import Design, InterfaceType, Issue, Part, PowerInput, PowerOutput

# Motors that need a driver channel get their power through that driver.
DRIVEN_INTERFACES = {InterfaceType.DC_MOTOR, InterfaceType.STEPPER}


@dataclass
class Context:
    design: Design
    parts: dict[str, Part] = field(default_factory=dict)  # BOM parts found in the catalog
    qty: dict[str, int] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    # (part id, input name) -> highest volts any connection feeds that input; filled
    # by the power checks, read by the logic-level check.
    input_max_v: dict[tuple[str, str], float] = field(default_factory=dict)

    @classmethod
    def build(cls, design: Design, catalog: Catalog) -> "Context":
        ctx = cls(design=design)
        for line in design.bom_lines:
            part = catalog.get(line.part_id)
            if part is not None:
                ctx.parts[part.id] = part
                ctx.qty[part.id] = ctx.qty.get(part.id, 0) + line.quantity
        return ctx

    def units(self, part_id: str, quantity: int | None) -> int:
        """Units of a part a connection covers: its quantity, or every unit on the BOM."""
        return quantity or self.qty[part_id]

    def error(self, check: str, message: str) -> None:
        self.issues.append(Issue(check=check, severity="error", message=message))

    def warn(self, check: str, message: str) -> None:
        self.issues.append(Issue(check=check, severity="warning", message=message))


def is_driven(part: Part) -> bool:
    return any(i.type in DRIVEN_INTERFACES for i in part.specs.interfaces_required)


def _norm(name: str) -> str:
    return name.strip().lower()


def find_output(part: Part, name: str) -> PowerOutput | None:
    return next((o for o in part.specs.power_outputs if _norm(o.name) == _norm(name)), None)


def find_input(part: Part, name: str) -> PowerInput | None:
    return next((i for i in part.specs.power_inputs if _norm(i.name) == _norm(name)), None)


def provided(part: Part, kind: InterfaceType) -> int:
    return sum(i.count for i in part.specs.interfaces_provided if i.type == kind)


def required(part: Part, kind: InterfaceType) -> int:
    return sum(i.count for i in part.specs.interfaces_required if i.type == kind)


def fmt_v(lo: float, hi: float) -> str:
    return f"{lo:g}V" if lo == hi else f"{lo:g}-{hi:g}V"


def fmt_ma(ma: float) -> str:
    return f"{ma / 1000:.2f}A" if ma >= 1000 else f"{ma:.0f}mA"


def unique(issues: list[Issue]) -> list[Issue]:
    """One finding per distinct message, in first-seen order: some checks run per
    connection and can repeat."""
    first: dict[tuple[str, str, str], Issue] = {}
    for issue in issues:
        first.setdefault((issue.check, issue.severity, issue.message), issue)
    return list(first.values())


def split_issues(issues: list[Issue]) -> tuple[list[Issue], list[Issue]]:
    """(errors, warnings), each in the order found."""
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    return errors, warnings
