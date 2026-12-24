from __future__ import annotations

import json
import os
import uuid
from datetime import date
from itertools import combinations
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.analytics.total_rasyo_score import DEFAULT_WEIGHTS
from src.utils.calendar import get_trading_days, holding_window

MODULES = ["m2", "m1", "m3", "ek4", "ek1", "ek9"]
MODULE_KEYS = {"m2": "M2", "m1": "M1", "m3": "M3", "ek4": "Ek4", "ek1": "Ek1", "ek9": "Ek9"}


def _weight_grid(step: float = 0.10, min_m2: float = 0.15) -> np.ndarray:
    """All weight combinations on the 6-module simplex with the given step.

    min_m2 keeps the search inside the project's design philosophy (M2 is the
    main axis); set it to 0.0 to search the full simplex.
    """
    k = int(round(1.0 / step))
    combos: List[Tuple[float, ...]] = []
    # Stars and bars over 6 dimensions summing to k.
    for bars in combinations(range(k + 5), 5):
        parts = []
        prev = -1
        for b in bars:
            parts.append(b - prev - 1)
            prev = b
        parts.append(k + 5 - prev - 1)
        w = tuple(p / k for p in parts)
        if w[0] + 1e-9 >= min_m2:
            combos.append(w)
    return np.array(combos, dtype=float)


def _rank_along_axis0(a: np.ndarray) -> np.ndarray:
    order = np.argsort(a, axis=0, kind="stable")
    ranks = np.empty_like(order, dtype=float)
    n = a.shape[0]
    idx = np.arange(n, dtype=float)
    for j in range(a.shape[1]):
        ranks[order[:, j], j] = idx
    return ranks


def _spearman_vs_target(comp: np.ndarray, target_rank: np.ndarray) -> np.ndarray:
    """Spearman correlation of each composite column against the target ranks."""
    cr = _rank_along_axis0(comp)
    cr = cr - cr.mean(axis=0, keepdims=True)
    t = target_rank - target_rank.mean()
    denom = np.sqrt((cr ** 2).sum(axis=0)) * np.sqrt((t ** 2).sum())
    with np.errstate(divide="ignore", invalid="ignore"):
        ic = (cr * t[:, None]).sum(axis=0) / denom
    return np.where(np.isfinite(ic), ic, np.nan)


def _forward_excess_returns(
    conn,
    asof_dates: List[date],
    hold_days: int,
    trading: List[date],
    bench_index: str = "XU100",
) -> Dict[date, pd.Series]:
    """ticker -> forward excess return (stock - benchmark) for each asof date."""
    # Sinyal kapanista olusur; getiri ertesi islem gunu girisinden olculur.
    windows = {d: w for d in asof_dates if (w := holding_window(d, hold_days, trading))}
    needed = sorted({day for w in windows.values() for day in w})
    if not needed:
        return {}

    px = pd.read_sql(
        """
        SELECT ticker, trade_date, COALESCE(adj_close, close) AS px
        FROM core.prices_daily
        WHERE trade_date = ANY(%(d)s)
        """,
        conn,
        params={"d": needed},
    )
    if px.empty:
        return {}
    px["trade_date"] = pd.to_datetime(px["trade_date"]).dt.date
    piv = px.pivot_table(index="trade_date", columns="ticker", values="px", aggfunc="last")

    bx = pd.read_sql(
        """
        SELECT trade_date, close AS px
        FROM core.index_prices_daily
        WHERE index_code=%(i)s AND trade_date = ANY(%(d)s)
        """,
        conn,
        params={"i": bench_index, "d": needed},
    )
    bmap = {}
    if not bx.empty:
        bx["trade_date"] = pd.to_datetime(bx["trade_date"]).dt.date
        bmap = dict(zip(bx["trade_date"], pd.to_numeric(bx["px"], errors="coerce")))

    out: Dict[date, pd.Series] = {}
    for d, (s, e) in windows.items():
        if s not in piv.index or e not in piv.index:
            continue
        p0 = piv.loc[s]
        p1 = piv.loc[e]
        ret = (p1 / p0 - 1.0).replace([np.inf, -np.inf], np.nan)
        b0, b1 = bmap.get(s), bmap.get(e)
        bench_ret = (float(b1) / float(b0) - 1.0) if b0 and b1 and float(b0) > 0 else 0.0
        out[d] = (ret - bench_ret).dropna()
    return out


