"""Small model-specific helpers for upstream Dahua compatibility."""

from __future__ import annotations

import re

_SDT4E425_RE = re.compile(
    r"^(?:DH-)?SDT4E425-4F-GB-A-PV1(?:-.+)?$",
    re.IGNORECASE,
)


def is_sdt4e425(model: str | None) -> bool:
    """Return True for the hardware-validated Dahua SDT4E425 model family."""
    return bool(_SDT4E425_RE.match((model or "").strip()))


def is_h4c(model: str | None) -> bool:
    """Return True for the DH-H4C, whose presets work over RPC2 only (#1287).

    The whole name and nothing longer: one owner measured one camera, and it
    answers 400 to the CGI GotoPreset while RPC2 lists its presets and moves
    it. A single sensor, so nothing else the SDT4E425 gets applies to it.
    """
    return (model or "").strip().upper() in ("DH-H4C", "H4C")


def uses_rpc2_presets(model: str | None) -> bool:
    """Return True where presets are listed and driven over RPC2, on channel 1."""
    return is_sdt4e425(model) or is_h4c(model)
