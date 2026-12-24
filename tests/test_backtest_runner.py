"""Ortusen elde tutma pencerelerinde sermaye bir kez kullanilir."""
from __future__ import annotations


import numpy as np
import pandas as pd
import pytest

import src.analytics.backtest_runner as bt

DAILY = 1.001


@pytest.fixture()
def market(monkeypatch, tmp_path):
    days = [d.date() for d in pd.bdate_range("2024-01-01", periods=273)]
    price = {d: DAILY ** i for i, d in enumerate(days)}
    saved = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bt, "get_trading_days", lambda conn: days)
    monkeypatch.setattr(bt, "_get_al_tickers", lambda conn, d: ["X"])
    monkeypatch.setattr(bt, "_close", lambda conn, t, d: price[d])
    monkeypatch.setattr(bt, "_idx_close", lambda conn, i, d: price[d])
    real = bt._write_db

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, row): saved["run"] = row
        def mogrify(self, *a): return b""

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return Cursor()

    monkeypatch.setattr(bt, "execute_values", lambda cur, sql, rows, page_size: saved.update(ts=rows))
    saved.update(days=days, conn=Conn(), write=real)
    return saved


def _run(market, end=251, **kw):
    bt.run_backtest(market["conn"], str(market["days"][0]), str(market["days"][end]), **kw)
    cols = ["run_id", "start", "end", "rebalance", "hold", "n", "avg_n_al", "cum", "ann",
            "vol", "sharpe", "max_dd", "bench_cum", "turnover", "ir"]
    return dict(zip(cols, market["run"]))


def test_ortusen_pencereler_getiriyi_katlamaz(market):
    r = _run(market, rebalance="step5", hold_days=20)
    al_tut_yillik = DAILY ** (252) - 1
    assert r["ann"] == pytest.approx(al_tut_yillik, abs=0.03)
    assert r["cum"] < 0.33
    assert r["bench_cum"] == pytest.approx(r["cum"])


def test_ortusen_ve_ortusmeyen_kosu_ayni_sonuca_yakindir(market):
    ortusen = _run(market, rebalance="step5", hold_days=20)["ann"]
    tekil = _run(market, rebalance="step5", hold_days=5)["ann"]
    assert ortusen == pytest.approx(tekil, abs=0.03)


def test_giris_sinyalden_sonraki_islem_gunudur(market, monkeypatch):
    istenen = []
    monkeypatch.setattr(bt, "_close", lambda conn, t, d: istenen.append(d) or 1.0)
    _run(market, end=0, rebalance="step5", hold_days=20)
    assert istenen == [market["days"][1], market["days"][21]]


def test_tamamlanmamis_pencere_kullanilmaz(market):
    _run(market, end=272, rebalance="step5", hold_days=20)
    son_sinyal = max(r[1] for r in market["ts"])
    assert market["days"].index(son_sinyal) + 21 <= 272


def test_oynaklik_elde_tutma_suresine_gore_yilliklandirilir():
    rng = np.random.default_rng(0)
    gunluk = rng.normal(0, 0.02, 252 * 40 + 20)
    ret20 = np.array([np.prod(1 + gunluk[i:i + 20]) - 1 for i in range(0, 252 * 40, 5)])
    ts = pd.DataFrame({"n_al": 1, "port_ret": ret20, "bench_ret": 0.0})
    m = bt._metrics(ts, step_trading_days=5, hold_days=20, span_years=40)
    assert m["ann_vol"] == pytest.approx(0.02 * np.sqrt(252), rel=0.05)


def test_sinyalsiz_donemde_kol_nakitte_kalir():
    ts = pd.DataFrame({"n_al": [1, 0, 1, 0], "port_ret": [0.10, 0.0, 0.10, 0.0], "bench_ret": 0.0})
    # iki kol: biri 1.10*1.10, digeri hep nakit
    m = bt._metrics(ts, step_trading_days=5, hold_days=10, span_years=1)
    assert m["cum_return"] == pytest.approx((1.21 + 1.0) / 2 - 1)


def test_islem_maliyeti_yalniz_degisen_pozisyondan_kesilir():
    assert bt._turnover([], ["A", "B"]) == pytest.approx(1.0)
    assert bt._turnover(["A", "B"], ["A", "B"]) == 0.0
    assert bt._turnover(["A", "B"], ["A", "C"]) == pytest.approx(1.0)
    assert bt._turnover(["A"], []) == pytest.approx(1.0)


def test_maliyet_getiriyi_dusurur(market):
    maliyetsiz = _run(market, rebalance="step5", hold_days=5)["cum"]
    maliyetli = _run(market, rebalance="step5", hold_days=5, cost_bps=100)["cum"]
    # Tek hisse hep tutuluyor: yalniz ilk alim maliyeti odenir.
    assert (1 + maliyetli) / (1 + maliyetsiz) == pytest.approx(0.99)


def test_sharpe_risksiz_faizin_ustundeki_getiriyi_olcer():
    rng = np.random.default_rng(1)
    ts = pd.DataFrame({"n_al": 1, "port_ret": 0.01 + rng.normal(0, .02, 250), "bench_ret": 0.0})
    kw = dict(step_trading_days=5, hold_days=5, span_years=250 / 50.4)
    m0, m1 = bt._metrics(ts, **kw), bt._metrics(ts, risk_free_annual=m_ann(ts, kw), **kw)
    assert m0["sharpe"] > 1 and m1["sharpe"] == pytest.approx(0.0, abs=1e-9)


def m_ann(ts, kw):
    return bt._metrics(ts, **kw)["ann_return"]
