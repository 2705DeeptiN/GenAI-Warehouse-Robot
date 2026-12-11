"""Small dependency-free summaries calculated from raw experiment records."""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable


def summarize(values: Iterable[float]) -> dict[str, float | int | None]:
    data = [float(value) for value in values]
    count = len(data)
    if not count:
        return {
            "sample_count": 0,
            "mean": None,
            "standard_deviation": None,
            "ci_95_low": None,
            "ci_95_high": None,
        }
    mean = statistics.fmean(data)
    deviation = statistics.stdev(data) if count > 1 else 0.0
    half_width = 1.96 * deviation / math.sqrt(count) if count > 1 else None
    return {
        "sample_count": count,
        "mean": mean,
        "standard_deviation": deviation,
        "ci_95_low": mean - half_width if half_width is not None else None,
        "ci_95_high": mean + half_width if half_width is not None else None,
    }


def count_outcomes(values: Iterable[bool]) -> dict[str, int | float]:
    outcomes = list(values)
    successes = sum(bool(value) for value in outcomes)
    total = len(outcomes)
    rate = successes / total if total else 0.0
    if total:
        z = 1.96
        denominator = 1 + z * z / total
        center = (rate + z * z / (2 * total)) / denominator
        half_width = (
            z
            * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
            / denominator
        )
        ci_low = max(0.0, center - half_width)
        ci_high = min(1.0, center + half_width)
    else:
        ci_low = ci_high = None
    return {
        "sample_count": total,
        "success_count": successes,
        "failure_count": total - successes,
        "success_rate": rate,
        "success_rate_ci_95_low": ci_low,
        "success_rate_ci_95_high": ci_high,
    }

