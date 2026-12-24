"""Kesitsel (o gunun evrenine gore) puanlama."""
from __future__ import annotations

from typing import Callable

import pandas as pd

MIN_UNIVERSE = 20


def mid_percentile(x: pd.Series) -> pd.Series:
    """(sira - 0.5) / n. Tek uyeli havuz 1.0 degil 0.5 verir; NaN, NaN kalir."""
    return (x.rank(method="average") - 0.5) / x.notna().sum()


def cross_sectional_score(
    x: pd.Series,
    *,
    fallback: Callable[[pd.Series], pd.Series],
    min_universe: int = MIN_UNIVERSE,
) -> pd.Series:
    """Butun moduller ayni dagilima (0..1 duz) sahip olsun ki agirliklar
    gercekten yazdiklari anlama gelsin. Evren kucukse mutlak olcek kullanilir."""
    return mid_percentile(x) if x.notna().sum() >= min_universe else fallback(x)
