"""TUFE endeksi ve TMS 29 (enflasyon muhasebesi) politikasi.

Endeks ceyrek SONU ayinin degeridir (or. 2025-06-30 -> Haziran 2025). Kaynak
TUIK'tir; depoda deger yoktur, `ingest-cpi` ile yuklenir.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional


class CpiError(ValueError):
    pass


@dataclass(frozen=True)
class InflationPolicy:
    """TMS 29 uygulayan sirket aileleri ve ilk uygulama donemi."""
    families: tuple[str, ...]
    start: date

    @classmethod
    def from_dict(cls, data: Any) -> Optional["InflationPolicy"]:
        if data is None:
            return None
        if not isinstance(data, Mapping) or set(data) != {"families", "start"}:
            raise CpiError("inflation_accounting tam olarak families ve start icermeli")
        families = data["families"]
        if not isinstance(families, list) or not families or not all(
                isinstance(f, str) and f.strip() for f in families):
            raise CpiError("inflation_accounting.families dolu metin listesi olmali")
        return cls(tuple(f.strip().upper() for f in families), date.fromisoformat(data["start"]))

    def applies(self, family: str, period_end: date) -> bool:
        return family.strip().upper() in self.families and period_end >= self.start


def _is_quarter_end(value: date) -> bool:
    return value.month % 3 == 0 and (value + timedelta(days=1)).day == 1


def validate_cpi_rows(rows: Iterable[tuple[Any, Any]]) -> dict[date, float]:
    out: dict[date, float] = {}
    for raw_date, raw_value in rows:
        try:
            period, value = date.fromisoformat(str(raw_date).strip()), float(raw_value)
        except (TypeError, ValueError) as exc:
            raise CpiError(f"gecersiz TUFE satiri: {raw_date!r}, {raw_value!r}") from exc
        if not _is_quarter_end(period):
            raise CpiError(f"{period} ceyrek sonu degil")
        if not math.isfinite(value) or value <= 0:
            raise CpiError(f"{period} TUFE pozitif ve sonlu olmali")
        if period in out:
            raise CpiError(f"{period} iki kez verilmis")
        out[period] = value
    return out


def ingest_cpi_csv(conn: Any, path: str | Path) -> int:
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"period_end", "cpi_index"} <= set(reader.fieldnames or ()):
            raise CpiError("CSV period_end ve cpi_index sutunlarini icermeli")
        rows = validate_cpi_rows((r["period_end"], r["cpi_index"]) for r in reader)
    with conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO core.cpi_index (period_end, cpi_index) VALUES (%s, %s)
                ON CONFLICT (period_end) DO UPDATE SET cpi_index = EXCLUDED.cpi_index
                """, sorted(rows.items()))
    return len(rows)


def load_cpi_index(conn: Any) -> dict[date, float]:
    """Yuklu TUFE; migration 043 uygulanmamissa veya tablo bossa {}."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('core.cpi_index') IS NOT NULL")
        if not cur.fetchone()[0]:
            return {}
        cur.execute("SELECT period_end, cpi_index FROM core.cpi_index")
        return {period: float(value) for period, value in cur.fetchall()}
