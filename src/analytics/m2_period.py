from __future__ import annotations

from bisect import bisect_right
from datetime import date
from typing import Callable, Mapping, Optional

import numpy as np
import pandas as pd
from src.analytics.rsc_scoring import (
    MIN_VAL_MULTIPLES, RatioMeta, _sector_neutral_percentiles)
from src.analytics.visible_reports import fetch_visible_reports
from psycopg2.extras import execute_values


def _sql_value(x):
    """Convert pandas/numpy missing values and scalar types into DB-friendly values."""
    try:
        if pd.isna(x):
            return None
    except Exception:
        pass
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating,)):
        return float(x)
    if isinstance(x, (np.bool_,)):
        return bool(x)
    return x


def _records_for_sql(df: pd.DataFrame):
    return [tuple(_sql_value(v) for v in row) for row in df.itertuples(index=False, name=None)]


def _slope(values: list[float]) -> Optional[float]:
    vals = [float(v) for v in values if v is not None and np.isfinite(float(v))]
    if len(vals) < 3:
        return None
    y = np.array(vals, dtype=float)
    x = np.arange(len(y), dtype=float)
    x -= x.mean()
    denom = float((x * x).sum())
    if denom == 0:
        return None
    return float((x * (y - y.mean())).sum() / denom)


def _is_good_number(x) -> bool:
    try:
        return x is not None and np.isfinite(float(x))
    except Exception:
        return False


def _band_pos(px: Optional[float], low: Optional[float], mid: Optional[float], high: Optional[float]) -> str:
    if not all(_is_good_number(x) for x in [px, low, mid, high]):
        return "UNKNOWN"
    px, low, mid, high = float(px), float(low), float(mid), float(high)
    if px < low:
        return "BELOW_LOW"
    if px < mid:
        return "LOWER_HALF"
    if px <= high:
        return "UPPER_HALF"
    return "ABOVE_HIGH"


def _discount_score(px: Optional[float], low: Optional[float], mid: Optional[float], high: Optional[float]) -> float:
    if not all(_is_good_number(x) for x in [px, low, mid, high]):
        return 0.5
    px, low, mid, high = float(px), float(low), float(mid), float(high)
    if high <= low or mid <= 0:
        return 0.5
    if px < low:
        return float(np.clip(0.68 + (low - px) / max(low, 1e-9), 0.68, 1.0))
    if px <= mid:
        # still attractive inside the lower half
        return float(np.clip(0.52 + (mid - px) / max(mid - low, 1e-9) * 0.16, 0.52, 0.68))
    if px <= high:
        return float(np.clip(0.25 + (high - px) / max(high - mid, 1e-9) * 0.27, 0.25, 0.52))
    return float(np.clip(0.25 - (px - high) / max(high, 1e-9), 0.0, 0.25))


def _follow_score(gap: Optional[float]) -> float:
    if gap is None or not np.isfinite(float(gap)):
        return 0.5
    # gap = band_mid_change - price_change. Positive means price lags expectation.
    return float(np.clip(0.5 + float(gap) / 0.50, 0.0, 1.0))


def _alpha_support_score(alpha: Optional[float]) -> float:
    if alpha is None or not np.isfinite(float(alpha)):
        return 0.5
    # Strong negative alpha means the opportunity may need confirmation.
    return float(np.clip((float(alpha) + 0.20) / 0.40, 0.0, 1.0))


def _fmt_band(low, high) -> str:
    if low is None or high is None or pd.isna(low) or pd.isna(high):
        return "bilinmiyor"
    return f"{float(low):.2f}-{float(high):.2f}"


def _fmt_num(x) -> str:
    if x is None or pd.isna(x):
        return "bilinmiyor"
    return f"{float(x):.2f}"


def _fmt_pct(x) -> str:
    if x is None or pd.isna(x):
        return "bilinmiyor"
    return f"%{float(x)*100:.1f}"


def _position_tr(pos: str) -> str:
    return {
        "BELOW_LOW": "bandın altında",
        "LOWER_HALF": "bandın alt/orta kısmında",
        "UPPER_HALF": "bandın orta/üst kısmında",
        "ABOVE_HIGH": "bandın üstünde",
        "UNKNOWN": "konumu hesaplanamadı",
    }.get(pos, "konumu hesaplanamadı")


