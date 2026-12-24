"""TMS 29: kumulatif rakamlar farkli satin alma gucundeyken ceyrege ayristirma."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from src.ingest import company_fact_materializer as cm
from src.ingest.cpi import InflationPolicy, validate_cpi_rows

POLICY = InflationPolicy(families=("NONFIN",), start=date(2023, 12, 31))
CPI = {date(2025, 6, 30): 100.0, date(2025, 9, 30): 108.0}


class Fact:
    """_quarter_flow_value'nun okudugu alanlar."""
    def __init__(self, end, value, start=date(2025, 1, 1), family="NONFIN"):
        self.period_end, self.value, self.period_start = end, Decimal(value), start
        self.nature, self.canonical_field, self.sector_family = "YTD", "REVENUE", family
        self.disclosure_id = self.lineage_sha256 = "x"
        self.published_at = datetime(2025, 11, 1, tzinfo=timezone.utc)
        self.version_sequence = 0
        self.version_tag = "O"


def _q3(family="NONFIN", cpi=CPI, policy=POLICY, end=date(2025, 9, 30), prior=date(2025, 6, 30)):
    start = date(end.year, 1, 1)
    now, prev = Fact(end, "160", start, family), Fact(prior, "100", start, family)
    return cm._quarter_flow_value(
        now, candidates_by_field_period={("REVENUE", prior): [prev]}, cpi=cpi, policy=policy)


def test_onceki_kumulatif_rakam_donem_sonu_gucune_tasinir():
    value, _, reason = _q3()
    assert float(value) == pytest.approx(52.0)
    assert reason == "YTD_DIFFERENCE_CPI"


def test_enflasyon_muhasebesi_uygulamayan_sirkette_nominal_fark():
    value, _, reason = _q3(family="FINANCIAL")
    assert float(value) == 60.0 and reason == "YTD_DIFFERENCE"


def test_tufe_yoksa_ceyrek_uydurulmaz():
    assert _q3(cpi={})[0] is None
    assert _q3(cpi={})[2] == "CPI_MISSING"


def test_ilk_uygulama_yilinda_farkli_esaslar_cikarilmaz():
    r = _q3(end=date(2023, 12, 31), prior=date(2023, 9, 30))
    assert r[0] is None and r[2] == "YTD_BASIS_CHANGE"


def test_politika_yoksa_eski_davranis():
    assert float(_q3(policy=None, cpi=None)[0]) == 60.0


@pytest.mark.parametrize("rows", [
    [("2025-06-15", 100.0)], [("2025-06-30", 0.0)], [("2025-06-30", float("nan"))],
    [("2025-06-30", 100.0), ("2025-06-30", 101.0)]])
def test_gecersiz_tufe_reddedilir(rows):
    with pytest.raises(ValueError):
        validate_cpi_rows(rows)


def test_gecerli_tufe():
    assert validate_cpi_rows([("2025-06-30", "3132.17")]) == {date(2025, 6, 30): 3132.17}


def test_canli_tufe_yukleme_guncelleme_ve_okuma(tmp_path):
    import os
    psycopg2 = pytest.importorskip("psycopg2")
    dsn = os.environ.get("TOTAL_RASYO_TEST_DSN")
    if not dsn:
        pytest.skip("TOTAL_RASYO_TEST_DSN tanimli degil")
    from src.ingest.cpi import ingest_cpi_csv, load_cpi_index
    path = tmp_path / "cpi.csv"
    conn = psycopg2.connect(dsn)
    try:
        for value in (100.0, 101.5):  # ikinci yukleme gunceller
            path.write_text(f"period_end,cpi_index\n1999-06-30,{value}\n", encoding="utf-8")
            assert ingest_cpi_csv(conn, path) == 1
            assert load_cpi_index(conn)[date(1999, 6, 30)] == value
    finally:
        with conn, conn.cursor() as cur:
            cur.execute("DELETE FROM core.cpi_index WHERE period_end='1999-06-30'")
        conn.close()
