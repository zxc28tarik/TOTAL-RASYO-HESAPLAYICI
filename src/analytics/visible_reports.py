"""Bir analiz gununde gorunen finansal raporlar: donem basina TEK surum.

M1, band, alfa ve decile adimlarinin ortak kaynagidir. Iki kaynagi birlestirir:

* core.financials_quarterly      -- elle yuklenen CSV
* core.company_metrics_quarterly -- resmi KAP hatti

Ayni sirket/donem icin secim sirasi: orani hesaplanmis olan > eksiksiz KAP >
CSV > eksik KAP > daha yeni yayin.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from src.utils.calendar import get_trading_days

ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")
COLUMNS = ["ticker", "period_end", "version_tag", "t0_date"]


def kap_t0_date(published_at: datetime, trading_days: list[date]) -> Optional[date]:
    """Yayinin Istanbul gununden SONRAKI ilk islem gunu; henuz yoksa None."""
    local_day = published_at.astimezone(ISTANBUL_TZ).date()
    return next((d for d in trading_days if d > local_day), None)


def select_visible_reports(candidates: pd.DataFrame, asof: date) -> pd.DataFrame:
    if candidates.empty:
        return pd.DataFrame(columns=COLUMNS)
    d = candidates[candidates["t0_date"].map(lambda t: not pd.isna(t) and t <= asof)].copy()
    if d.empty:
        return pd.DataFrame(columns=COLUMNS)
    d["_source"] = [
        1 if source == "CSV" else (2 if complete else 0)
        for source, complete in zip(d["source"], d["is_complete"])
    ]
    d = d.sort_values(
        ["ticker", "period_end", "has_ratios", "_source", "t0_date", "version_sequence", "version_tag"])
    return (d.drop_duplicates(["ticker", "period_end"], keep="last")[COLUMNS]
             .reset_index(drop=True))


def fetch_visible_reports(conn: Any, asof: date) -> pd.DataFrame:
    csv = pd.read_sql(
        """
        SELECT f.ticker, f.period_end, f.version_tag, f.t0_date,
               'CSV' AS source, true AS is_complete, 0 AS version_sequence,
               EXISTS (SELECT 1 FROM analytics.ratios_quarterly r
                       WHERE r.ticker=f.ticker AND r.period_end=f.period_end
                         AND r.version_tag=f.version_tag) AS has_ratios
        FROM core.financials_quarterly f
        WHERE f.t0_date <= %(asof)s
        """, conn, params={"asof": asof})
    frames = [csv]
    has_kap = pd.read_sql(
        "SELECT to_regclass('core.company_metrics_quarterly') IS NOT NULL AS ok", conn)
    if bool(has_kap["ok"].iloc[0]):
        kap = pd.read_sql(
            """
            SELECT m.ticker, m.period_end, m.version_tag, m.published_at,
                   'KAP' AS source, m.is_complete, m.version_sequence,
                   EXISTS (SELECT 1 FROM analytics.ratios_quarterly r
                           WHERE r.ticker=m.ticker AND r.period_end=m.period_end
                             AND r.version_tag=m.version_tag) AS has_ratios
            FROM core.company_metrics_quarterly m
            WHERE m.published_at < (%(asof)s::date + 1)
            """, conn, params={"asof": asof})
        if not kap.empty:
            trading_days = get_trading_days(conn)
            published = pd.to_datetime(kap.pop("published_at"), utc=True)
            kap["t0_date"] = [kap_t0_date(ts, trading_days) for ts in published]
            frames.append(kap)
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    rows = pd.concat(frames, ignore_index=True)
    for column in ("period_end", "t0_date"):
        rows[column] = [None if pd.isna(v) else pd.Timestamp(v).date() for v in rows[column]]
    rows["ticker"] = rows["ticker"].astype(str)
    rows["version_tag"] = rows["version_tag"].astype(str)
    return select_visible_reports(rows, asof)