def _label(m2: Optional[float], current_pos: str, follow_gap: Optional[float], quality_score: Optional[float]) -> str:
    if m2 is None:
        return "VALUATION_MISSING"
    q = 0.5 if quality_score is None or not np.isfinite(float(quality_score)) else float(quality_score)
    gap = 0.0 if follow_gap is None or not np.isfinite(float(follow_gap)) else float(follow_gap)
    if m2 >= 0.52 and current_pos == "BELOW_LOW" and gap > 0.08 and q >= 0.55:
        return "QUALITY_UP_PRICE_LAGGING"
    if m2 >= 0.70:
        return "UNDERPRICED"
    if m2 >= 0.52:
        return "WATCH_MISPRICING"
    if m2 <= 0.30:
        return "PRICED_OR_OVERPRICED"
    return "FAIR"


def _commentary(
    current_low, current_mid, current_high,
    prev_low, prev_mid, prev_high,
    current_px,
    prev_pos, current_pos,
    score_slope_8q,
    band_slope_8q,
    follow_gap,
    alpha,
    valuation_support=None,
) -> str:
    parts = []
    parts.append("Bandlar rapor gününden bugüne XU100 getirisiyle taşınmıştır.")
    parts.append(f"Bu dönem beklenen band {_fmt_band(current_low, current_high)}.")
    parts.append(f"Önceki dönem band {_fmt_band(prev_low, prev_high)}.")
    parts.append(f"Band ortası {_fmt_num(prev_mid)}'dan {_fmt_num(current_mid)}'a çıktı." if prev_mid is not None and current_mid is not None and not pd.isna(prev_mid) and not pd.isna(current_mid) and float(current_mid) >= float(prev_mid)
                 else f"Band ortası {_fmt_num(prev_mid)}'dan {_fmt_num(current_mid)}'a geldi.")
    parts.append(f"Bugünkü fiyat {_fmt_num(current_px)}.")
    parts.append(f"Fiyat önceki banda göre {_position_tr(prev_pos)}, yeni banda göre {_position_tr(current_pos)}.")

    if score_slope_8q is not None and np.isfinite(float(score_slope_8q)):
        if float(score_slope_8q) > 0.10:
            parts.append("Son 8 dönemde total rasyo notu yükseliyor.")
        elif float(score_slope_8q) < -0.10:
            parts.append("Son 8 dönemde total rasyo notu zayıflıyor.")
        else:
            parts.append("Son 8 dönemde total rasyo notu yatay/karışık ilerliyor.")

    if band_slope_8q is not None and np.isfinite(float(band_slope_8q)):
        if float(band_slope_8q) > 0:
            parts.append("Beklenen bandlar dönem dönem yukarı gidiyor.")
        elif float(band_slope_8q) < 0:
            parts.append("Beklenen bandlar dönem dönem aşağı geliyor.")
        else:
            parts.append("Beklenen bandlarda belirgin yön yok.")

    if follow_gap is not None and np.isfinite(float(follow_gap)):
        if float(follow_gap) > 0.08:
            parts.append("Fiyat bu band yükselişini takip etmiyor, geride kalıyor.")
        elif float(follow_gap) < -0.08:
            parts.append("Fiyat beklentiden daha hızlı hareket etmiş görünüyor.")
        else:
            parts.append("Fiyat beklenti değişimini büyük ölçüde takip ediyor.")

    if valuation_support is not None and np.isfinite(float(valuation_support)):
        v = float(valuation_support)
        if v >= 0.70:
            parts.append("Değerleme çarpanları evrene göre ucuz tarafta.")
        elif v <= 0.30:
            parts.append("Değerleme çarpanları evrene göre pahalı tarafta; iskonto sinyali temkinli okunmalı.")
        else:
            parts.append("Değerleme çarpanları evren ortalamasına yakın.")

    if alpha is not None and np.isfinite(float(alpha)):
        if float(alpha) < -0.03:
            parts.append("Son 63 günlük alpha hâlâ zayıf ama toparlanma varsa fırsat güçlenir.")
        elif float(alpha) > 0.03:
            parts.append("Son 63 günlük alpha pozitif; fiyatlama toparlanması başlamış olabilir.")
        else:
            parts.append("Son 63 günlük alpha nötr; fiyatlama teyidi henüz sınırlı.")
    else:
        parts.append("Son 63 günlük alpha hesaplanamadı; fiyatlama teyidi eksik.")

    return " ".join(parts)


