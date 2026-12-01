"""Offline evaluation and trace reporting."""

from collections.abc import Sequence
from statistics import median


def latency_percentiles(samples: Sequence[float]) -> tuple[float, float]:
    """Return P50 and P95 using linear interpolation, or zeroes for no samples."""
    if not samples:
        return 0.0, 0.0
    ordered = sorted(samples)
    lower, weight = divmod((len(ordered) - 1) * 0.95, 1)
    index = int(lower)
    low = ordered[index]
    high = ordered[min(index + 1, len(ordered) - 1)]
    return float(median(ordered)), low + weight * (high - low)


def markdown_cell(text: str) -> str:
    return " ".join(text.splitlines()).replace("\\", "\\\\").replace("|", "\\|")
