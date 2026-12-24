"""config/ratios.json formullerinin isaret ve payda sinirlari."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from src.analytics.ratios_calc import _shift_quarter_end, compute_ratios_for_ticker, load_ratio_specs

SPECS = load_ratio_specs("config/ratios.json")
PE = date(2025, 12, 31)
BASE = dict(
    revenue=1000.0, cogs=700.0, gross_profit=300.0, ebit=150.0, net_income=80.0,
    interest_exp=20.0, total_assets=5000.0, total_equity=2500.0, current_assets=1500.0,
    current_liabilities=800.0, cash_and_eq=300.0, st_investments=50.0, receivables=400.0,
    inventory=300.0, debt_st=300.0, debt_lt=500.0, cfo=120.0, capex=-40.0,
    shares_out=100.0, shares_diluted=100.0,
)


def _ratios(cpi=None, quarters=None, **override):
    rows = [dict(ticker="X", period_end=_shift_quarter_end(PE, -q), version_tag="ORIGINAL",
                 report_date=None, t0_date=None, **{**BASE, **override}) for q in range(8)]
    for q, change in (quarters or {}).items():
        rows[q].update(change)
    out = compute_ratios_for_ticker("X", pd.DataFrame(rows), SPECS, {}, cpi=cpi)
    return out[out.period_end == PE].set_index("ratio_name")["ratio_value"]


def test_zararda_nakit_kar_orani_tanimsizdir():
    assert pd.isna(_ratios(net_income=-10.0, cfo=-100.0)["CFO_TO_NET_INCOME"])
    assert pd.isna(_ratios(net_income=-10.0, cfo=100.0)["CFO_TO_NET_INCOME"])
    assert _ratios()["CFO_TO_NET_INCOME"] == pytest.approx(1.5)


def test_finansal_borc_nakit_dongusunu_iyilestirmez():
    az, cok = _ratios(debt_st=300.0), _ratios(debt_st=900.0)
    assert cok["CCC_DAYS_PROXY"] == pytest.approx(az["CCC_DAYS_PROXY"])
    assert az["CCC_DAYS_PROXY"] == pytest.approx(az["DSO_DAYS"] + az["DIO_DAYS"])


@pytest.mark.parametrize("name", ["DEBT_TO_EQUITY", "DEBT_TO_CAPITAL"])
@pytest.mark.parametrize("equity", [0.0, -500.0, -3000.0])
def test_ozkaynagi_erimis_borclu_sirket_en_kaldiracli_gorunur(name, equity):
    # Cok borclu ama ozkaynagi pozitif sirketten daha kotu olmali.
    saglikli = _ratios(total_equity=300.0, debt_lt=3000.0)[name]
    assert _ratios(total_equity=equity)[name] > saglikli


@pytest.mark.parametrize("name", ["DEBT_TO_EQUITY", "DEBT_TO_CAPITAL"])
def test_ozkaynagi_negatif_borcsuz_sirket_odullendirilmez(name):
    assert pd.isna(_ratios(total_equity=-500.0, debt_st=0.0, debt_lt=0.0)[name])


def test_normal_kaldirac_formulu_degismez():
    r = _ratios()
    assert r["DEBT_TO_EQUITY"] == pytest.approx(800 / 2500)
    assert r["DEBT_TO_CAPITAL"] == pytest.approx(800 / 3300)
    assert _ratios(total_assets=None)["DEBT_TO_EQUITY"] == pytest.approx(800 / 2500)


def test_marj_ve_getiri_oranlari_12_ayliktir():
    # Son ceyrek mevsimsel olarak cok guclu; oran dort ceyregi kapsamali.
    r = _ratios(quarters={0: dict(net_income=400.0, revenue=2000.0)})
    assert r["NET_MARGIN"] == pytest.approx((400 + 3 * 80) / (2000 + 3 * 1000))
    assert r["ROE"] == pytest.approx((400 + 3 * 80) / 2500)
    assert r["DSO_DAYS"] == pytest.approx(400 / 5000 * 365)


CPI = {_shift_quarter_end(PE, -q): 100.0 * 1.08 ** (7 - q) for q in range(8)}


def test_buyume_reel_hesaplanir():
    # Ciro nominalde yillik %36 artti; enflasyon da ayni: reel buyume sifir.
    nominal = {q: dict(revenue=1000.0 * 1.08 ** -q) for q in range(8)}
    assert _ratios(quarters=nominal)["REVENUE_YOY_GROWTH"] == pytest.approx(1.08 ** 4 - 1)
    assert _ratios(cpi=CPI, quarters=nominal)["REVENUE_YOY_GROWTH"] == pytest.approx(0.0, abs=1e-9)


def test_12_aylik_toplam_ayni_satin_alma_gucundedir():
    r = _ratios(cpi=CPI)
    beklenen = sum(80.0 * 1.08 ** q for q in range(4)) / ((2500 + 2500 * 1.08) / 2)
    assert r["ROE"] == pytest.approx(beklenen)


def test_tufe_yuklu_ama_ceyrek_eksikse_oran_uydurulmaz():
    eksik = {k: v for k, v in CPI.items() if k != _shift_quarter_end(PE, -2)}
    assert pd.isna(_ratios(cpi=eksik)["ROE"])
