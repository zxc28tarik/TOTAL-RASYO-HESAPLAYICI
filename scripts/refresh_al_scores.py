from __future__ import annotations

"""Refresh the rebuilt AL score for today, beside the frozen live artifacts.

data/live is pinned by the W1/W2 evidence tests, so a refresh never writes
there. It writes data/paper_portfolio_v1/scores/<date>/, using the same
reconstruction as scripts/build_full_bist_history.py:

* M1, Ek1 and total equity from the live CORE builder on the six KAP bulk
  archives known at the cutoff (download them into
  private/reconstructed_kap_archives first).
* M3, Ek4, Ek9 from the production replays on the captured market files
  (scripts.materialize_current_market_modules writes them to <date>/market).
* The rebuilt equal-weight rank, AL = top 10%.
* P/B = close x nominal capital / PIT equity. Nominal capital is the sealed
  September figure, scaled by any split or bonus issue since.

    python scripts/refresh_al_scores.py 2026-12-22
"""

from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, time as dtime, timezone
import json
from pathlib import Path
import sys
from zipfile import ZipFile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.build_full_bist_history as hist
import scripts.materialize_current_nonfin_valuation as nonfin
import scripts.materialize_experimental_financial_facts as facts_mapper
from src.analytics.rebuilt_total_score import RebuiltScoreConfig, rebuilt_scores

SCORES = ROOT / "data/paper_portfolio_v1/scores"
NOMINAL_BASIS_DATE = "2026-09-01"


def _map_archive(args: tuple[str, frozenset]) -> list[dict]:
    name, tickers = args
    path = hist.ARCHIVES / name
    digest = nonfin._sha(path)
    # The mapper stamps facts with a capture constant from the September audit and
    # rejects any report published after it. Use when this archive was really
    # downloaded; the audit module's own file is left as sealed.
    facts_mapper.CAPTURE = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    out = []
    with ZipFile(path) as bundle:
        for member in bundle.namelist():
            if member.split("_", 1)[0] not in tickers:
                continue
            report = nonfin.parse_kap_bulk_export_report(
                archive_name=name, archive_sha256=digest, member_name=member, raw_html=bundle.read(member))
            out.append(nonfin.map_report((str(path), {
                "member_name": member, "member_sha256": report.member_sha256,
                "archive_name": name, "archive_sha256": digest})))
    print(name, len(out), flush=True)
    return out


def split_factors(tickers: list[str], cutoff: date) -> dict:
    """Cumulative split/bonus ratio per ticker since the sealed nominal basis."""
    import yfinance as yf

    frame = yf.download([f"{t}.IS" for t in tickers], start=NOMINAL_BASIS_DATE, actions=True,
                        auto_adjust=False, progress=False, threads=True, group_by="ticker")
    out = {}
    for t in tickers:
        symbol = f"{t}.IS"
        if symbol not in frame.columns.get_level_values(0) or "Stock Splits" not in frame[symbol]:
            continue
        splits = frame[symbol]["Stock Splits"].dropna()
        splits = splits.loc[(splits > 0) & (splits.index.date <= cutoff)]
        if len(splits):
            out[t] = float(splits.prod())
    return out


def refresh(asof: date) -> dict:
    out = SCORES / asof.isoformat()
    market_dir = out / "market"
    receipt = json.loads((market_dir / "receipt.json").read_text(encoding="utf-8"))
    cutoff = date.fromisoformat(receipt["market_asof_date"])
    prices = pd.read_csv(market_dir / "stock_prices.csv.gz")
    prices["trade_date"] = pd.to_datetime(prices.trade_date).dt.date
    index = pd.read_csv(market_dir / "index_prices.csv.gz")
    index["trade_date"] = pd.to_datetime(index.trade_date).dt.date

    routes = hist.load_routes()
    universe = hist.active(routes, pd.Timestamp(cutoff))
    universe = universe.loc[universe.ticker.isin(set(prices.ticker))]
    tickers = sorted(universe.ticker)
    window = sorted(hist.archives_known_at(cutoff))
    missing = [n for n in window if not (hist.ARCHIVES / n).exists()]
    if missing:
        raise SystemExit(f"missing KAP archives: {missing}")
    with ProcessPoolExecutor(max_workers=4) as pool:
        reports = [r for part in pool.map(_map_archive, [(n, frozenset(tickers)) for n in window]) for r in part]

    analysis = datetime.combine(cutoff, dtime(18, 10), tzinfo=hist.ISTANBUL)
    core = hist.core_at(reports, analysis, tickers, routes)
    frame = hist.market_at(prices, index, universe, cutoff).merge(core, on="ticker", how="left")

    close = prices.loc[prices.trade_date.eq(cutoff)].set_index("ticker").close
    nominal = pd.read_csv(hist.CAPS).set_index("ticker")["quoted_nominal_units_out"].astype(float)
    factors = split_factors(tickers, cutoff)
    nominal = nominal * pd.Series({t: factors.get(t, 1.0) for t in nominal.index})
    frame["cutoff_close"] = frame.ticker.map(close)
    frame["pb"] = frame.cutoff_close * frame.ticker.map(nominal) / frame.equity
    frame["month"] = str(cutoff)[:7]
    frame["M1"], frame["M3"], frame["Ek4"] = frame.m1, frame.alpha_trailing, frame.excess_return_20d
    frame["Ek1"], frame["Ek9"] = frame.good_count, -frame.volatility
    scored = rebuilt_scores(frame, config=RebuiltScoreConfig(modules=list(hist.MODULES)))

    positive = scored.loc[scored.pb > 0]
    scored["pb_sector_median"] = scored.sector_index_code.map(positive.groupby("sector_index_code").pb.median())
    columns = ["ticker", "sector_index_code", "decision", "total_rasyo_100", "m1", "good_count", "alpha_trailing",
               "excess_return_20d", "volatility", "equity", "equity_period_end", "cutoff_close", "pb",
               "pb_sector_median"]
    ranking = scored.loc[scored.total_rasyo_100.notna(), columns].sort_values(
        ["total_rasyo_100", "ticker"], ascending=[False, True])
    ranking_path = out / "ranking.jsonl"
    ranking_path.write_text("".join(
        json.dumps({k: (None if pd.isna(v) else v) for k, v in row.items()}, ensure_ascii=False, sort_keys=True) + "\n"
        for row in ranking.to_dict("records")), encoding="utf-8", newline="\n")
    summary = {
        "cutoff_date": cutoff.isoformat(), "universe": len(tickers), "scored": len(ranking),
        "al": int(ranking.decision.eq("AL").sum()), "with_pb": int(ranking.pb.notna().sum()),
        "latest_equity_period_counts": ranking.equity_period_end.astype(str).value_counts().head(4).to_dict(),
        "splits_applied": factors,
        "archives": {n: nonfin._sha(hist.ARCHIVES / n) for n in window},
        "market_receipt_sha256": nonfin._sha(market_dir / "receipt.json"),
        "ranking_sha256": nonfin._sha(ranking_path),
    }
    (out / "receipt.json").write_text(json.dumps(summary, sort_keys=True, indent=2, default=str) + "\n",
                                      encoding="utf-8", newline="\n")
    return summary


if __name__ == "__main__":
    print(json.dumps(refresh(date.fromisoformat(sys.argv[1])), indent=2, default=str))