PRICE_MULTIPLES = ("PE_TTM", "PB", "PS_TTM")
CHEAPNESS_MULTIPLES = PRICE_MULTIPLES + ("EV_EBIT_TTM",)


def reprice_val_ratios(frame: pd.DataFrame) -> pd.DataFrame:
    """Rapor gunu carpanlarini guncel fiyata tasir (price_ratio = bugun / t0).

    F/K, PD/DD ve F/S fiyatla dogru orantilidir; FD/FVOK'te yalniz piyasa
    degeri hareket eder, net borc sabit kalir.
    """
    d = frame.copy()
    for name in PRICE_MULTIPLES:
        d[name] = d[name] * d["price_ratio"]
    ev_now = d["EV_PROXY"] + d["MARKET_CAP_PROXY"] * (d["price_ratio"] - 1.0)
    d["EV_EBIT_TTM"] = (d["EV_EBIT_TTM"] * ev_now / d["EV_PROXY"]).where(
        (d["EV_PROXY"] > 0) & (ev_now > 0))
    return d


def cheapness_scores(
    repriced: pd.DataFrame, group_of: Mapping[str, str], min_group_size: int = 5,
) -> dict[str, float]:
    """Sektor icinde ucuzluk yuzdeligi (1 = en ucuz); en az iki carpan gerekir."""
    d = repriced.set_index("ticker")
    lower_better = RatioMeta("VAL", "VAL", "LOWER_BETTER")
    scores = pd.DataFrame({
        name: _sector_neutral_percentiles(d[name], dict(group_of), min_group_size, 0.01, lower_better)
        for name in CHEAPNESS_MULTIPLES
    })
    mean = scores.mean(axis=1).where(scores.notna().sum(axis=1) >= MIN_VAL_MULTIPLES)
    return {str(t): float(v) for t, v in mean.dropna().items()}


def fetch_cheapness(conn, asof: date, group_of: Mapping[str, str]) -> dict[str, float]:
    reports = fetch_visible_reports(conn, asof)
    if reports.empty:
        return {}
    latest = reports.sort_values("period_end").drop_duplicates("ticker", keep="last")
    ratios = pd.read_sql(
        """
        SELECT ticker, period_end, version_tag, ratio_name, ratio_value
        FROM analytics.ratios_quarterly
        WHERE ratio_name = ANY(%(names)s) AND NOT is_na
        """, conn, params={"names": [*CHEAPNESS_MULTIPLES, "EV_PROXY", "MARKET_CAP_PROXY"]})
    if ratios.empty:
        return {}
    ratios["period_end"] = pd.to_datetime(ratios["period_end"]).dt.date
    ratios["ratio_value"] = pd.to_numeric(ratios["ratio_value"], errors="coerce")
    d = latest.merge(ratios, on=["ticker", "period_end", "version_tag"])
    if d.empty:
        return {}
    wide = d.pivot(index="ticker", columns="ratio_name", values="ratio_value").reindex(
        columns=[*CHEAPNESS_MULTIPLES, "EV_PROXY", "MARKET_CAP_PROXY"]).reset_index()
    prices = pd.read_sql(
        """
        SELECT r.ticker, now.px / t0.px AS price_ratio
        FROM unnest(%(tickers)s::text[], %(t0)s::date[]) AS r(ticker, t0_date)
        JOIN LATERAL (
          SELECT COALESCE(adj_close, close) AS px FROM core.prices_daily p
          WHERE p.ticker=r.ticker AND p.trade_date <= r.t0_date
            AND p.trade_date >= r.t0_date - INTERVAL '10 days'
          ORDER BY p.trade_date DESC LIMIT 1) t0 ON t0.px > 0
        JOIN LATERAL (
          SELECT COALESCE(adj_close, close) AS px FROM core.prices_daily p
          WHERE p.ticker=r.ticker AND p.trade_date <= %(asof)s
            AND p.trade_date >= %(asof)s::date - INTERVAL '10 days'
          ORDER BY p.trade_date DESC LIMIT 1) now ON now.px > 0
        """, conn, params={"tickers": latest["ticker"].tolist(), "t0": latest["t0_date"].tolist(), "asof": asof})
    prices["price_ratio"] = pd.to_numeric(prices["price_ratio"], errors="coerce")
    return cheapness_scores(reprice_val_ratios(wide.merge(prices, on="ticker")), group_of)


