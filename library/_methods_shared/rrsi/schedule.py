"""Annealed L0 update budget (Eq. anneal of RRSI, arXiv:2609.24972).

    b_t = ceil( b_min + (b_max - b_min) * 1/2 * (1 + cos(pi * t / T)) ),  t = 0..T-1

Early rounds may bundle several coordinated edits in one candidate; late rounds
anneal to sparse, single-component attributable edits.
"""

from __future__ import annotations

import math
import re

_GENID_DASH_RE = re.compile(r"^(\d+)-(\d+)$")
_GENID_ALPHA_RE = re.compile(r"^(\d+)([a-z]*)$")
_VARIANT_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def edit_budget(t: int, horizon: int, b_min: int = 1, b_max: int = 4) -> int:
    """Return b_t for 0-indexed round ``t`` of a ``horizon``-round run."""
    lo = max(1, int(b_min))
    hi = max(lo, int(b_max))
    if horizon <= 0:
        return hi
    clamped_t = max(0, min(int(t), int(horizon)))
    value = lo + (hi - lo) * 0.5 * (1.0 + math.cos(math.pi * clamped_t / horizon))
    # Guard against 1.0000000002 -> 2 from floating-point error at t == horizon.
    return int(math.ceil(round(value, 9)))


def budget_table(horizon: int, b_min: int = 1, b_max: int = 4) -> list[int]:
    """Return the full annealed budget schedule for rounds ``0..horizon-1``."""
    return [edit_budget(t, horizon, b_min, b_max) for t in range(max(0, int(horizon)))]


def _variant_label(index: int) -> str:
    if 0 <= index < len(_VARIANT_ALPHABET):
        return _VARIANT_ALPHABET[index]
    return f"V{index}"


def parse_genid_round(genid: str) -> tuple[int, int, str]:
    """Map an RSIHub ``genid`` (e.g. ``'1'``, ``'1-0'``, ``'1-1'``, ``'2b'``) to ``(t, variant_index, variant_label)``.

    Genesis ``'0'`` maps to ``(-1, 0, '-')``. Generation ``1`` maps to round ``t = 0``.
    """
    raw = str(genid).strip()
    if raw == "0":
        return -1, 0, "-"
    dash_match = _GENID_DASH_RE.match(raw)
    if dash_match:
        gen_num = int(dash_match.group(1))
        v_idx = max(0, int(dash_match.group(2)))
        if gen_num <= 0:
            return -1, 0, "-"
        return gen_num - 1, v_idx, _variant_label(v_idx)
    alpha_match = _GENID_ALPHA_RE.match(raw)
    if alpha_match:
        gen_num = int(alpha_match.group(1))
        suffix = alpha_match.group(2)
        if gen_num <= 0:
            return -1, 0, "-"
        if not suffix:
            return gen_num - 1, 0, "A"
        v_idx = 0
        for ch in suffix:
            v_idx = v_idx * 26 + (ord(ch) - ord("a"))
        return gen_num - 1, max(0, v_idx), suffix.upper()
    head = raw.split("-", 1)[0]
    if head.isdigit() and int(head) > 0:
        return int(head) - 1, 0, "A"
    return 0, 0, "A"
