"""Algorithm 2 of RRSI: selection-side regularization as pure functions.

For every screened candidate H' with measurement (S', C'):

    Delta S = S' - S_t,   Delta C = (C' - C_t) / C_t
    c = [Delta C <= beta0 + beta1 * Delta S]             if Delta S > delta
        [w_s * Delta S - w_c * Delta C + w_n * nu(l') > 0]  otherwise
    admissible  iff  S' >= S* - delta  and  c  and  no domain guard violation

    H_{t+1} = argmax_{H' admissible} S',  or H_t if none is admissible
    S*      = max(S*, S_{t+1})
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field

from .calibrate import relative_cost_change
from .components import novelty


@dataclass(frozen=True)
class SelectionParams:
    delta: float = 0.017
    beta0: float = 0.10
    beta1: float = 44.5
    w_s: float = 0.0
    w_c: float = 15.0
    w_n: float = 0.5


@dataclass
class CandidateMeasurement:
    genid: str
    variant: str
    components: list[str]
    S: float | None = None
    C: float | None = None
    gate_failure: str | None = None
    guards: list[str] = field(default_factory=list)


@dataclass
class Decision:
    genid: str
    variant: str
    admissible: bool
    reason: str
    S: float | None = None
    C: float | None = None
    delta_S: float | None = None
    delta_C: float | None = None
    novelty: int = 0
    guards: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def cost_rule(
    delta_S: float,
    delta_C: float,
    nov: int,
    params: SelectionParams,
) -> tuple[bool, str]:
    """Evaluate Algorithm 2 line 5 token/cost regularization condition ``c``."""
    if delta_S > params.delta:
        budget = params.beta0 + params.beta1 * delta_S
        ok = delta_C <= budget + 1e-12
        cmp_str = "<=" if ok else ">"
        return ok, (
            f"gain {delta_S:+.4f} > delta {params.delta:.4f}; cost change "
            f"{delta_C:+.3f} {cmp_str} budget {budget:.3f} "
            f"(beta0 {params.beta0} + beta1 {params.beta1} * dS)"
        )
    shaped = params.w_s * delta_S - params.w_c * delta_C + params.w_n * nov
    ok = shaped > 0.0
    cmp_str = ">" if ok else "<="
    return ok, (
        f"gain {delta_S:+.4f} within delta {params.delta:.4f}; shaped "
        f"{params.w_s}*dS - {params.w_c}*dC + {params.w_n}*nu = {shaped:+.4f} "
        f"{cmp_str} 0 (nu={nov})"
    )


def judge(
    cand: CandidateMeasurement,
    *,
    incumbent_S: float,
    incumbent_C: float | None,
    S_star: float,
    params: SelectionParams,
    incumbent_counts: dict[str, int],
) -> Decision:
    """Judge admissibility of one candidate ``H'`` against incumbent ``H_t`` and floor ``S* - delta``."""
    if cand.S is None:
        return Decision(
            genid=cand.genid,
            variant=cand.variant,
            admissible=False,
            reason=cand.gate_failure or "not evaluated",
            guards=list(cand.guards),
        )
    dS = float(cand.S) - float(incumbent_S)
    if cand.C is None or incumbent_C is None or cand.C <= 0 or incumbent_C <= 0:
        return Decision(
            genid=cand.genid,
            variant=cand.variant,
            admissible=False,
            reason="missing measured cost for parent or candidate",
            S=cand.S,
            C=cand.C,
            delta_S=dS,
            guards=list(cand.guards),
        )
    dC = relative_cost_change(cand.C, incumbent_C)
    nov = novelty(cand.components, incumbent_counts)
    floor = float(S_star) - float(params.delta)
    if float(cand.S) + 1e-12 < floor:
        return Decision(
            genid=cand.genid,
            variant=cand.variant,
            admissible=False,
            reason=(
                f"below noise-adjusted floor: S' {cand.S:.4f} < "
                f"S* {S_star:.4f} - delta {params.delta:.4f} ({floor:.4f})"
            ),
            S=cand.S,
            C=cand.C,
            delta_S=dS,
            delta_C=dC,
            novelty=nov,
            guards=list(cand.guards),
        )
    ok, why = cost_rule(dS, dC, nov, params)
    if not ok:
        return Decision(
            genid=cand.genid,
            variant=cand.variant,
            admissible=False,
            reason=f"cost rule failed: {why}",
            S=cand.S,
            C=cand.C,
            delta_S=dS,
            delta_C=dC,
            novelty=nov,
            guards=list(cand.guards),
        )
    if cand.guards:
        return Decision(
            genid=cand.genid,
            variant=cand.variant,
            admissible=False,
            reason="domain guard violated: " + "; ".join(cand.guards),
            S=cand.S,
            C=cand.C,
            delta_S=dS,
            delta_C=dC,
            novelty=nov,
            guards=list(cand.guards),
        )
    return Decision(
        genid=cand.genid,
        variant=cand.variant,
        admissible=True,
        reason=f"admissible: {why}",
        S=cand.S,
        C=cand.C,
        delta_S=dS,
        delta_C=dC,
        novelty=nov,
        guards=[],
    )


def select_round(
    cands: Sequence[CandidateMeasurement],
    *,
    incumbent_S: float,
    incumbent_C: float | None,
    S_star: float,
    params: SelectionParams,
    incumbent_counts: dict[str, int],
) -> tuple[CandidateMeasurement | None, list[Decision]]:
    """Judge every candidate in round ``t`` and return ``(winner_or_None, decisions)``."""
    decisions = [
        judge(
            cand,
            incumbent_S=incumbent_S,
            incumbent_C=incumbent_C,
            S_star=S_star,
            params=params,
            incumbent_counts=incumbent_counts,
        )
        for cand in cands
    ]
    admissible = [(cand, dec) for cand, dec in zip(cands, decisions, strict=True) if dec.admissible]
    if not admissible:
        return None, decisions
    # Stable argmax preserves draft order for equal admissible scores.
    winner, _ = max(admissible, key=lambda pair: pair[1].S if pair[1].S is not None else -math.inf)
    return winner, decisions