def _market_growth(conn, asof: date, market_index: str = "XU100") -> Callable[[date], float]:
    """t0 -> XU100(asof) / XU100(t0). Endeks yoksa 1.0 (nominal band)."""
    ix = pd.read_sql(
        """
        SELECT trade_date, close FROM core.index_prices_daily
        WHERE index_code=%(i)s AND trade_date <= %(asof)s AND close > 0 ORDER BY trade_date
        """, conn, params={"i": market_index, "asof": asof})
    days = list(pd.to_datetime(ix["trade_date"]).dt.date)
    close = pd.to_numeric(ix["close"]).tolist()

    def growth(t0: date) -> float:
        i = bisect_right(days, t0) - 1
        return 1.0 if i < 0 else float(close[-1]) / float(close[i])
    return growth


def _finite_or_none(value) -> Optional[float]:
    return float(value) if _is_good_number(value) else None


def build_m2_rows(
    bands: pd.DataFrame,
    *,
    asof: date,
    px_map: Mapping[str, Optional[float]],
    market_growth: Callable[[date], float],
    trend_map: Mapping[str, object],
    alpha_map: Mapping[str, tuple],
    val_map: Mapping[str, float],
) -> pd.DataFrame:
    """V2: m2_final = sektor ici guncel ucuzluk. Band, takip ve sureklilik
    piyasaya gore duzeltilmis TANILARDIR; skora girmezler."""
    rows = []
    for ticker, g in bands.groupby("ticker", sort=False):
        ticker = str(ticker)
        g = g.sort_values("period_end").tail(8).reset_index(drop=True)
        current_px = px_map.get(ticker)
        if current_px is None:
            continue
        # Butun tutarlar bugunku piyasa seviyesine tasinir: piyasayla birlikte
        # hareket eden hisse ne ucuzlamis ne pahalanmis sayilir.
        growth = g["t0_date"].map(market_growth).astype(float)
        for column in ("p_exp_low", "p_exp_mid", "p_exp_high", "p0"):
            g[column] = g[column].astype(float) * growth
        cur = g.iloc[-1]
        prev = g.iloc[-2] if g.shape[0] >= 2 else cur

        c_low, c_mid, c_high = float(cur.p_exp_low), float(cur.p_exp_mid), float(cur.p_exp_high)
        p_low, p_mid, p_high = float(prev.p_exp_low), float(prev.p_exp_mid), float(prev.p_exp_high)
        prev_pos = _band_pos(current_px, p_low, p_mid, p_high)
        current_pos = _band_pos(current_px, c_low, c_mid, c_high)

        band_mid_change = (c_mid / p_mid - 1.0) if p_mid > 0 else None
        price_change = (current_px / float(prev.p0) - 1.0) if float(prev.p0) > 0 else None
        follow_gap = (band_mid_change - price_change) if band_mid_change is not None and price_change is not None else None

        band_mids = g["p_exp_mid"].tolist()
        band_slope = _slope(band_mids)
        price_to_mid = [p / m for p, m in zip(g["p0"], band_mids) if np.isfinite(m) and m > 0 and np.isfinite(p)]
        price_to_mid_latest = (current_px / c_mid) if c_mid > 0 else None
        price_to_mid_avg = float(np.mean(price_to_mid)) if price_to_mid else None
        price_to_mid_slope = _slope(price_to_mid)

        persistence = 0.5
        if band_slope is not None and price_to_mid_latest is not None:
            if band_slope > 0:
                lag_part = float(np.clip((1.0 - price_to_mid_latest) / 0.35, 0.0, 1.0))
                worsen_part = 0.5 if price_to_mid_slope is None else float(np.clip(0.5 - price_to_mid_slope / 0.10, 0.0, 1.0))
                persistence = float(np.clip(0.70 * lag_part + 0.30 * worsen_part, 0.0, 1.0))
            else:
                persistence = float(np.clip((1.0 - price_to_mid_latest) / 0.50, 0.0, 0.7))

        trend_row = trend_map.get(ticker)
        quality_score = _finite_or_none(getattr(trend_row, "quality_trend_score", None))
        score_slope_8q = _finite_or_none(getattr(trend_row, "score_slope_8q", None))
        alpha_val, alpha_score = alpha_map.get(ticker, (None, None))
        alpha_support = _alpha_support_score(alpha_val) if alpha_score is None else float(alpha_score)
        band_score = _discount_score(current_px, c_low, c_mid, c_high)
        follow = _follow_score(follow_gap)
        quality_support = 0.5 if quality_score is None else quality_score
        m2_final = _finite_or_none(val_map.get(ticker))
        rows.append((
            ticker, asof, cur.period_end, prev.period_end,
            c_low, c_mid, c_high, p_low, p_mid, p_high, current_px,
            prev_pos, current_pos, band_mid_change, price_change, follow_gap,
            band_slope, price_to_mid_latest, price_to_mid_avg, alpha_val,
            band_score, follow, persistence, alpha_support, quality_support, m2_final,
            m2_final, _label(m2_final, current_pos, follow_gap, quality_score),
            _commentary(
                c_low, c_mid, c_high, p_low, p_mid, p_high, current_px, prev_pos, current_pos,
                score_slope_8q, band_slope, follow_gap, alpha_val, valuation_support=m2_final),
        ))
    return pd.DataFrame(rows, columns=[
        "ticker", "asof_date", "latest_period_end", "prev_period_end",
        "current_p_exp_low", "current_p_exp_mid", "current_p_exp_high",
        "prev_p_exp_low", "prev_p_exp_mid", "prev_p_exp_high",
        "current_px", "price_pos_prev_band", "price_pos_current_band",
        "band_mid_change_1q", "price_change_since_prev_period", "follow_gap_1q",
        "band_mid_slope_8q", "price_to_band_mid_latest", "price_to_band_mid_avg_8q",
        "alpha_trailing_63d", "m2_band_score", "m2_follow_score", "m2_persistence_score",
        "m2_alpha_support_score", "m2_quality_support_score", "m2_valuation_support_score",
        "m2_final", "m2_label", "m2_commentary"
    ])


