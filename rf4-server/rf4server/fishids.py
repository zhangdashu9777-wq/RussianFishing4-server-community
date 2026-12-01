"""Translate stored species aliases to the client's localization/resource IDs.

Catch history groups dots and underscores together. The client does not: these
eight fish use dotted IDs in the captured 24/21 table and fish DTOs. Every other
underscore is significant (for example carp, common_carp and g_carp differ).
"""

WIRE_SPECIES = {sid.replace(".", "_"): sid for sid in (
    "a.sleeper", "c.carp", "c.roach", "s.orfe", "n.pike", "s.bream",
    "e.chub", "e.pikeperch",
)}


def wire_species_id(species: str) -> str:
    """Restore known client IDs without guessing punctuation for unknown fish."""
    return WIRE_SPECIES.get(species, species)
