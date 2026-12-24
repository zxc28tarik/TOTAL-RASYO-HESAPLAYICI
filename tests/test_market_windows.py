"""Islem gunu pencereleri ve oynaklik verisi yetersizligi."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

import src.analytics.alpha_realized as ar
import src.analytics.run_daily_pipeline as rd
from src.utils.calendar import trading_day_offset

DAYS = [d.date() for d in pd.bdate_range("2025-01-01", periods=100)]


def test_takvim_disina_tasan_pencere_kisaltilmaz():
    assert trading_day_offset(DAYS[0], 63, DAYS) == DAYS[63]
    assert trading_day_offset(DAYS[-1], 0, DAYS) == DAYS[-1]
    assert trading_day_offset(DAYS[-5], 63, DAYS) is None


def _alpha(monkeypatch, t0):
    monkeypatch.setattr(ar, "get_trading_days", lambda conn: DAYS)
    monkeypatch.setattr(ar, "fetch_visible_reports", lambda conn, asof: pd.DataFrame(
        [dict(ticker="X", period_end=date(2024, 12, 31), version_tag="O", t0_date=t0)]))
    monkeypatch.setattr(ar, "_px", lambda conn, t, d: 100.0 if d == t0 else 104.0)
    monkeypatch.setattr(ar, "_ipx", lambda conn, i, d: 100.0)

    def read_sql(q, conn, params=None):
        if "universe_stocks" in q:
            return pd.DataFrame([dict(ticker="X", sector_index_code="XU100")])
        return pd.DataFrame([dict(beta_mkt=1.0, beta_sec=0.0)])
    monkeypatch.setattr(ar.pd, "read_sql", read_sql)
    return ar.compute_alpha_realized(None, 63, t0_max=str(DAYS[-1]))


def test_alfa_yalniz_tamamlanan_63_gunluk_pencerede_uretilir(monkeypatch):
    assert _alpha(monkeypatch, DAYS[-5]).empty


def test_tamamlanan_pencerede_alfa_uretilir(monkeypatch):
    assert _alpha(monkeypatch, DAYS[0])["alpha_real"].tolist() == [pytest.approx(0.04)]


def test_fiyati_oynamayan_veya_yeni_hisse_dusuk_risk_puani_almaz(monkeypatch):
    rng = np.random.default_rng(0)
    rows = [dict(ticker="DONUK", trade_date=d, px=10.0) for d in DAYS]
    rows += [dict(ticker="NORMAL", trade_date=d, px=p)
             for d, p in zip(DAYS, 10 * np.cumprod(1 + rng.normal(0, 0.02, 100)))]
    rows += [dict(ticker="YENI", trade_date=d, px=10.0 + i) for i, d in enumerate(DAYS[-3:])]
    monkeypatch.setattr(rd.pd, "read_sql", lambda *a, **k: pd.DataFrame(rows))
    out = rd._compute_ek9_vol(None, DAYS[-1]).set_index("ticker")["ek9"]
    assert list(out.index) == ["NORMAL"]
    assert 0.5 < out["NORMAL"] < 0.8