def compute_m2_period_comparison(
    conn, asof_date: str, horizon_days: int = 63,
    sector_group_map: Optional[Mapping[str, str]] = None,
    trend_asof: Optional[date] = None,
) -> pd.DataFrame:
    asof = pd.to_datetime(asof_date).date()
    bands = pd.read_sql(
        """
        SELECT *
        FROM analytics.expected_band_periods
        WHERE asof_date=%(asof)s AND horizon_days=%(h)s
        ORDER BY ticker, period_end
        """,
        conn,
        params={"asof": asof, "h": int(horizon_days)},
    )
    if bands.empty:
        return pd.DataFrame()
    bands["period_end"] = pd.to_datetime(bands["period_end"]).dt.date
    bands["t0_date"] = pd.to_datetime(bands["t0_date"]).dt.date
    for c in ["p_exp_low", "p_exp_mid", "p_exp_high", "p0", "total_ratio_score", "rsc_core_norm"]:
        bands[c] = pd.to_numeric(bands[c], errors="coerce")

    px = pd.read_sql(
        """
        SELECT DISTINCT ON (ticker) ticker, COALESCE(adj_close, close) AS current_px
        FROM core.prices_daily
        WHERE ticker = ANY(%(tickers)s) AND trade_date <= %(asof)s
        ORDER BY ticker, trade_date DESC
        """,
        conn,
        params={"tickers": bands["ticker"].astype(str).unique().tolist(), "asof": asof},
    )
    trend = pd.read_sql(
        "SELECT * FROM analytics.period_8q_comparison WHERE asof_date=%(asof)s",
        conn, params={"asof": trend_asof or asof},
    )
    alpha = pd.read_sql(
        """
        SELECT ticker, alpha_trailing, alpha_score
        FROM analytics.alpha_trailing
        WHERE asof_date=%(asof)s AND window_days=%(h)s
        """,
        conn,
        params={"asof": asof, "h": int(horizon_days)},
    )
    return build_m2_rows(
        bands, asof=asof,
        px_map={str(r.ticker): _finite_or_none(r.current_px) for r in px.itertuples(index=False)},
        market_growth=_market_growth(conn, asof),
        trend_map={str(r.ticker): r for r in trend.itertuples(index=False)},
        alpha_map={str(r.ticker): (_finite_or_none(r.alpha_trailing), _finite_or_none(r.alpha_score))
                   for r in alpha.itertuples(index=False)},
        val_map=fetch_cheapness(conn, asof, sector_group_map or {}),
    )


