"""RSC puanlamasi: havuz, eksik oran ve kucuk havuz davranisi."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.analytics.rsc_scoring import load_ratio_meta, load_sector_config, score_quarter

RATIOS = "config/ratios.json"
PE = date(2025, 12, 31)
CORE = [n for n, m in load_ratio_meta(RATIOS).items() if m.core_or_val == "CORE"]


def _frame(n, *, tag=lambda i: "ORIGINAL", missing=None):
    """i buyudukce her oranda daha iyi olan n sirket."""
    meta = load_ratio_meta(RATIOS)
    rows = []
    for i in range(n):
        for name in CORE:
            m = meta[name]
            if m.ratio_type == "BAND":
                value = (m.band["low"] + m.band["high"]) / 2 + (n - i)
            else:
                value = float(i) if m.ratio_type == "HIGHER_BETTER" else -float(i)
            na = missing is not None and missing(i, name)
            rows.append((f"T{i:02d}", PE, tag(i), name, None if na else value, na))
    return pd.DataFrame(rows, columns=[
        "ticker", "period_end", "version_tag", "ratio_name", "ratio_value", "is_na"])


def _score(frame):
    _, policies = load_sector_config("config/sectors.json")
    groups = {t: "NONFIN" for t in frame["ticker"].unique()}
    _, summary = score_quarter(frame, RATIOS, sector_group_map=groups, sector_policies=policies)
    return summary.set_index("ticker")


def test_sirkete_ozgu_surum_etiketi_siralamayi_degistirmez():
    ortak = _score(_frame(12))
    ozgun = _score(_frame(12, tag=lambda i: f"DERIVED_{i:04X}"))
    pd.testing.assert_series_equal(ortak["score_mean"], ozgun["score_mean"])
    assert ozgun.loc["T00", "version_tag"] == "DERIVED_0000"
    assert ozgun["score_mean"].is_monotonic_increasing


def test_ayni_donemde_iki_surum_sessizce_karistirilmaz():
    iki = pd.concat([_frame(12), _frame(12, tag=lambda i: "RESTATED")])
    with pytest.raises(ValueError, match="tek surum"):
        _score(iki)


def test_tek_eksik_oran_notu_silmez():
    s = _score(_frame(12, missing=lambda i, n: i == 11 and n == "INTEREST_COVERAGE"))
    assert s["score_mean"].idxmax() == "T11"
    assert s.loc["T11", "score_mean"] > 9.0


def test_eksik_oran_diger_oranlarin_agirlikli_ortalamasidir():
    # T00 CASH_RATIO disinda en kotu; eksik oran ne odul ne ceza olmali.
    tam = _score(_frame(12)).loc["T00", "score_mean"]
    eksik = _score(_frame(12, missing=lambda i, n: i == 0 and n == "ROA")).loc["T00", "score_mean"]
    assert eksik == pytest.approx(tam)


def test_oranlarin_yarisindan_azi_varsa_not_uretilmez():
    kalan = {"ROE", "ROA", "NET_MARGIN"}
    s = _score(_frame(12, missing=lambda i, n: i == 5 and n not in kalan))
    assert pd.isna(s.loc["T05", "score_mean"])
    assert pd.isna(s.loc["T05", "rsc_core_norm"])
    assert s["score_mean"].drop("T05").notna().all()


@pytest.mark.parametrize("n", [1, 4])
def test_cok_kucuk_havuzda_tam_puan_uydurulmaz(n):
    s = _score(_frame(n))
    assert s["score_mean"].isna().all()


def test_grup_buyuklugu_gecerli_degerlerle_sayilir():
    # 8 bankanin yalniz 2'sinde ROE var: 2'lik havuz degil tum evren kullanilir.
    frame = _frame(20)
    groups = {f"T{i:02d}": ("BANK" if i < 8 else "NONFIN") for i in range(20)}
    frame.loc[(frame.ratio_name == "ROE") & frame.ticker.isin([f"T{i:02d}" for i in range(6)]),
              "ratio_value"] = np.nan
    scores, _ = score_quarter(frame, RATIOS, sector_group_map=groups)
    roe = scores[scores.ratio_name == "ROE"].set_index("ticker")["score_1_10"]
    assert roe["T07"] < 3.0


def test_kalite_notu_sektor_icinde_esit_dagilir():
    # Bilesik not siralanir: agirliklarin etkisi dar dagilim yuzunden erimez.
    r = _score(_frame(20))["rsc_core_norm"]
    assert r.min() == pytest.approx(0.025) and r.max() == pytest.approx(0.975)


def test_sutun_agirligi_oran_sayisindan_bagimsizdir():
    """NONFIN: LIQ .12 (4 oran), EFF .10 (4 oran), PROFIT .30 (6 oran)."""
    frame = _frame(12)
    meta = load_ratio_meta(RATIOS)
    kotu = frame.ratio_name.map(lambda n: meta[n].pillar == "PROFIT") & (frame.ticker == "T11")
    frame.loc[kotu, "ratio_value"] = -100.0
    tam = _score(_frame(12)).loc["T11", "score_mean"]
    dusuk = _score(frame).loc["T11", "score_mean"]
    en_kotu = _score(_frame(12)).loc["T00", "score_mean"]
    assert (tam - dusuk) / (tam - en_kotu) == pytest.approx(0.30, abs=1e-6)


@pytest.mark.parametrize("family", ["BANK", "FINANCIAL", "HOLDING", "GYO", "NONFIN"])
def test_iyi_oran_sayisi_sektorler_arasi_ayni_olcektedir(family):
    _, policies = load_sector_config("config/sectors.json")
    frame = _frame(12)
    _, s = score_quarter(frame, RATIOS, sector_policies=policies,
                         sector_group_map={t: family for t in frame.ticker.unique()})
    s = s.set_index("ticker")
    assert s.loc["T11", "good_count_ge8"] == 26
    assert s.loc["T00", "good_count_ge8"] == 0
