"""Observation-only Flex checks. Importing verify loads only the local card catalogue."""

from copy import deepcopy
import json
from math import isfinite
from pathlib import Path

MODES = ("sim", "replay", "live")
VERDICTS = ("PASS", "FAIL", "UNKNOWN")
# Realigning in place does not clear the original slot and is outside these six cards.
SKILL_CARDS = {
    "pick_tip": ("pick_tip",),
    "aspirate_vessel": ("aspirate",),
    "dispense_and_drop": ("dispense", "drop_tip"),
    "gripper_transfer_labware": ("move_plate",),
    "thermocycler_lid": ("open_close_lid",),
}

_CATALOGUE = json.loads(Path(__file__).with_name("criteria_cards.json").read_text(encoding="utf-8"))
_CARDS = {card["id"]: card for card in _CATALOGUE}
if len(_CARDS) != len(_CATALOGUE):
    raise ValueError("duplicate card id")


def list_cards():
    return deepcopy(_CATALOGUE)


def get_card(card_id):
    return deepcopy(_CARDS[card_id])


def finite(value):
    """Finite JSON number. bool is deliberately not a number here."""
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def bounds(pair):
    return (isinstance(pair, (list, tuple)) and len(pair) == 2
            and all(map(finite, pair)) and pair[0] <= pair[1])
