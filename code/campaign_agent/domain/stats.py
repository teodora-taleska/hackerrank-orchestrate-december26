"""Small-sample statistics for proportions and two-arm comparisons (standard library only)."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

Z95 = 1.959963984540054


def wilson_interval(successes: int, trials: int, z: float = Z95) -> tuple[float, float] | None:
    """Wilson score interval for a proportion, as fractions in [0, 1]."""
    if trials <= 0:
        return None
    p = successes / trials
    denom = 1 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denom
    half = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact test on [[a, b], [c, d]] (successes/failures per arm)."""
    row1, row2, col1 = a + b, c + d, a + c
    n = row1 + row2
    lo, hi = max(0, col1 - row2), min(col1, row1)

    def logp(x: int) -> float:
        return _log_comb(row1, x) + _log_comb(row2, col1 - x) - _log_comb(n, col1)

    observed = logp(a)
    total = 0.0
    for x in range(lo, hi + 1):
        lp = logp(x)
        if lp <= observed + 1e-9:
            total += math.exp(lp)
    return min(1.0, total)


def two_proportion_z(s1: int, n1: int, s2: int, n2: int) -> float | None:
    if n1 <= 0 or n2 <= 0:
        return None
    pooled = (s1 + s2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return None
    return (s1 / n1 - s2 / n2) / se


def required_n_per_arm(p1: float, p2: float, alpha_z: float = Z95, power_z: float = 0.8416212335729143) -> int | None:
    """Approximate per-arm sample size to detect p1 vs p2 at 95% confidence and 80% power."""
    if not (0 < p1 < 1 and 0 < p2 < 1) or p1 == p2:
        return None
    pbar = (p1 + p2) / 2
    num = (alpha_z * math.sqrt(2 * pbar * (1 - pbar)) + power_z * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2))) ** 2
    return math.ceil(num / (p1 - p2) ** 2)


@dataclass(frozen=True)
class ArmRate:
    label: str
    successes: int
    trials: int

    @property
    def rate(self) -> float | None:
        return self.successes / self.trials if self.trials else None


@dataclass(frozen=True)
class RateComparison:
    a: ArmRate
    b: ArmRate
    rate_a_pct: float | None
    rate_b_pct: float | None
    diff_pct_points: float | None
    ci_a_pct: tuple[float, float] | None
    ci_b_pct: tuple[float, float] | None
    p_value: float
    significant_95: bool
    intervals_overlap: bool | None
    small_sample: bool
    verdict: str

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


MIN_TRIALS = 30
MIN_EVENTS = 5


def compare_rates(a: ArmRate, b: ArmRate) -> RateComparison:
    """Compare two binomial rates. Fisher's exact test is used for the p-value at every size."""
    ra, rb = a.rate, b.rate
    ci_a = wilson_interval(a.successes, a.trials)
    ci_b = wilson_interval(b.successes, b.trials)
    p = fisher_exact_two_sided(a.successes, a.trials - a.successes, b.successes, b.trials - b.successes)
    overlap = None
    if ci_a and ci_b:
        overlap = not (ci_a[1] < ci_b[0] or ci_b[1] < ci_a[0])
    small = min(a.trials, b.trials) < MIN_TRIALS or (a.successes + b.successes) < MIN_EVENTS
    significant = p < 0.05
    if ra is None or rb is None:
        verdict = "not comparable: an arm has no trials"
    elif significant:
        better = a.label if ra > rb else b.label
        verdict = f"{better} has the higher rate (p={p:.3g})"
    elif small:
        verdict = f"inconclusive: sample too small to separate the arms (p={p:.3g})"
    else:
        verdict = f"no significant difference (p={p:.3g})"
    pct = lambda x: None if x is None else round(100 * x, 2)  # noqa: E731
    ci_pct = lambda ci: None if ci is None else (round(100 * ci[0], 2), round(100 * ci[1], 2))  # noqa: E731
    return RateComparison(
        a=a,
        b=b,
        rate_a_pct=pct(ra),
        rate_b_pct=pct(rb),
        diff_pct_points=None if ra is None or rb is None else round(100 * (ra - rb), 2),
        ci_a_pct=ci_pct(ci_a),
        ci_b_pct=ci_pct(ci_b),
        p_value=round(p, 4),
        significant_95=significant,
        intervals_overlap=overlap,
        small_sample=small,
        verdict=verdict,
    )


def guardrail_headroom(numerator: int, denominator: int, operator: str, limit_pct: float) -> dict:
    """How many more bad events (for <= limits) the cell could absorb before breaching, and the
    upper 95% bound of the rate. Used for explanation only; the limit check itself is exact."""
    rate_pct = 100 * numerator / denominator if denominator else None
    ci = wilson_interval(numerator, denominator)
    out = {
        "rate_pct": None if rate_pct is None else round(rate_pct, 2),
        "ci95_pct": None if ci is None else [round(100 * ci[0], 2), round(100 * ci[1], 2)],
        "max_events_within_limit": None,
    }
    if denominator and operator in ("<=", "<"):
        allowed = limit_pct / 100 * denominator
        max_events = math.floor(allowed) if operator == "<=" else math.ceil(allowed) - 1
        out["max_events_within_limit"] = max(max_events, -1)
    return out
