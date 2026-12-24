"""Total Rasyo V2 model kurallari: tek kavram = tek modul, eksik veri = karar yok."""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

import src.analytics.m2_period as mp
import src.analytics.run_daily_pipeline as rd
from src.analytics.cross_section import cross_sectional_score
from src.analytics.m2_period import reprice_val_ratios
from src.analytics.period_trend import _trend_score
from src.analytics.total_rasyo_score import DEFAULT_WEIGHTS, compute_total_rasyo, total_rasyo_decision
from src.analytics.weight_optimizer import split_dates

ONES = {k: 1.0 for k in DEFAULT_WEIGHTS}


def test_agirliklar():
    assert DEFAULT_WEIGHTS == {
        "M2": 0.35, "M1": 0.30, "M3": 0.10, "Ek4": 0.15, "Ek1": 0.0, "Ek9": 0.10}


def test_config_ile_kod_agirligi_aynidir():
    assert rd._load_weights("config/weights.json") == DEFAULT_WEIGHTS == rd._load_weights(None)


@pytest.mark.parametrize("score,karar", [
    (0.62, "AL"), (0.6199, "IZLE"), (0.52, "IZLE"), (0.5199, "UZAK")])
def test_karar_esikleri(score, karar):
    assert total_rasyo_decision(score) == karar


def test_veto_kalite_notuna_baglidir_ve_vetolu_hisse_al_olmaz():
    assert compute_total_rasyo({**ONES, "M1": 0.25}, good_count_ge8=0)["veto_flag"] is False
    vetolu = compute_total_rasyo({**ONES, "M1": 0.2499}, good_count_ge8=26)
    assert vetolu["veto_flag"] is True and vetolu["decision"] != "AL"
    assert vetolu["final_score"] == pytest.approx(vetolu["base_score"] * 0.60)


def test_m1_seviye_agirlikli_ve_ceyreklik_gurultuye_kapali():
    a = _trend_score(0.8, 0.8, change1q=-1.0, change4q=0.0, slope8=0.0)
    b = _trend_score(0.8, 0.8, change1q=+1.0, change4q=0.0, slope8=0.0)
    assert a == b == pytest.approx(0.75 * 0.8 + 0.25 * 0.5)
    assert _trend_score(None, None, None, None, None) is None


def test_kesitsel_puan_yuzdeliktir_kucuk_evrende_yedege_duser():
    s = pd.Series(range(40), dtype=float)
    p = cross_sectional_score(s, fallback=lambda x: x * 0)
    assert p.iloc[0] == pytest.approx(0.0125) and p.iloc[-1] == pytest.approx(0.9875)
    assert (cross_sectional_score(s.head(5), fallback=lambda x: x * 0) == 0).all()


def test_carpanlar_guncel_fiyata_tasinir():
    v = pd.DataFrame([{"ticker": "X", "PE_TTM": 10.0, "PB": 2.0, "PS_TTM": 1.0,
                       "EV_EBIT_TTM": 8.0, "EV_PROXY": 1500.0, "MARKET_CAP_PROXY": 1000.0,
                       "price_ratio": 1.5}])
    r = reprice_val_ratios(v).iloc[0]
    assert (r.PE_TTM, r.PB, r.PS_TTM) == (15.0, 3.0, 1.5)
    assert r.EV_EBIT_TTM == pytest.approx(8.0 * 2000 / 1500)


def _m2(ret, *, market, cheap=0.7):
    p0 = [100 * 1.1 ** i for i in range(8)]
    bands = pd.DataFrame([dict(
        ticker="X", period_end=date(2024, 3, 31) + timedelta(91 * i),
        t0_date=date(2024, 5, 10) + timedelta(91 * i), p0=p,
        p_exp_low=p * .8, p_exp_mid=p, p_exp_high=p * 1.2,
        total_ratio_score=5.5, rsc_core_norm=0.5) for i, p in enumerate(p0)])
    return mp.build_m2_rows(
        bands, asof=date(2026, 3, 1), px_map={"X": p0[-1] * (1 + ret)},
        market_growth=lambda t0: 1 + market, trend_map={}, alpha_map={},
        val_map={} if cheap is None else {"X": cheap}).iloc[0]


def test_yedek_m2_yalniz_ucuzluktur():
    assert _m2(-0.3, market=0.0).m2_final == _m2(+0.3, market=0.0).m2_final == pytest.approx(0.7)


def test_degerleme_yoksa_m2_uydurulmaz():
    assert pd.isna(_m2(0.0, market=0.0, cheap=None).m2_final)


def test_band_konumu_piyasayla_birlikte_hareketi_ucuzluk_saymaz():
    a, b = _m2(-0.3, market=-0.3), _m2(0.3, market=0.3)
    assert a.price_pos_current_band == b.price_pos_current_band
    assert a.price_to_band_mid_latest == pytest.approx(1.0)
    assert _m2(-0.3, market=0.0).price_pos_current_band == "BELOW_LOW"


def test_eksik_modulde_karar_uretilmez():
    row = pd.Series(dict(m1=.9, m2=np.nan, m3=.9, ek1=.9, ek4=.9, ek9=.9, good_count_ge8=20))
    out = rd.score_module_row(row, DEFAULT_WEIGHTS)
    assert out["final_score"] is None and out["decision"] is None and out["veto_flag"] is None
    tam = rd.score_module_row(row.fillna(.9), DEFAULT_WEIGHTS)
    assert tam["decision"] == "AL"


def test_momentum_son_ayi_disarida_birakir(monkeypatch):
    days = [d.date() for d in pd.bdate_range("2024-01-01", periods=300)]
    rng = np.random.default_rng(0)
    rows = []
    for k in range(25):
        px = 10 * np.cumprod(1 + rng.normal(0, 0.01, 300))
        if k == 0:
            px = 10 * np.cumprod(1 + rng.normal(0.004, 0.01, 300))
            px[-20:] *= 0.7  # son ay cokus: 12-1 momentumu degistirmez
        rows += [dict(ticker=f"T{k:02d}", trade_date=d, px=p) for d, p in zip(days, px)]
    rows += [dict(ticker="YENI", trade_date=d, px=5.0 + i) for i, d in enumerate(days[-60:])]
    monkeypatch.setattr(rd.pd, "read_sql", lambda *a, **k: pd.DataFrame(rows))
    out = rd._compute_ek4_momentum(None, days[-1]).set_index("ticker")["ek4"]
    assert out.idxmax() == "T00"
    assert "YENI" not in out.index


def test_agirlik_secimi_ve_sinama_donemleri_ortusmez():
    d = [date(2024, 1, 1) + timedelta(7 * i) for i in range(100)]
    egitim, sinama = split_dates(d, holdout=0.3, embargo_dates=4)
    assert len(sinama) == 30 and max(egitim) < min(sinama)
    assert d.index(min(sinama)) - d.index(max(egitim)) == 5
