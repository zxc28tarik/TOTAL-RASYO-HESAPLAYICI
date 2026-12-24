-- Ceyrek sonu TUFE endeksi: TTM toplamlari, reel buyume ve TMS 29 kumulatif
-- rakamlarinin ceyrege ayristirilmasi icin. Degerler TUIK'ten elle yuklenir.
CREATE TABLE IF NOT EXISTS core.cpi_index (
  period_end DATE PRIMARY KEY
    CHECK (period_end = (date_trunc('quarter', period_end) + INTERVAL '3 months - 1 day')::date),
  cpi_index NUMERIC NOT NULL CHECK (cpi_index > 0 AND cpi_index <> 'NaN'::numeric)
);