def upsert_m2_period_comparison(conn, df: pd.DataFrame) -> None:
    if df.empty:
        return
    rows = _records_for_sql(df)
    with conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO analytics.m2_period_comparison
                  (ticker, asof_date, latest_period_end, prev_period_end,
                   current_p_exp_low, current_p_exp_mid, current_p_exp_high,
                   prev_p_exp_low, prev_p_exp_mid, prev_p_exp_high,
                   current_px, price_pos_prev_band, price_pos_current_band,
                   band_mid_change_1q, price_change_since_prev_period, follow_gap_1q,
                   band_mid_slope_8q, price_to_band_mid_latest, price_to_band_mid_avg_8q,
                   alpha_trailing_63d, m2_band_score, m2_follow_score, m2_persistence_score,
                   m2_alpha_support_score, m2_quality_support_score, m2_valuation_support_score,
                   m2_final, m2_label, m2_commentary)
                VALUES %s
                ON CONFLICT (ticker, asof_date)
                DO UPDATE SET
                  latest_period_end=EXCLUDED.latest_period_end,
                  prev_period_end=EXCLUDED.prev_period_end,
                  current_p_exp_low=EXCLUDED.current_p_exp_low,
                  current_p_exp_mid=EXCLUDED.current_p_exp_mid,
                  current_p_exp_high=EXCLUDED.current_p_exp_high,
                  prev_p_exp_low=EXCLUDED.prev_p_exp_low,
                  prev_p_exp_mid=EXCLUDED.prev_p_exp_mid,
                  prev_p_exp_high=EXCLUDED.prev_p_exp_high,
                  current_px=EXCLUDED.current_px,
                  price_pos_prev_band=EXCLUDED.price_pos_prev_band,
                  price_pos_current_band=EXCLUDED.price_pos_current_band,
                  band_mid_change_1q=EXCLUDED.band_mid_change_1q,
                  price_change_since_prev_period=EXCLUDED.price_change_since_prev_period,
                  follow_gap_1q=EXCLUDED.follow_gap_1q,
                  band_mid_slope_8q=EXCLUDED.band_mid_slope_8q,
                  price_to_band_mid_latest=EXCLUDED.price_to_band_mid_latest,
                  price_to_band_mid_avg_8q=EXCLUDED.price_to_band_mid_avg_8q,
                  alpha_trailing_63d=EXCLUDED.alpha_trailing_63d,
                  m2_band_score=EXCLUDED.m2_band_score,
                  m2_follow_score=EXCLUDED.m2_follow_score,
                  m2_persistence_score=EXCLUDED.m2_persistence_score,
                  m2_alpha_support_score=EXCLUDED.m2_alpha_support_score,
                  m2_quality_support_score=EXCLUDED.m2_quality_support_score,
                  m2_valuation_support_score=EXCLUDED.m2_valuation_support_score,
                  m2_final=EXCLUDED.m2_final,
                  m2_label=EXCLUDED.m2_label,
                  m2_commentary=EXCLUDED.m2_commentary
                """,
                rows,
                page_size=2000,
            )
