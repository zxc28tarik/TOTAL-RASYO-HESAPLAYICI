from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from src.analytics.rsc_scoring import score_quarter, load_sector_config, build_sector_group_map
from src.analytics.betas import estimate_betas_for_date, upsert_betas
from src.analytics.alpha_realized import compute_alpha_realized, upsert_alpha_realized
from src.analytics.decile_map import build_decile_map, upsert_decile_map
from src.analytics.trailing_alpha import compute_trailing_alpha, upsert_trailing_alpha
from src.analytics.period_trend import build_period_8q_comparison, upsert_period_8q_comparison
from src.analytics.expected_band_periods import build_expected_band_periods, upsert_expected_band_periods
from src.analytics.m2_period import compute_m2_period_comparison, upsert_m2_period_comparison
from src.analytics.cross_section import cross_sectional_score
from src.analytics.total_rasyo_score import DEFAULT_WEIGHTS, MODULE_KEYS, compute_total_rasyo
from src.analytics.visible_reports import fetch_visible_reports


def _sql_value(x):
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




def _json_text_or_none(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            parsed = value
        return json.dumps(parsed, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, default=_sql_value)

def _load_weights(path: Optional[str]) -> Dict[str, float]:
    if not path:
        return dict(DEFAULT_WEIGHTS)
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    return cfg.get("base_weights", {})


def _resolve_pipeline_clock(
    asof: date,
    bank_analysis_at: Optional[str | datetime],
) -> tuple[datetime | None, date]:
    """Return exact analysis timestamp and the latest usable daily-market date.

    Without an exact timestamp, ``asof`` is treated as an end-of-day run. When
    a timestamp is supplied, every DATE-based market module uses the same
    conservative close cutoff; this prevents one module from seeing a close
    that another module correctly hides.
    """
    if bank_analysis_at is None:
        return None, asof
    if isinstance(bank_analysis_at, datetime):
        analysis_ts = bank_analysis_at
    else:
        try:
            analysis_ts = datetime.fromisoformat(str(bank_analysis_at).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("bank_analysis_at gecersiz ISO timestamp") from exc
    if analysis_ts.tzinfo is None or analysis_ts.utcoffset() is None:
        raise ValueError("bank_analysis_at timezone bilgisi icermeli")
    local_date = analysis_ts.astimezone(ZoneInfo("Europe/Istanbul")).date()
    if local_date != asof:
        raise ValueError("bank_analysis_at tarihi asof ile ayni olmali")
    from src.analytics.bank_batch_pipeline import daily_price_cutoff_date
    return analysis_ts, daily_price_cutoff_date(analysis_ts)


def _upsert_rsc(conn, df_scores: pd.DataFrame, df_sum: pd.DataFrame) -> None:
    with conn:
        with conn.cursor() as cur:
            if not df_scores.empty:
                rows = [tuple(_sql_value(v) for v in r) for r in df_scores.itertuples(index=False, name=None)]
                execute_values(
                    cur,
                    """
                    INSERT INTO analytics.rsc_scores_quarterly
                      (ticker,period_end,version_tag,ratio_name,pillar,score_1_10,level_percentile,trend_bonus,is_na)
                    VALUES %s
                    ON CONFLICT (ticker,period_end,version_tag,ratio_name)
                    DO UPDATE SET
                      pillar=EXCLUDED.pillar,
                      score_1_10=EXCLUDED.score_1_10,
                      level_percentile=EXCLUDED.level_percentile,
                      trend_bonus=EXCLUDED.trend_bonus,
                      is_na=EXCLUDED.is_na
                    """,
                    rows, page_size=5000
                )
            if not df_sum.empty:
                rows2 = [tuple(_sql_value(v) for v in r) for r in df_sum.itertuples(index=False, name=None)]
                execute_values(
                    cur,
                    """
                    INSERT INTO analytics.rsc_summary_quarterly
                      (ticker,period_end,version_tag,rsc_core_norm,rsc_val_norm,good_count_ge8,score_mean,score_std)
                    VALUES %s
                    ON CONFLICT (ticker,period_end,version_tag)
                    DO UPDATE SET
                      rsc_core_norm=EXCLUDED.rsc_core_norm,
                      rsc_val_norm=EXCLUDED.rsc_val_norm,
                      good_count_ge8=EXCLUDED.good_count_ge8,
                      score_mean=EXCLUDED.score_mean,
                      score_std=EXCLUDED.score_std
                    """,
                    rows2, page_size=5000
                )


def _compute_m1_from_period_trend(conn, asof: date) -> pd.DataFrame:
    df = pd.read_sql(
        """
        SELECT ticker, quality_trend_score AS m1, latest_period_end AS period_end,
               good_count_latest AS good_count_ge8
        FROM analytics.period_8q_comparison
        WHERE asof_date=%(asof)s
        """,
        conn, params={"asof": asof}
    )
    if df.empty:
        return pd.DataFrame(columns=["ticker", "m1", "period_end", "good_count_ge8"])
    df["m1"] = pd.to_numeric(df["m1"], errors="coerce").clip(0.0, 1.0)
    df["good_count_ge8"] = pd.to_numeric(df["good_count_ge8"], errors="coerce").fillna(0).astype(int)
    return df[["ticker", "m1", "period_end", "good_count_ge8"]]


# (kesim argumani, tablo, donem sutunu, m2_source ifadesi). Sonraki kaynak oncekini ezer.
SECTOR_M2_SOURCES = (
    ("holding", "analytics.holding_m2_scores", "nav_asof_date", "m2_source"),
    ("gyo", "analytics.gyo_m2_scores", "nav_asof_date", "m2_source"),
    ("insurance", "analytics.insurance_m2_scores", "period_end", "m2_source"),
    ("financial_institution", "analytics.financial_institution_m2_scores", "period_end", "m2_source"),
    ("nonfin", "analytics.nonfin_m2_scores", "anchor_period_end", "m2_source"),
    ("bank", "analytics.bank_m2_scores", "anchor_period_end", "'BANK_VALUATION_V47'::text"),
)


def _compute_m2_from_period_comparison(
    conn,
    asof: date,
    *,
    period_asof: date | None = None,
    bank_analysis_at: Optional[str | datetime] = None,
    nonfin_analysis_at: Optional[str | datetime] = None,
    holding_analysis_at: Optional[str | datetime] = None,
    gyo_analysis_at: Optional[str | datetime] = None,
    insurance_analysis_at: Optional[str | datetime] = None,
    financial_institution_analysis_at: Optional[str | datetime] = None,
) -> pd.DataFrame:
    """Sektor motorunun ucuzlugu; motor yoksa emsal carpanlar.

    Kullanilamayan degerleme (valuation_usable=false) notr 0.5 olarak
    ALINMAZ; kaynak yok sayilir.
    """
    columns = ["ticker", "m2", "m2_source", "m2_score_inputs"]
    frames = [pd.read_sql(
        """
        SELECT ticker, m2_final AS m2,
               'PERIOD_VALUATION_V4'::text AS m2_source,
               NULL::jsonb AS m2_score_inputs
        FROM analytics.m2_period_comparison
        WHERE asof_date=%(asof)s AND m2_final IS NOT NULL
        """,
        conn, params={"asof": period_asof or asof}
    )]
    cutoffs = {
        "bank": bank_analysis_at, "nonfin": nonfin_analysis_at, "holding": holding_analysis_at,
        "gyo": gyo_analysis_at, "insurance": insurance_analysis_at,
        "financial_institution": financial_institution_analysis_at,
    }
    for family, table, period_column, source in SECTOR_M2_SOURCES:
        if cutoffs[family] is None:
            continue
        cutoff, _ = _resolve_pipeline_clock(asof, cutoffs[family])
        override = pd.read_sql(
            f"""
            SELECT ticker, m2, m2_source, m2_score_inputs FROM (
              SELECT DISTINCT ON (ticker)
                     ticker, m2_score AS m2, {source} AS m2_source,
                     score_inputs AS m2_score_inputs, valuation_usable
              FROM {table}
              WHERE asof_date=%(asof)s
                AND analysis_at <= %(analysis_at)s
              ORDER BY ticker, analysis_at DESC, {period_column} DESC
            ) latest
            WHERE valuation_usable
            """,
            conn, params={"asof": asof, "analysis_at": cutoff}
        )
        if override.empty:
            continue
        replaced = set(override["ticker"].astype(str))
        frames = [frame[~frame["ticker"].astype(str).isin(replaced)] for frame in frames]
        frames.append(override)
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return pd.DataFrame(columns=columns)
    df = pd.concat(frames, ignore_index=True)
    df["ticker"] = df["ticker"].astype(str)
    df["m2"] = pd.to_numeric(df["m2"], errors="coerce").clip(0.0, 1.0)
    return df[columns]


def _compute_m3_from_trailing_alpha(conn, asof: date, window_days: int = 63) -> pd.DataFrame:
    df = pd.read_sql(
        """
        SELECT ticker, alpha_score AS m3
        FROM analytics.alpha_trailing
        WHERE asof_date=%(asof)s AND window_days=%(w)s
        """,
        conn, params={"asof": asof, "w": int(window_days)}
    )
    if df.empty:
        return pd.DataFrame(columns=["ticker", "m3"])
    df["m3"] = pd.to_numeric(df["m3"], errors="coerce").clip(0.0, 1.0)
    return df[["ticker", "m3"]]


def _price_matrix(conn, asof: date) -> pd.DataFrame:
    p = pd.read_sql(
        """
        SELECT ticker, trade_date, COALESCE(adj_close, close) AS px
        FROM core.prices_daily
        WHERE trade_date <= %(asof)s AND trade_date > %(asof)s::date - 550
        """,
        conn, params={"asof": asof}
    )
    if p.empty:
        return pd.DataFrame()
    p["trade_date"] = pd.to_datetime(p["trade_date"]).dt.date
    p["px"] = pd.to_numeric(p["px"], errors="coerce")
    return p.pivot_table(index="trade_date", columns="ticker", values="px", aggfunc="last").sort_index()


MOMENTUM_LOOKBACK = 252
MOMENTUM_SKIP = 21
MIN_RETURN_OBS = 20


def _compute_ek4_momentum(conn, asof: date) -> pd.DataFrame:
    """12-1 momentum: son 12 ayin, son ay HARIC, oynakliga bolunmus getirisi.

    Son ay disarida birakilir; kisa vadeli tersine donus etkisini tasir ve
    ayni donemi zaten M3 olcer.
    """
    px = _price_matrix(conn, asof)
    if px.shape[0] < MOMENTUM_LOOKBACK + 1:
        return pd.DataFrame(columns=["ticker", "ek4"])
    window = px.iloc[-(MOMENTUM_LOOKBACK + 1):-MOMENTUM_SKIP]
    total = np.log(window.iloc[-1] / window.iloc[0])
    vol = window.pct_change(fill_method=None).std(ddof=1)
    z = (total / (vol.where(vol > 0) * np.sqrt(len(window) - 1))).dropna()
    score = cross_sectional_score(z, fallback=lambda s: (0.5 + (s - s.median()) / 4.0).clip(0.0, 1.0))
    return pd.DataFrame({"ticker": score.index.astype(str), "ek4": score.values})


def _compute_ek1_goodcount(conn, asof: date) -> pd.DataFrame:
    df = pd.read_sql(
        """
        SELECT ticker, good_count_latest AS good_count_ge8
        FROM analytics.period_8q_comparison
        WHERE asof_date=%(asof)s
        """,
        conn, params={"asof": asof}
    )
    if df.empty:
        return pd.DataFrame(columns=["ticker","ek1","good_count_ge8"])
    gc = pd.to_numeric(df["good_count_ge8"], errors="coerce").fillna(0.0)
    df["ek1"] = (gc / 18.0).clip(0.0, 1.0)
    return df[["ticker","ek1","good_count_ge8"]]


def _compute_ek9_vol(conn, asof: date, lookback: int = 63) -> pd.DataFrame:
    px = _price_matrix(conn, asof)
    if px.shape[0] < lookback + 1:
        return pd.DataFrame(columns=["ticker", "ek9"])
    window = px.pct_change(fill_method=None).tail(lookback)
    vol = window.std(ddof=1)
    # Fiyati hic oynamayan veya gecmisi kisa hisse "dusuk riskli" degil, olculemez.
    vol = vol[(window.count() >= MIN_RETURN_OBS) & (vol > 0)]
    score = cross_sectional_score(-vol, fallback=lambda v: (1.0 + v / 0.06).clip(0.0, 1.0))
    return pd.DataFrame({"ticker": score.index.astype(str), "ek9": score.values})


def score_module_row(row: pd.Series, weights: Dict[str, float]) -> pd.Series:
    """Alti modulden veya veto girdisinden biri eksikse skor ve karar URETILMEZ."""
    modules = {key: row[key.lower()] for key in MODULE_KEYS}
    if any(pd.isna(v) for v in modules.values()) or pd.isna(row["good_count_ge8"]):
        return pd.Series({"base_score": None, "veto_flag": None, "final_score": None, "decision": None},
                         dtype=object)
    result = compute_total_rasyo(modules, good_count_ge8=row["good_count_ge8"], weights=weights)
    return pd.Series({k: result[k] for k in ("base_score", "veto_flag", "final_score", "decision")},
                     dtype=object)


def _upsert_module_scores(
    conn, df: pd.DataFrame, asof: date, horizon_days: int,
    *, analysis_at: datetime | None = None, source_run_key: str | None = None,
) -> None:
    if df.empty:
        return
    rows = []
    for r in df.itertuples(index=False):
        rows.append(tuple(_sql_value(v) for v in (
            r.ticker, asof, r.period_end, int(horizon_days),
            r.m1, r.m2, r.m3,
            r.m2_source,
            _json_text_or_none(r.m2_score_inputs),
            r.ek1, None, r.ek4, None, r.ek9,
            r.base_score, r.final_score,
            None if pd.isna(r.good_count_ge8) else int(r.good_count_ge8),
            r.decision, None if pd.isna(r.veto_flag) else bool(r.veto_flag), analysis_at, source_run_key
        )))
    with conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO analytics.module_scores
                  (ticker,asof_date,period_end,horizon_days,m1,m2,m3,m2_source,m2_score_inputs,
                   ek1,ek3,ek4,ek5_dilution,ek9,base_score,final_score,good_count_ge8,decision,veto_flag,
                   analysis_at,source_run_key)
                VALUES %s
                ON CONFLICT (ticker, asof_date, horizon_days)
                DO UPDATE SET
                  period_end=EXCLUDED.period_end,
                  m1=EXCLUDED.m1,
                  m2=EXCLUDED.m2,
                  m3=EXCLUDED.m3,
                  m2_source=EXCLUDED.m2_source,
                  m2_score_inputs=EXCLUDED.m2_score_inputs,
                  ek1=EXCLUDED.ek1,
                  ek3=EXCLUDED.ek3,
                  ek4=EXCLUDED.ek4,
                  ek5_dilution=EXCLUDED.ek5_dilution,
                  ek9=EXCLUDED.ek9,
                  base_score=EXCLUDED.base_score,
                  final_score=EXCLUDED.final_score,
                  good_count_ge8=EXCLUDED.good_count_ge8,
                  decision=EXCLUDED.decision,
                  veto_flag=EXCLUDED.veto_flag,
                  analysis_at=EXCLUDED.analysis_at,
                  source_run_key=EXCLUDED.source_run_key
                WHERE analytics.module_scores.analysis_at IS NULL
                   OR (EXCLUDED.analysis_at IS NOT NULL
                       AND EXCLUDED.analysis_at >= analytics.module_scores.analysis_at)
                """,
                rows, page_size=2000
            )

    # V22-A: URETICI TARAFI lineage. module_scores yazimini DEGISTIRMEZ;
    # ONA EK bir yan etki olarak calisir. analysis_at yoksa (eski cagri
    # sekli) lineage YAZILMAZ -- kimliksiz kayit uretmek yerine sessizce
    # atlanir; identity_known=false zaten V22-A tuketim snapshot'inda
    # bunu yansitir.
    if analysis_at is not None:
        from datetime import timezone as _tz
        from src.analytics.module_producer_lineage import ModuleRow, persist_producer_lineage
        satirlar = [ModuleRow(ticker=r.ticker, period_end=r.period_end)
                   for r in df.itertuples(index=False)]
        persist_producer_lineage(
            conn, satirlar, analysis_at=analysis_at,
            produced_at=datetime.now(_tz.utc),  # GERCEK duvar saati; PIT baglami analysis_at'ten AYRI
            source_run_key=source_run_key)


def run_daily_pipeline(
    conn,
    asof_date: str,
    ratios_json_path: str = "config/ratios.json",
    sectors_json_path: str = "config/sectors.json",
    weights_json_path: Optional[str] = None,
    horizon_days: int = 63,
    *,
    bank_analysis_at: Optional[str] = None,
    bank_anchor_period_end: Optional[str] = None,
) -> None:
    """Run the revised pipeline.

    Main project logic:
    - M1: sector-relative quality level (TTM ratios) + yearly improvement.
    - M2: cheapness only; sector engine if it ran, else current peer multiples.
    - M3 / Ek4: 63 day alpha and 12-1 momentum. Ek9: low volatility.
    - A company with a missing module gets no score and no decision.
    """
    asof = pd.to_datetime(asof_date).date()
    analysis_ts, market_asof = _resolve_pipeline_clock(asof, bank_analysis_at)

    # 1) RSC scoring from ratios table. This creates per-period total ratio notes.
    # Sector-neutral mode: percentiles are ranked within sector groups and the
    # sector policies in sectors.json shape allowed ratios + aggregation weights.
    index_to_group, sector_policies = load_sector_config(sectors_json_path)
    universe_sec = pd.read_sql(
        "SELECT ticker, sector_index_code, sector_code FROM core.universe_stocks",
        conn
    )
    sector_group_map = build_sector_group_map(universe_sec, index_to_group)

    ratios = pd.read_sql(
        "SELECT ticker, period_end, version_tag, ratio_name, ratio_value, is_na FROM analytics.ratios_quarterly",
        conn
    )
    ratios["period_end"] = pd.to_datetime(ratios["period_end"]).dt.date
    ratios = ratios.merge(
        fetch_visible_reports(conn, asof)[["ticker", "period_end", "version_tag"]],
        on=["ticker", "period_end", "version_tag"])
    if not ratios.empty:
        df_scores, df_sum = score_quarter(
            ratios,
            ratios_json_path=ratios_json_path,
            allowed_ratios=None,
            sector_group_map=sector_group_map,
            sector_policies=sector_policies,
        )
        _upsert_rsc(conn, df_scores, df_sum)

    # 2) Market/sector beta for the analysis date. Used by trailing alpha.
    bet = estimate_betas_for_date(conn, t0_date=str(market_asof))
    upsert_betas(conn, bet)

    # 3) Trailing alpha: asof - 63 trading days -> asof. No forward waiting.
    ta = compute_trailing_alpha(conn, asof_date=str(market_asof), window_days=horizon_days)
    upsert_trailing_alpha(conn, ta)

    # 4) Keep legacy forward alpha + decile map available for calibration/backtest if enough historical data exists.
    # The new period-band builder has a conservative RSC fallback, so the system does not fail on small datasets.
    ar = compute_alpha_realized(conn, horizon_days=horizon_days, t0_max=str(market_asof))
    upsert_alpha_realized(conn, ar)
    map_df, thr_df = build_decile_map(conn, window_end=str(market_asof), horizon_days=horizon_days, bucket_count=10)
    upsert_decile_map(conn, map_df, thr_df)

    # 5) M1 foundation: last 8 period total-ratio/RSC trend.
    period_df = build_period_8q_comparison(conn, asof_date=str(asof))
    upsert_period_8q_comparison(conn, period_df)

    # 6) Expected bands for the last 8 financial periods, not just the latest report.
    band_periods = build_expected_band_periods(conn, asof_date=str(market_asof), horizon_days=horizon_days, bucket_count=10)
    upsert_expected_band_periods(conn, band_periods)

    # 7) M2: current band vs previous band + 8-period band/fiyat takip farkı + alpha support.
    m2_period = compute_m2_period_comparison(conn, asof_date=str(market_asof), horizon_days=horizon_days,
                                             sector_group_map=sector_group_map, trend_asof=asof)
    upsert_m2_period_comparison(conn, m2_period)

    # 7.5) Optional BANK v4.7 valuation batch. Exact timestamp is mandatory;
    # daily date is not silently promoted to a timezone-less analysis moment.
    if analysis_ts is not None:
        from src.analytics.bank_batch_pipeline import run_bank_batch
        anchor = None if bank_anchor_period_end is None else pd.to_datetime(bank_anchor_period_end).date()
        run_bank_batch(
            conn, analysis_at=analysis_ts, anchor_period_end=anchor, persist=True
        )

    # 8) Final modules.
    m1 = _compute_m1_from_period_trend(conn, asof)
    m2 = _compute_m2_from_period_comparison(
        conn,
        asof,
        period_asof=market_asof,
        bank_analysis_at=analysis_ts,
        nonfin_analysis_at=analysis_ts,
        holding_analysis_at=analysis_ts,
        gyo_analysis_at=analysis_ts,
        insurance_analysis_at=analysis_ts,
        financial_institution_analysis_at=analysis_ts,
    )
    m3 = _compute_m3_from_trailing_alpha(conn, market_asof, window_days=horizon_days)
    ek1 = _compute_ek1_goodcount(conn, asof)
    ek4 = _compute_ek4_momentum(conn, market_asof)
    ek9 = _compute_ek9_vol(conn, market_asof)

    tickers = pd.read_sql("SELECT ticker FROM core.universe_stocks WHERE is_active=true", conn)
    df = pd.DataFrame({"ticker": tickers["ticker"].astype(str)}) if not tickers.empty else pd.DataFrame(columns=["ticker"])
    if df.empty:
        return

    df = df.merge(m1, on="ticker", how="left")
    df = df.merge(m2, on="ticker", how="left")
    df = df.merge(m3, on="ticker", how="left")
    df = df.merge(ek1, on="ticker", how="left", suffixes=("", "_ek1"))
    df = df.merge(ek4, on="ticker", how="left")
    df = df.merge(ek9, on="ticker", how="left")
    if "m2_source" not in df.columns:
        df["m2_source"] = "MISSING"
    else:
        df["m2_source"] = df["m2_source"].fillna("MISSING")
    if "m2_score_inputs" not in df.columns:
        df["m2_score_inputs"] = None

    # If period_end is missing from M1, fill from financials.
    if "period_end" not in df.columns or df["period_end"].isna().all():
        pe = fetch_visible_reports(conn, asof).groupby("ticker", as_index=False)["period_end"].max()
        df = df.drop(columns=[c for c in ["period_end"] if c in df.columns]).merge(pe, on="ticker", how="left")

    W = _load_weights(weights_json_path)
    totals = df.apply(score_module_row, axis=1, weights=W)
    df[["base_score", "veto_flag", "final_score", "decision"]] = totals
    _upsert_module_scores(conn, df, asof, horizon_days, analysis_at=analysis_ts)
