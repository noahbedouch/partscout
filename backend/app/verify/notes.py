"""Checks on the design's free-text notes.

Notes come from the model and the verifier can't follow them, so the ones that would
override checked wiring are rejected: joining supply outputs, and voltages to dial in.
These are text heuristics; the dependable wiring is the generated power_steps.
"""

import re

from app.verify.context import Context

# Notes that tell the builder to join supply outputs: "wire both regulators in
# parallel", "tie the 5V outputs together", "join both regulator outputs". Checked
# per clause.
CLAUSE_BREAK = re.compile(r"(?<!\d)\.|\.(?!\d)|[;()\n]")  # keeps "3.3V" whole
PARALLEL = re.compile(r"\bparallel\b", re.IGNORECASE)
# "in parallel" joins supplies only when the clause names more than one: plural supplies
# or outputs ("both regulators in parallel"), or one supply paralleled with another ("the
# buck in parallel with the UBEC"). "Powered from the 5V output in parallel with the Uno"
# is loads sharing one supply, which the connections already check.
SEVERAL_SUPPLIES = re.compile(
    r"\b(?:regulators|bucks|supplies|ubecs|packs|batteries|outputs|rails)\b"
    r"|\bparallel\s+with\b[^,;]*?\b(?:regulator|buck|supply|ubec|pack|battery|output|rail)s?\b",
    re.IGNORECASE,
)
TOGETHER = re.compile(
    r"\b(?:tie|tied|ties|tying|connect\w*|wire[ds]?|join\w*|combin\w*|bridg\w*|merg\w*|"
    r"short\w*)\b.*\b(?:together\b|same\s+(?:rail|terminal|header|bus|node|v\+))",
    re.IGNORECASE,
)
JOIN_OUTPUTS = re.compile(
    r"\b(?:join\w*|combin\w*|bridg\w*|merg\w*|short\w*)\b.*\boutputs\b", re.IGNORECASE
)
SUPPLY_WORDS = re.compile(
    r"\b(?:regulators?|supply|supplies|outputs?|rails?|vout|batter(?:y|ies)|packs?|ubecs?|bucks?)\b",
    re.IGNORECASE,
)
# What makes a tie about power rather than ground: it names outputs or a rail.
OUTPUT_WORDS = re.compile(r"\b(?:outputs?|rails?|vout)\b|\bv\+", re.IGNORECASE)
GROUND_WORDS = re.compile(r"\b(?:grounds?|gnd)\b", re.IGNORECASE)
# A prohibition right before the joining verb ("do not wire them in parallel"), not a
# reason elsewhere in the sentence ("to avoid brownouts, wire them in parallel").
NEGATION = re.compile(
    r"\b(?:do not|don't|never|avoid|must not|should not|shouldn't|no need to)\s+"
    r"(?:\w+\s+){0,2}?(?:wir|ti|ty|connect|join|combin|bridg|merg|short|parallel|put|run)\w*",
    re.IGNORECASE,
)
# "set the LM2596 to 5.5V", "adjust it to 12 V": a voltage someone is told to dial in.
SET_TO_VOLTS = re.compile(
    r"\b(?:set|adjust|trim|dial|tune)\w*\b[^.;]*?\bto\s+\d+(?:\.\d+)?\s*v\b", re.IGNORECASE
)


def joins_supplies(clause: str) -> bool:
    """Does this clause tell the builder to join power outputs together?"""
    if not SUPPLY_WORDS.search(clause) or NEGATION.search(clause):
        return False
    if PARALLEL.search(clause) and SEVERAL_SUPPLIES.search(clause):
        return True
    if JOIN_OUTPUTS.search(clause):
        return True
    if TOGETHER.search(clause):
        # "Tie all the grounds together" is good practice; it's only pooling when the
        # clause is about outputs, rails, or voltages too.
        return not GROUND_WORDS.search(clause) or bool(OUTPUT_WORDS.search(clause))
    return False


def check_note_pooling(ctx: Context) -> None:
    """The verifier checks every supply unit on its own, with the loads its
    connections give it. A note telling the builder to join supply outputs would
    wire something nobody checked (two regulators fighting, a load drawing from
    both), so it's rejected."""
    for note in ctx.design.notes:
        for clause in CLAUSE_BREAK.split(note):
            if joins_supplies(clause):
                ctx.error(
                    "power_wiring",
                    f"a note tells the builder to join power outputs ({clause.strip()!r}); "
                    "each supply only feeds what its power_connections say, so drop "
                    "power routing from the notes",
                )
                break


def check_note_settings(ctx: Context) -> None:
    """For a design with output settings: those are the only place a voltage to dial
    in may appear (the UI shows them), so a note telling the builder to set something
    to a voltage is rejected outright, whatever part or value it names, rather than
    trusting a match against the settings."""
    for note in ctx.design.notes:
        m = SET_TO_VOLTS.search(note)
        if m:
            ctx.error(
                "output_setting",
                f"a note gives a voltage to set ({m.group(0).strip()!r}); voltages to dial "
                "in belong only in output_settings, so drop it from the notes",
            )
