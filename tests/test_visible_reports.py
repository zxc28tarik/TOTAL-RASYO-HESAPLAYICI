"""Analiz gununde gorunen tek finansal surum secimi (CSV + resmi KAP)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pandas as pd

from src.analytics.visible_reports import kap_t0_date, select_visible_reports

PE = date(2025, 12, 31)


def _row(tag, t0, *, source="CSV", complete=True, has_ratios=True, seq=0, pe=PE):
    return dict(ticker="X", period_end=pe, version_tag=tag, t0_date=t0, source=source,
                is_complete=complete, version_sequence=seq, has_ratios=has_ratios)


def _pick(*rows, asof=date(2026, 6, 1)):
    return select_visible_reports(pd.DataFrame(rows), asof)["version_tag"].tolist()


def test_donem_basina_tek_ve_en_yeni_surum():
    assert _pick(_row("ORIGINAL", date(2026, 3, 2)), _row("RESTATED", date(2026, 5, 4))) == ["RESTATED"]


def test_gelecekteki_duzeltme_gorunmez():
    assert _pick(_row("ORIGINAL", date(2026, 3, 2)), _row("RESTATED", date(2026, 5, 4)),
                 asof=date(2026, 4, 1)) == ["ORIGINAL"]


def test_tam_kap_verisi_csvden_onceliklidir():
    assert _pick(_row("CSV", date(2026, 3, 3)), _row("KAP", date(2026, 3, 2), source="KAP")) == ["KAP"]


def test_eksik_kap_verisi_csvnin_yerini_almaz():
    assert _pick(_row("CSV", date(2026, 3, 2)),
                 _row("KAP", date(2026, 3, 2), source="KAP", complete=False)) == ["CSV"]


def test_orani_hesaplanmamis_surum_hesaplanmisin_yerini_almaz():
    assert _pick(_row("CSV", date(2026, 3, 2)),
                 _row("KAP", date(2026, 3, 2), source="KAP", has_ratios=False)) == ["CSV"]


def test_t0_olmayan_kayit_gorunmez():
    assert _pick(_row("CSV", None)) == []


def test_kap_t0_istanbul_gununden_sonraki_islem_gunudur():
    days = [date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)]
    # 22:30 UTC = ertesi gun 01:30 Istanbul
    assert kap_t0_date(datetime(2026, 3, 2, 22, 30, tzinfo=timezone.utc), days) == date(2026, 3, 4)
    assert kap_t0_date(datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc), days) == date(2026, 3, 3)
    assert kap_t0_date(datetime(2026, 3, 4, 10, 0, tzinfo=timezone.utc), days) is None