def split_dates(
    dates: List[date], *, holdout: float, embargo_dates: int,
) -> Tuple[List[date], List[date]]:
    """Zaman sirali egitim / sinama ayrimi. Aradaki `embargo_dates` tarih atilir;
    yoksa egitimin son getirileri sinama donemine tasar."""
    n_test = int(round(len(dates) * holdout))
    if n_test == 0:
        return list(dates), []
    cut = len(dates) - n_test
    return list(dates[:max(cut - embargo_dates, 0)]), list(dates[cut:])


def _summary(values: np.ndarray, overlap: int) -> dict:
    """Ortalama ve ortusen pencerelere gore duzeltilmis t degeri."""
    v = values[np.isfinite(values)]
    if v.size == 0:
        return {"mean": None, "t_stat": None, "n_dates": 0}
    sd = float(np.std(v, ddof=1)) if v.size > 1 else 0.0
    t = float(v.mean() / sd * np.sqrt(v.size / overlap)) if sd > 0 else None
    return {"mean": float(v.mean()), "t_stat": t, "n_dates": int(v.size)}


def optimize_weights(
    conn,
    start_date: str,
    end_date: str,
    hold_days: int = 20,
    step: float = 0.10,
    objective: str = "ic",
    min_m2: float = 0.15,
    top_quantile: float = 0.20,
    min_tickers: int = 10,
    out_dir: str = "outputs",
    holdout: float = 0.30,
) -> dict:
    """Grid-search module weights against realised forward excess returns.

    Uses the analytics.module_scores history in [start_date, end_date]:
      - objective "ic": average Spearman rank-IC between the composite score
        and the forward `hold_days`-day excess return over XU100.
      - objective "topq": average forward excess return of the top quantile
        of the composite score.

    Weights are chosen on the first part of the history only. The last `holdout`
    share is used once, to compare the chosen weights with the current defaults;
    `accept` is true only if the chosen weights beat them there with t > 2.

    Writes a full result CSV plus a weights JSON compatible with --weights.
    Overfitting warning: with few rebalance dates the best combo is noise;
    prefer wide date ranges and read the per-module ICs first.
    """
    if not 0.0 <= holdout < 1.0:
        raise ValueError("holdout [0, 1) araliginda olmali")
    start = pd.to_datetime(start_date).date()
    end = pd.to_datetime(end_date).date()

    ms = pd.read_sql(
        """
        SELECT ticker, asof_date, m1, m2, m3, ek1, ek4, ek9
        FROM analytics.module_scores
        WHERE asof_date >= %(s)s AND asof_date <= %(e)s AND horizon_days=63
        """,
        conn,
        params={"s": start, "e": end},
    )
    if ms.empty:
        raise ValueError("No module_scores rows in the given range. Run run-daily/backtest first.")
    ms["asof_date"] = pd.to_datetime(ms["asof_date"]).dt.date
    for c in MODULES:
        ms[c] = pd.to_numeric(ms[c], errors="coerce")

    trading = get_trading_days(conn)
    asof_dates = sorted(ms["asof_date"].unique().tolist())
    fwd = _forward_excess_returns(conn, asof_dates, hold_days, trading)

    grid = _weight_grid(step=step, min_m2=min_m2)  # (K, 6) in MODULES order
    default = np.array([[DEFAULT_WEIGHTS[MODULE_KEYS[m]] for m in MODULES]])
    # Son 1 + 6 kolon: mevcut agirliklar ve tek tek moduller.
    W = np.vstack([grid, default, np.eye(len(MODULES))])
    K = grid.shape[0]

    per_date: Dict[date, np.ndarray] = {}
    for d in asof_dates:
        f = fwd.get(d)
        if f is None or f.empty:
            continue
        g = ms[ms["asof_date"] == d].dropna(subset=MODULES)
        g = g[g["ticker"].isin(f.index)]
        if g.shape[0] < min_tickers:
            continue
        M = g[MODULES].to_numpy(dtype=float)          # (N, 6)
        y = f.reindex(g["ticker"]).to_numpy(dtype=float)
        target_rank = pd.Series(y).rank(method="average").to_numpy(dtype=float)
        comp = M @ W.T
        ic = _spearman_vs_target(comp, target_rank)
        if objective == "topq":
            q = max(int(np.ceil(M.shape[0] * top_quantile)), 1)
            order = np.argsort(-comp, axis=0, kind="stable")[:q, :]
            vals = y[order].mean(axis=0)
            vals[K + 1:] = ic[K + 1:]                  # modul raporu her zaman IC
        else:
            vals = ic
        per_date[d] = vals

    dates = sorted(per_date)
    position = {d: i for i, d in enumerate(trading)}
    gaps = [position[b] - position[a] for a, b in zip(dates, dates[1:])
            if a in position and b in position]
    spacing = max(min(gaps, default=1), 1)
    overlap = max(1, -(-hold_days // spacing))
    train, test = split_dates(
        dates, holdout=holdout, embargo_dates=-(-(hold_days + 1) // spacing))
    if not train:
        raise ValueError("No usable dates (need module scores + forward prices before the holdout).")

    train_vals = np.vstack([per_date[d] for d in train])
    counts = np.isfinite(train_vals).sum(axis=0)
    obj_mean = np.where(counts > 0, np.nansum(train_vals, axis=0) / np.maximum(counts, 1), np.nan)
    used_dates = len(train)

    res = pd.DataFrame(grid, columns=MODULES)
    res["objective_mean"] = obj_mean[:K]
    res["n_dates"] = counts[:K].astype(int)
    res = res.sort_values("objective_mean", ascending=False)
    best_column = int(res.index[0])
    res = res.reset_index(drop=True)
    module_ic_map = {
        MODULE_KEYS[m]: (None if not np.isfinite(v) else float(v))
        for m, v in zip(MODULES, obj_mean[K + 1:])}

    validation = None
    if test:
        test_vals = np.vstack([per_date[d] for d in test])
        chosen, current = test_vals[:, best_column], test_vals[:, K]
        gain = _summary(chosen - current, overlap)
        validation = {
            "start": str(test[0]), "end": str(test[-1]),
            "chosen": _summary(chosen, overlap), "current_default": _summary(current, overlap),
            "gain": gain,
            "accept": bool(gain["t_stat"] is not None and gain["t_stat"] > 2.0),
        }

    run_id = str(uuid.uuid4())[:8]
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, f"weight_opt_{run_id}.csv")
    res.to_csv(csv_path, index=False)

    best = res.iloc[0]
    best_weights = {MODULE_KEYS[m]: float(best[m]) for m in MODULES}
    json_path = os.path.join(out_dir, f"weights_optimized_{run_id}.json")
    with open(json_path, "w", encoding="utf-8") as fjson:
        json.dump({
            "meta": {
                "source": "optimize-weights",
                "run_id": run_id,
                "start": str(start), "end": str(end),
                "hold_days": int(hold_days), "step": float(step),
                "objective": objective, "n_dates_used": int(used_dates),
                "objective_mean_best": None if not np.isfinite(best["objective_mean"]) else float(best["objective_mean"]),
                "module_ic": module_ic_map,
                "holdout": validation,
            },
            "base_weights": best_weights,
        }, fjson, ensure_ascii=False, indent=2)

    return {
        "run_id": run_id,
        "best_weights": best_weights,
        "objective_mean_best": None if not np.isfinite(best["objective_mean"]) else float(best["objective_mean"]),
        "module_ic": module_ic_map,
        "holdout": validation,
        "n_dates_used": int(used_dates),
        "n_combos": int(K),
        "csv_path": csv_path,
        "json_path": json_path,
    }
