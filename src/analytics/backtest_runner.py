from __future__ import annotations

import uuid
from datetime import date
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from src.utils.calendar import get_trading_days, holding_window
from src.analytics.run_daily_pipeline import run_daily_pipeline


def _close(conn, ticker: str, d: date) -> Optional[float]:
    df = pd.read_sql(
        "SELECT COALESCE(adj_close, close) AS px FROM core.prices_daily WHERE ticker=%(t)s AND trade_date=%(d)s",
        conn, params={"t": ticker, "d": d}
    )
    if df.empty:
        return None
    px = df.iloc[0, 0]
    return None if px is None else float(px)


def _idx_close(conn, idx: str, d: date) -> Optional[float]:
    df = pd.read_sql(
        "SELECT close AS px FROM core.index_prices_daily WHERE index_code=%(i)s AND trade_date=%(d)s",
        conn, params={"i": idx, "d": d}
    )
    if df.empty:
        return None
    px = df.iloc[0, 0]
    return None if px is None else float(px)


def _rebalance_dates(trading: List[date], start: date, end: date, mode: str) -> List[date]:
    td = [d for d in trading if start <= d <= end]
    if not td:
        return []
    if mode == "daily":
        return td
    if mode == "step5":
        return td[::5]
    if mode == "step10":
        return td[::10]
    return td[::5]


def _step_trading_days(mode: str) -> int:
    """Rebalance spacing in trading days, used for correct annualisation."""
    return {"daily": 1, "step5": 5, "step10": 10}.get(mode, 5)


def _module_scores_exist(conn, asof: date) -> bool:
    df = pd.read_sql(
        "SELECT 1 FROM analytics.module_scores WHERE asof_date=%(d)s LIMIT 1",
        conn, params={"d": asof}
    )
    return not df.empty


def _get_al_tickers(conn, asof: date) -> List[str]:
    df = pd.read_sql(
        """
        SELECT ticker
        FROM analytics.module_scores
        WHERE asof_date=%(d)s AND horizon_days=63
          AND decision='AL'
          AND (veto_flag IS NULL OR veto_flag=false)
        """,
        conn, params={"d": asof}
    )
    return df["ticker"].astype(str).tolist() if not df.empty else []


def _portfolio_return(conn, tickers: List[str], start: date, end: date) -> Tuple[Optional[float], int]:
    if not tickers:
        return None, 0
    rets = []
    for t in tickers:
        p0 = _close(conn, t, start)
        p1 = _close(conn, t, end)
        if p0 is None or p1 is None or p0 <= 0:
            continue
        rets.append(p1 / p0 - 1.0)
    if not rets:
        return None, 0
    return float(np.mean(np.array(rets, dtype=float))), int(len(rets))


def _bench_return(conn, start: date, end: date, idx: str = "XU100") -> Optional[float]:
    p0 = _idx_close(conn, idx, start)
    p1 = _idx_close(conn, idx, end)
    if p0 is None or p1 is None or p0 <= 0:
        return None
    return float(p1 / p0 - 1.0)


EMPTY_KEYS = {
    "cum_return": None, "ann_return": None, "ann_vol": None, "sharpe": None,
    "max_drawdown": None, "bench_cum_return": None, "info_ratio": None,
    "n_invested": 0, "coverage": None, "periods_per_year": None,
}


MIN_OBS_FOR_RISK = 20  # below this, Sharpe/IR are noise and are reported as None


