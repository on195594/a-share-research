#!/usr/bin/env python3
"""Rebuild a_share_research/base_rates.json: what profits did after a year like this one.

Entry is the last session up to 25 December of each year, exit the last session up to 30 April two calendar years after
the next one, the same span a report values. Trailing profit is total_mv / pe_ttm, so companies delisted later are
included while they traded; a loss or a blank multiple at exit counts as losing the whole profit.

    uv run python scripts/base_rates.py --cache DIR [--write]
"""
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from a_share_research import base_rates, market

ENTRY_YEARS = range(2012, 2024)
MIN_CAP = 1e6  # 万元, i.e. 100亿元: the size of company this system researches
EDGES = (-1.0, -0.3, 0.0, 0.15, 0.3, 0.6, 1.5, None)


def sessions() -> list[str]:
    calendar = market.retrying_query(market.client(), "trade_cal", exchange="SSE", start_date="20101201",
                                     end_date=f"{max(ENTRY_YEARS) + 3}0430", is_open="1", fields="cal_date")
    return sorted(calendar["cal_date"].astype(str))


def snapshot(cache: Path, day: str) -> pd.DataFrame:
    path = cache / f"{day}.pkl"
    if not path.exists():  # Pickle is safe here: only this script writes the private cache.
        market.retrying_query(market.client(), "daily_basic", trade_date=day,
                              fields="ts_code,close,pe_ttm,total_mv,total_share").to_pickle(path)
    frame = pd.read_pickle(path).drop_duplicates("ts_code").set_index("ts_code")
    profit = frame["total_mv"] / frame["pe_ttm"].where(frame["pe_ttm"] > 0)
    return frame.assign(profit=profit)


def panel(cache: Path) -> pd.DataFrame:
    days = sessions()

    def last(day: str) -> str:
        return max(d for d in days if d <= day)

    rows = []
    for year in ENTRY_YEARS:
        entry, before, after = (snapshot(cache, last(day)) for day in (f"{year}1225", f"{year - 1}1225", f"{year + 3}0430"))
        entry = entry[(entry["total_mv"] >= MIN_CAP) & entry["profit"].notna()]
        quoted = entry.index.intersection(after.index)
        rows.append(pd.DataFrame({
            "growth": entry["profit"] / before["profit"].reindex(entry.index) - 1,
            "change": after["profit"].reindex(quoted).fillna(0) / entry["profit"].loc[quoted] - 1}).dropna())
    return pd.concat(rows)


def table(rows: pd.DataFrame) -> dict:
    buckets = []
    for low, high in zip(EDGES, EDGES[1:]):
        part = rows[(rows["growth"] > low) & (rows["growth"] <= (high if high is not None else float("inf")))]["change"]
        buckets.append({"above": low, "to": high, "n": len(part)}
                       | {f"p{p}": round(float(part.quantile(p / 100)) * 100, 1) for p in base_rates.PERCENTILES})
    return {"entry_years": [min(ENTRY_YEARS), max(ENTRY_YEARS)], "min_cap_yi": int(MIN_CAP / 1e4), "buckets": buckets}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache", type=Path, required=True, help="private directory for the market snapshots")
    parser.add_argument("--write", action="store_true", help="replace the table shipped with the app")
    args = parser.parse_args()
    text = json.dumps(table(panel(args.cache)), ensure_ascii=False, indent=1) + "\n"
    print(text)
    if args.write:
        base_rates.TABLE.write_text(text, encoding="utf-8")
