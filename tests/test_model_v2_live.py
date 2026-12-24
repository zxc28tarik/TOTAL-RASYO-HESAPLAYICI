"""Canli PostgreSQL: resmi KAP satirlari ve CSV ayni modelden gecer."""
from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2.extras import execute_values

from src.analytics.company_ratio_pipeline import run_company_core_ratios_asof
from src.analytics.ratios_calc import _shift_quarter_end, run_ratios_calc
from src.analytics.run_daily_pipeline import run_daily_pipeline
from src.analytics.val_ratios_pit import run_val_ratios_asof

RATIOS = "config/ratios.json"
LAST = date(2025, 12, 31)
ASOF = date(2026, 3, 31)
N = 30
TICKERS = [f"ZKAP{i:02d}" for i in range(N)] + [f"ZCSV{i:02d}" for i in range(N)]
FIELDS = ["revenue", "cogs", "gross_profit", "ebit", "net_income", "interest_exp", "total_assets",
          "total_equity", "current_assets", "current_liabilities", "cash_and_eq", "st_investments",
          "receivables", "inventory", "debt_st", "debt_lt", "cfo", "capex", "shares_out", "shares_diluted"]


@pytest.fixture()
def conn():
    dsn = os.environ.get("TOTAL_RASYO_TEST_DSN") or os.environ.get("PGDATABASE")
    if not dsn:
        pytest.skip("TOTAL_RASYO_TEST_DSN / PGDATABASE tanimli degil")
    c = psycopg2.connect(dsn if "=" in dsn or dsn.startswith("postgres") else f"dbname={dsn}")
    # XU100 takvimi paylasilir: mevcut satirlar saklanir ve aynen geri yuklenir.
    with c, c.cursor() as cur:
        cur.execute("SELECT * FROM core.index_prices_daily")
        saved = cur.fetchall()
    _clean(c)
    try:
        yield c
    finally:
        c.rollback()
        _clean(c)
        with c, c.cursor() as cur:
            if saved:
                execute_values(cur, "INSERT INTO core.index_prices_daily VALUES %s", saved)
        c.close()


def _clean(c):
    with c, c.cursor() as cur:
        for table in ("core.universe_stocks", "core.prices_daily", "core.financials_quarterly",
                      "core.company_metrics_quarterly", "analytics.ratios_quarterly",
                      "analytics.rsc_summary_quarterly", "analytics.rsc_scores_quarterly",
                      "analytics.module_scores", "analytics.period_8q_comparison",
                      "analytics.alpha_trailing", "analytics.beta_estimates",
                      "analytics.expected_band_periods", "analytics.m2_period_comparison",
                      "analytics.alpha_realized"):
            cur.execute(f"DELETE FROM {table} WHERE ticker LIKE 'ZKAP%%' OR ticker LIKE 'ZCSV%%'")
        cur.execute("DELETE FROM core.index_prices_daily")
        cur.execute("DELETE FROM analytics.module_production_lineage WHERE ticker LIKE 'ZKAP%%' OR ticker LIKE 'ZCSV%%'")


def _financials(i, quality, q):
    """quality 0..1: kar marji, nakit ve kaldiraci birlikte belirler."""
    rng = np.random.default_rng(1000 * i + q)
    rev = 1000.0 * (1 + 0.02 * (12 - q)) * rng.uniform(.97, 1.03)
    ebit = rev * (0.05 + 0.20 * quality) * rng.uniform(.95, 1.05)
    equity = 1000.0 + 2000.0 * quality
    return dict(
        revenue=rev, cogs=rev - ebit * 1.5, gross_profit=ebit * 1.5, ebit=ebit, net_income=ebit * .7,
        # Her onuncu sirket borcsuz: faiz karsilama hesaplanamaz.
        interest_exp=0.0 if i % 10 == 0 else 40.0, total_assets=5000.0, total_equity=equity,
        current_assets=1500.0, current_liabilities=1200.0 - 500 * quality, cash_and_eq=200.0,
        st_investments=50.0, receivables=400.0 - 100 * quality, inventory=300.0 - 100 * quality,
        debt_st=0.0 if i % 10 == 0 else 700.0 - 400 * quality,
        debt_lt=0.0 if i % 10 == 0 else 900.0 - 500 * quality,
        cfo=ebit * (.6 + .4 * quality), capex=50.0, shares_out=100.0, shares_diluted=100.0)