def _n_tranches(step_trading_days: int, hold_days: int) -> int:
    """Ortusen pencerelerde sermaye bu kadar esit kola bolunur."""
    return max(1, -(-int(hold_days) // int(step_trading_days)))


def _tranche_curve(returns: np.ndarray, n_tranches: int) -> np.ndarray:
    """Toplam sermaye egrisi. i. rebalance yalniz (i mod n) kolunun parasini
    kullanir; ayni para ayni anda birden cok pencerede bilesiklenmez."""
    value = np.ones(n_tranches)
    curve = np.empty(len(returns))
    for i, r in enumerate(returns):
        value[i % n_tranches] *= 1.0 + r
        curve[i] = value.mean()
    return curve


def _turnover(previous: List[str], current: List[str]) -> float:
    """Esit agirlikli portfoyde alinan + satilan tutar / sermaye."""
    w0 = {t: 1.0 / len(previous) for t in previous}
    w1 = {t: 1.0 / len(current) for t in current}
    return float(sum(abs(w1.get(t, 0.0) - w0.get(t, 0.0)) for t in {*w0, *w1}))


def _metrics(
    ts: pd.DataFrame,
    step_trading_days: int = 1,
    span_years: Optional[float] = None,
    hold_days: Optional[int] = None,
    risk_free_annual: float = 0.0,
) -> dict:
    """Performance metrics for the rebalance series.

    - Equity compounds per capital tranche (see _tranche_curve), so overlapping
      holding windows no longer multiply the same capital.
    - Idle periods (n_al == 0) stay in cash inside their tranche; they are
      excluded from volatility. `coverage` reports the invested share.
    - Returns span one full tranche cycle, so volatility and the information
      ratio are annualised with 252 / cycle, not 252 / step.
    - Sharpe is measured over `risk_free_annual` and, like the information
      ratio, suppressed below MIN_OBS_FOR_RISK invested periods.
    """
    df = ts.dropna(subset=["port_ret"])
    if df.empty:
        return dict(EMPTY_KEYS)
    step = max(int(step_trading_days), 1)
    n_tranches = _n_tranches(step, hold_days or step)
    periods_per_year = 252.0 / (step * n_tranches)

    invested = df["n_al"].fillna(0).astype(int) > 0 if "n_al" in df.columns else pd.Series(True, index=df.index)
    n_invested = int(invested.sum())
    coverage = float(n_invested / len(df))
    bench = df["bench_ret"].fillna(0.0).to_numpy(dtype=float)
    bench_cum = float(_tranche_curve(bench, n_tranches)[-1] - 1.0)
    if n_invested == 0:
        return {**EMPTY_KEYS, "bench_cum_return": bench_cum, "coverage": coverage}

    port = df["port_ret"].to_numpy(dtype=float)
    curve = _tranche_curve(port, n_tranches)
    cum_return = float(curve[-1] - 1.0)
    years = float(span_years) if span_years and span_years > 0 else len(df) * step / 252.0
    ann_return = float(curve[-1] ** (1.0 / years) - 1.0)

    mask = invested.to_numpy()
    vol = float(np.std(port[mask], ddof=1)) if n_invested > 1 else 0.0
    ann_vol = float(vol * np.sqrt(periods_per_year))
    enough = n_invested >= MIN_OBS_FOR_RISK
    sharpe = float((ann_return - risk_free_annual) / ann_vol) if enough and ann_vol > 0 else None

    peak = np.maximum.accumulate(np.concatenate([[1.0], curve]))[1:]
    max_dd = float((curve / peak - 1.0).min())

    excess = (port - bench)[mask]
    ex_std = float(np.std(excess, ddof=1)) if n_invested > 1 else 0.0
    info_ratio = float(np.mean(excess) / ex_std * np.sqrt(periods_per_year)) if enough and ex_std > 0 else None
    return {
        "cum_return": cum_return, "ann_return": ann_return, "ann_vol": ann_vol,
        "sharpe": sharpe, "max_drawdown": max_dd, "bench_cum_return": bench_cum,
        "info_ratio": info_ratio, "n_invested": n_invested, "coverage": coverage,
        "periods_per_year": periods_per_year,
    }


def _write_db(conn, run_id: str, start: date, end: date, rebalance: str, hold_days: int, ts: pd.DataFrame, met: dict, turnover_avg: Optional[float] = None) -> None:
    avg_n_al = int(ts["n_al"].mean()) if not ts.empty else 0

    run_row = (
        run_id, start, end, rebalance, int(hold_days),
        int(ts.shape[0]), avg_n_al,
        met["cum_return"], met["ann_return"], met["ann_vol"], met["sharpe"], met["max_drawdown"], met["bench_cum_return"],
        turnover_avg, met["info_ratio"]
    )

    ts_rows = [
        (run_id, r.asof_date, r.hold_end, int(r.n_al), float(r.port_ret), float(r.bench_ret), float(r.port_cum), float(r.bench_cum))
        for r in ts.itertuples(index=False)
    ]

    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO analytics.backtest_runs
                  (run_id, start_date, end_date, rebalance, hold_days, n_rebalances, avg_n_al,
                   cum_return, ann_return, ann_vol, sharpe, max_drawdown, bench_cum_return,
                   turnover_avg, info_ratio)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (run_id) DO NOTHING
                """,
                run_row
            )

            if ts_rows:
                sql = """
                INSERT INTO analytics.backtest_timeseries
                  (run_id, asof_date, hold_end, n_al, port_ret, bench_ret, port_cum, bench_cum)
                VALUES %s
                ON CONFLICT (run_id, asof_date)
                DO UPDATE SET
                  hold_end=EXCLUDED.hold_end,
                  n_al=EXCLUDED.n_al,
                  port_ret=EXCLUDED.port_ret,
                  bench_ret=EXCLUDED.bench_ret,
                  port_cum=EXCLUDED.port_cum,
                  bench_cum=EXCLUDED.bench_cum
                """
                execute_values(cur, sql, ts_rows, page_size=2000)


def run_backtest(
    conn,
    start_date: str,
    end_date: str,
    rebalance: str = "step5",
    hold_days: int = 20,
    ensure_scores: bool = False,
    ratios_json_path: str = "config/ratios.json",
    sectors_json_path: str = "config/sectors.json",
    weights_json_path: str | None = None,
    cost_bps: float = 0.0,
    risk_free_annual: float = 0.0,
) -> str:
    """Sinyal gunu kapanista uretilir, ertesi islem gunu kapanisinda uygulanir.

    cost_bps: alinan ve satilan her tutar uzerinden tek yon maliyet (baz puan).
    risk_free_annual: Sharpe icin yillik risksiz faiz (0.40 = %40).
    """
    if not 0 <= cost_bps < 10_000:
        raise ValueError("cost_bps 0 ile 10000 arasinda olmali")
    trading = get_trading_days(conn)
    start = pd.to_datetime(start_date).date()
    end = pd.to_datetime(end_date).date()

    # Elde tutma penceresi eldeki fiyatlarla tamamlanmayan tarihler kullanilmaz.
    rdates = [d for d in _rebalance_dates(trading, start, end, rebalance)
              if holding_window(d, hold_days, trading) is not None]
    if not rdates:
        raise ValueError("Aralikta tamamlanmis elde tutma penceresi yok.")

    run_id = str(uuid.uuid4())[:8]
    step_td = _step_trading_days(rebalance)
    n_tranches = _n_tranches(step_td, hold_days)
    rows = []
    previous: List[List[str]] = [[] for _ in range(n_tranches)]  # kol basina
    turnovers: List[float] = []

    for i, asof in enumerate(rdates):
        if ensure_scores and (not _module_scores_exist(conn, asof)):
            run_daily_pipeline(
                conn=conn,
                asof_date=str(asof),
                ratios_json_path=ratios_json_path,
                sectors_json_path=sectors_json_path,
                weights_json_path=weights_json_path
            )

        tickers = _get_al_tickers(conn, asof)
        tranche = i % n_tranches
        traded = _turnover(previous[tranche], tickers)
        if previous[tranche]:
            turnovers.append(traded / 2.0)
        previous[tranche] = tickers
        entry, hold_end = holding_window(asof, hold_days, trading)

        pret, n_used = _portfolio_return(conn, tickers, entry, hold_end)
        bret = _bench_return(conn, entry, hold_end)
        pret = (1.0 + (pret or 0.0)) * (1.0 - traded * cost_bps / 10_000.0) - 1.0
        rows.append((asof, hold_end, n_used, pret, 0.0 if bret is None else float(bret)))

    ts = pd.DataFrame(rows, columns=["asof_date", "hold_end", "n_al", "port_ret", "bench_ret"])
    ts["port_cum"] = _tranche_curve(ts["port_ret"].to_numpy(dtype=float), n_tranches)
    ts["bench_cum"] = _tranche_curve(ts["bench_ret"].to_numpy(dtype=float), n_tranches)

    # CSV
    import os
    os.makedirs("outputs", exist_ok=True)
    ts.to_csv(f"outputs/backtest_{run_id}.csv", index=False)

    turnover_avg = float(np.mean(turnovers)) if turnovers else None
    # Gercekte gecen sure: ilk sinyalden son pozisyonun kapanisina.
    span_years = max((rows[-1][1] - rows[0][0]).days / 365.25, 1e-9)
    met = _metrics(ts, step_trading_days=step_td, span_years=span_years,
                   hold_days=hold_days, risk_free_annual=risk_free_annual)
    _write_db(conn, run_id, start, end, rebalance, hold_days, ts, met, turnover_avg=turnover_avg)

    if met["coverage"] is not None and met["coverage"] < 0.99:
        print(f"[uyari] Donemlerin %{(1-met['coverage'])*100:.0f}'inde AL sinyali yok; "
              f"risk metrikleri sadece yatirim yapilan {met['n_invested']} donem uzerinden hesaplandi.")
    if met["n_invested"] and met["n_invested"] < MIN_OBS_FOR_RISK:
        print(f"[uyari] Sadece {met['n_invested']} yatirimli donem var (<{MIN_OBS_FOR_RISK}); "
              f"Sharpe ve bilgi orani guvenilir olmadigi icin bos birakildi.")
    if cost_bps == 0:
        print("[uyari] Islem maliyeti sifir alindi; gercekci okuma icin --cost-bps verin.")
    if risk_free_annual == 0:
        print("[uyari] Risksiz faiz sifir alindi; Sharpe TL faizini icermez (--risk-free).")
    return run_id