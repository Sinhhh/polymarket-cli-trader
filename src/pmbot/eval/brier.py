"""Scoring helpers for probabilistic forecasts. Outcomes are 1 (YES) / 0 (NO)."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Forecast:
    p: float  # forecast probability of YES
    outcome: int  # 0 | 1


@dataclass
class ReliabilityBucket:
    lo: float
    hi: float
    n: int
    mean_forecast: float
    observed_rate: float


def brier_score(fs: list[Forecast]) -> float | None:
    if not fs:
        return None
    return sum((f.p - f.outcome) ** 2 for f in fs) / len(fs)


def skill_score(model: float | None, market: float | None) -> float | None:
    """1 − model/market: positive means the model beat the market."""
    if model is None or market is None or market == 0:
        return None
    return 1 - model / market


def reliability(fs: list[Forecast], buckets: int = 10) -> list[ReliabilityBucket]:
    out = []
    for i in range(buckets):
        lo, hi = i / buckets, (i + 1) / buckets
        in_b = [
            f for f in fs if f.p >= lo and (f.p <= hi if i == buckets - 1 else f.p < hi)
        ]
        if not in_b:
            continue
        out.append(
            ReliabilityBucket(
                lo=lo,
                hi=hi,
                n=len(in_b),
                mean_forecast=sum(f.p for f in in_b) / len(in_b),
                observed_rate=sum(f.outcome for f in in_b) / len(in_b),
            )
        )
    return out


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson score interval for a binomial proportion."""
    if n == 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((centre - margin) / denom, (centre + margin) / denom)


def log_loss(fs: list[Forecast], eps: float = 1e-6) -> float | None:
    """Binary log loss, −mean(y·log p + (1−y)·log(1−p)). Probabilities are clipped
    to [eps, 1 − eps] for the computation only; the forecasts are not changed."""
    if not fs:
        return None
    total = 0.0
    for f in fs:
        p = min(1 - eps, max(eps, f.p))
        total += math.log(p) if f.outcome == 1 else math.log(1 - p)
    return -total / len(fs)
