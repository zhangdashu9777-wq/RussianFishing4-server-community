"""Grade-based chance for a profile card of the fish that was actually caught."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import random

from rf4server import market
from rf4state import carddrops as state

RULES_PATH = Path(__file__).resolve().parent.parent / "data" / "card_drop_rules.json"
TIERS = ("ordinary", "trophy", "super")
_RANDOM = random.SystemRandom()


def _number(value, label: str, *, positive=False) -> Decimal:
    try:
        if isinstance(value, bool):
            raise ValueError(label)
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(label + " must be numeric") from None
    if not result.is_finite() or result < 0 or (positive and result == 0):
        raise ValueError(label + " must be finite and nonnegative")
    return result


def validate_rules(rules: dict) -> dict:
    if not isinstance(rules, dict) or rules.get("schema_version") != 2:
        raise ValueError("card drop rules require schema_version 2")
    if type(rules.get("enabled")) is not bool:
        raise ValueError("card drops enabled must be boolean")
    probabilities = rules.get("probabilities")
    if not isinstance(probabilities, dict) or set(probabilities) != set(TIERS):
        raise ValueError("card drops require ordinary, trophy and super probabilities")
    for tier, chance in probabilities.items():
        if _number(chance, tier + " probability") > 1:
            raise ValueError("card drop probabilities must be between 0 and 1")
    if rules.get("mapping") != "caught_species" or "cards" in rules:
        raise ValueError("card rewards must use the caught species, not a card pool")
    return rules


def load_rules(path: str | Path | None = None) -> dict:
    with open(path or RULES_PATH, encoding="utf-8") as stream:
        return validate_rules(json.load(stream))


def _unit_random(rng) -> Decimal:
    value = _number(rng.random(), "random value")
    if value >= 1:
        raise ValueError("random value must be below 1")
    return value


def draw_card(grade: int | None, rules: dict, *, species: str, rng=None) -> dict:
    """Roll once for this species' native card; never draw another fish's card."""
    rng = _RANDOM if rng is None else rng
    tier = "super" if grade == market.GRADE_SUPER else "trophy" if grade == market.GRADE_TROPHY else "ordinary"
    probability = _number(rules["probabilities"][tier], "probability") if rules["enabled"] else Decimal(0)
    roll = _unit_random(rng)
    item_id = state.card_for_species(species) if roll < probability else None
    return {"grade": int(grade or 0), "tier": tier,
            "probability": float(probability), "roll": float(roll), "item_id": item_id,
            "species": species}


def award_catch(userid: int, fish_guid: bytes, species: str, weight_g: int, *,
                place: str | None, connection, rules: dict | None = None,
                rng=None, now: int | None = None, length_m: float | None = None,
                rarity: int | None = None, bait: str | None = None,
                caught_at: float | None = None) -> dict:
    """Call within progression.award_catch's on_award(connection) callback.

    A duplicate catch does not reroll or create another card. Grade comes from
    the actual landed fish and market thresholds, never species rarity flags.
    New cards await the player's choice in personal-profile card storage.
    """
    rules = load_rules() if rules is None else validate_rules(rules)
    return state.roll_once(
        userid, fish_guid,
        lambda: {**draw_card(market.grade_code(place, species, weight_g), rules,
                            species=species, rng=rng),
                 "weight_g": weight_g, "length_m": length_m, "rarity": rarity,
                 "bait": bait, "place": place, "caught_at": caught_at},
        connection=connection, now=now)
