"""Post-run diagnostics. Neither other markets nor resampled data inform trades."""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations, pairwise
from math import ceil
from random import Random
from statistics import StatisticsError, correlation, median
from typing import Mapping, Sequence

from trading_core.data_contracts import MarketState
from trading_core.evaluation.metrics import compute_max_drawdown_pct, compute_win_rate


def aligned_correlations(series: Mapping[str, Sequence[MarketState]]) -> list[dict]:
    """Pairwise Pearson coefficients on *identical* close-to-close intervals."""
    returns = {
        symbol: {(a.ts, b.ts): b.close / a.close - 1 for a, b in pairwise(rows)} for symbol, rows in series.items()
    }
    result = []
    for left, right in combinations(sorted(returns), 2):
        x, y = returns[left], returns[right]
        intervals = sorted(x.keys() & y.keys())
        value = None
        if len(intervals) >= 3:
            try:
                value = correlation([x[i] for i in intervals], [y[i] for i in intervals])
            except StatisticsError:  # A constant series has no defined correlation.
                pass
        result.append(
            {
                "left": left,
                "right": right,
                "intervals": len(intervals),
                "correlation": value,
                "concentration_flag": None if value is None else value >= 0.75,
            }
        )
    return result


def drawdown_bootstrap(equity: list[float], *, simulations: int, seed: int, limit_pct: float) -> dict:
    """Resample net bar returns, retaining the original out-of-sample horizon."""
    returns = [b / a - 1 for a, b in pairwise(equity)]
    if not any(returns):
        return {"status": "no_equity_variation", "simulations": 0}
    rng = Random(seed)
    drawdowns = []
    for _ in range(simulations):
        path = [1.0]
        for change in rng.choices(returns, k=len(returns)):
            path.append(path[-1] * (1 + change))
        drawdowns.append(compute_max_drawdown_pct(path))
    drawdowns.sort()
    return {
        "status": "ok",
        "simulations": simulations,
        "seed": seed,
        "bars": len(returns),
        "median_max_drawdown_pct": median(drawdowns),
        "p95_max_drawdown_pct": drawdowns[ceil(0.95 * simulations) - 1],
        "limit_pct": limit_pct,
        "limit_hit_rate": sum(d >= limit_pct for d in drawdowns) / simulations,
    }


def attribute_fills(fills: list[dict], strategy_ids: Sequence[str]) -> dict[str, dict]:
    """The simulator liquidates at the end. Aggregate partial sales by original entry."""
    report = {}
    for strategy in strategy_ids:
        rows = [row for row in fills if row["strategy_id"] == strategy]
        pnl_by_trade: dict[str, float] = defaultdict(float)
        for row in rows:
            if row["side"] == "sell":
                pnl_by_trade[row["entry_id"]] += row["realized_pnl"]
        report[strategy] = {
            "trades": len(pnl_by_trade),
            "fills": len(rows),
            "fees": sum(row["fee"] for row in rows),
            "net_pnl": sum(pnl_by_trade.values()),
            "win_rate": compute_win_rate(pnl_by_trade.values()),
        }
    return report
