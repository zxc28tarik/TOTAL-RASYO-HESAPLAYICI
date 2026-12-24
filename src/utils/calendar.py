from __future__ import annotations
from bisect import bisect_left, bisect_right
from datetime import date
import pandas as pd


def get_trading_days(conn) -> list[date]:
    df = pd.read_sql(
        "SELECT trade_date FROM core.index_prices_daily WHERE index_code='XU100' ORDER BY trade_date ASC",
        conn
    )
    return list(pd.to_datetime(df["trade_date"]).dt.date)


def next_trading_day(d: date, trading_days: list[date]) -> date:
    if not trading_days:
        raise ValueError("Trading calendar is empty")
    for td in trading_days:
        if td > d:
            return td
    return trading_days[-1]


def add_trading_days(start: date, n: int, trading_days: list[date]) -> date:
    if not trading_days:
        raise ValueError("Trading calendar is empty")
    if start not in trading_days:
        valid = [d for d in trading_days if d >= start]
        start = valid[0] if valid else trading_days[-1]
    idx = trading_days.index(start)
    j = idx + n
    return trading_days[-1] if j >= len(trading_days) else trading_days[j]


def trading_day_offset(start: date, n: int, trading_days: list[date]) -> date | None:
    """`start`tan (dahil ilk islem gununden) n islem gunu sonrasi.

    add_trading_days'ten farki: takvim yetmiyorsa son gune KIRPMAZ, None doner.
    Kirpilmis pencere 4 gunluk getiriyi 63 gunluk diye kaydederdi.
    """
    idx = bisect_left(trading_days, start) + n
    return trading_days[idx] if idx < len(trading_days) else None


def holding_window(signal: date, hold_days: int, trading_days: list[date]) -> tuple[date, date] | None:
    """Sinyal gununun kapanisiyla uretilen karar en erken ERTESI islem gunu uygulanir."""
    entry_idx = bisect_right(trading_days, signal)
    if entry_idx + hold_days >= len(trading_days):
        return None
    return trading_days[entry_idx], trading_days[entry_idx + hold_days]
