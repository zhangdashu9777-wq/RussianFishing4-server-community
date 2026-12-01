"""Verify the actual bite/result bytes before using their fish identity."""
from __future__ import annotations

import math

from rf4proto import phoenix as px
from rf4server import catchprogress, dtomodel, items


def checked_bite(payload: bytes, cfg: dict, rod: bytes, fish: bytes,
                 hook: bytes | None) -> dict:
    """Return complete metadata only if the outgoing DTO names this fish/rig.

    rewrite_bite historically returned its input on failure. Checking its
    output prevents that captured fish from being paired with a new config.
    A deliberately raw sample gets its identity from the bytes, never from
    the unrelated captured 14/4 fish.
    """
    if (not isinstance(payload, bytes) or payload[:8] != px.REQUEST_PREFIX + b"\x02\x00\x0c"
            or payload[8:24] != rod or payload[24:29] != px.enc_object(27, b"")):
        raise ValueError("bite has an invalid rod or DTO header")
    fields, end = dtomodel.decode_body(items.layouts(), 27, payload, 29)
    # The final byte belongs to CALL_REQUEST.emnmnimdnhc (a Boolean),
    # outside its typed argument array; it is not trailing DTO garbage.
    if payload[end:] not in (b"\x00", b"\x01"):
        raise ValueError("bite has trailing or missing protocol data")
    if fields.get("cahhdnicmbn") != fish or (hook is not None and fields.get("cakmkehfkfk") != hook):
        raise ValueError("bite fish/hook GUID does not match this cast")
    species = fields.get("nhjofmmmngl")
    grams = fields.get("daknlhmlpbj")
    length = fields.get("hkgndoipdlc")
    if (not isinstance(species, str) or not species or type(grams) is not int
            or grams <= 0 or not isinstance(length, (int, float))
            or not math.isfinite(length) or length <= 0):
        raise ValueError("bite fish has invalid species, weight or length")
    if cfg.get("raw_sample"):
        result = dict(cfg)
        result.update(species=species, weight_g=grams, physical_weight_g=grams,
                      length_m=length, fish_size=int(fields["hpjeeckiokf"]),
                      catch_fish_size=int(fields["hpjeeckiokf"]), sync_progress=False)
        return result
    elif (species != cfg.get("species") or grams != cfg.get("physical_weight_g", cfg.get("weight_g"))
          or fields.get("hpjeeckiokf") != cfg.get("fish_size")
          or not math.isclose(length, float(cfg.get("length_m", 0)), rel_tol=1e-6, abs_tol=1e-6)):
        raise ValueError("encoded bite differs from the selected fish")
    return cfg


def verify_catch(payload: bytes, cfg: dict, fish: bytes) -> None:
    """Reject a well-formed captured result containing somebody else's fish."""
    catchprogress.validate(payload)
    spans = catchprogress._fields(payload, 813, 17)
    start, end = spans["dgnoilmagpc"]
    kind, value, stop = dtomodel.decode_value(catchprogress._layouts(), payload, start)
    if stop != end or not isinstance(value, dict) or value.get("type") != 25:
        raise ValueError("result has no complete fish DTO")
    fields = value["fields"]
    if (fields.get("cahhdnicmbn") != fish or fields.get("gmafbfjkjpb") != cfg.get("species")
            or fields.get("daknlhmlpbj") != cfg.get("weight_g")
            or fields.get("hcgnofefffh") != cfg.get("catch_fish_size")
            or not math.isclose(float(fields.get("hkgndoipdlc", 0)), float(cfg.get("length_m", 0)),
                                rel_tol=1e-6, abs_tol=1e-6)):
        raise ValueError("result identity differs from the current caught fish")