def _seed(c):
    days = [d.date() for d in pd.bdate_range("2024-06-03", ASOF)]
    rng = np.random.default_rng(7)
    market = np.cumprod(1 + rng.normal(0.001, 0.012, len(days)))
    with c, c.cursor() as cur:
        execute_values(cur, "INSERT INTO core.index_prices_daily (index_code,trade_date,close) VALUES %s",
                       [("XU100", d, float(1000 * m)) for d, m in zip(days, market)])
        for n, ticker in enumerate(TICKERS):
            i = n % N
            quality = i / (N - 1)
            cur.execute("INSERT INTO core.universe_stocks (ticker,company_name,sector_index_code,sector_code,is_active) "
                        "VALUES (%s,%s,'XU100','NONFIN',true)", (ticker, ticker))
            px = 20 * market * np.cumprod(1 + rng.normal(0, 0.015, len(days)))
            execute_values(cur, "INSERT INTO core.prices_daily (ticker,trade_date,close,adj_close) VALUES %s",
                           [(ticker, d, float(p), float(p)) for d, p in zip(days, px)], page_size=1000)
            for q in range(12):
                pe = _shift_quarter_end(LAST, -q)
                values = _financials(i, quality, q)
                published = datetime.combine(pe + timedelta(days=40), datetime.min.time(), timezone.utc)
                cols = ",".join(FIELDS)
                marks = ",".join(["%s"] * len(FIELDS))
                if ticker.startswith("ZKAP"):
                    sha = hashlib.sha256(f"{ticker}{pe}".encode()).hexdigest()
                    cur.execute(
                        f"INSERT INTO core.company_metrics_quarterly (ticker,sector_family,period_end,version_tag,"
                        f"version_sequence,published_at,source_disclosure_id,lineage_sha256,source_lineage,"
                        f"derivation_profile,derivation_version,is_complete,derivation_diagnostics,{cols}) "
                        f"VALUES (%s,'NONFIN',%s,%s,0,%s,%s,%s,'[]','P',1,true,'{{}}',{marks})",
                        (ticker, pe, f"DERIVED_{sha[:12].upper()}", published, f"S:{sha}", sha,
                         *[values[f] for f in FIELDS]))
                else:
                    cur.execute(
                        f"INSERT INTO core.financials_quarterly (ticker,period_end,version_tag,report_date,t0_date,"
                        f"unit_scale,{cols}) VALUES (%s,%s,'ORIGINAL',%s,%s,1,{marks})",
                        (ticker, pe, published.date(), published.date() + timedelta(days=1),
                         *[values[f] for f in FIELDS]))


@pytest.fixture()
def scores(conn):
    _seed(conn)
    analysis = datetime(2026, 3, 31, 17, 0, tzinfo=timezone.utc)
    kap = [t for t in TICKERS if t.startswith("ZKAP")]
    run_company_core_ratios_asof(conn, analysis_at=analysis, ratios_json_path=RATIOS, tickers=kap)
    run_val_ratios_asof(conn, analysis_at=analysis, tickers=kap, derivation_profile="P", derivation_version=1)
    run_ratios_calc(conn, RATIOS)
    run_daily_pipeline(conn, str(ASOF), weights_json_path="config/weights.json")
    df = pd.read_sql("SELECT * FROM analytics.module_scores WHERE asof_date=%(d)s AND ticker = ANY(%(t)s)",
                     conn, params={"d": ASOF, "t": TICKERS}).set_index("ticker")
    return df


def test_uctan_uca(scores):
    assert len(scores) == 2 * N
    m1 = scores["m1"].astype(float)
    quality = pd.Series({t: int(t[4:]) for t in scores.index})
    for prefix in ("ZKAP", "ZCSV"):
        part = m1[m1.index.str.startswith(prefix)]
        # Resmi KAP verisi M1'e ulasir ve gercek kaliteyi siralar.
        assert part.notna().all()
        assert part.rank().corr(quality[part.index]) > 0.9
        assert part.max() - part.min() > 0.4
    # Ayni finansallar iki kaynaktan ayni notu alir.
    kap = m1[m1.index.str.startswith("ZKAP")].to_numpy()
    csv = m1[m1.index.str.startswith("ZCSV")].to_numpy()
    assert np.abs(np.sort(kap) - np.sort(csv)).max() < 0.05
    # Borcsuz sirket "hesaplanamadi" diye notr puana dusmez.
    assert scores.loc["ZKAP20", "good_count_ge8"] > scores.loc["ZKAP05", "good_count_ge8"]
    assert scores[["m2", "m3", "ek4", "ek9", "final_score", "decision"]].notna().all().all()
    assert set(scores["m2_source"]) == {"PERIOD_VALUATION_V4"}
    assert set(scores["decision"]) == {"AL", "IZLE", "UZAK"}
    # Veto istisnadir: yalniz sektorunun en zayif sirketleri.
    vetolu = scores.index[scores["veto_flag"].astype(bool)]
    assert 0 < len(vetolu) < 0.25 * len(scores)
    assert quality[vetolu].max() < 0.35 * N
    assert not (scores["veto_flag"].astype(bool) & (scores["decision"] == "AL")).any()
