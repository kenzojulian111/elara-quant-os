import csv
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.run_quant_backtest import main
from trading_core.data_contracts import MarketState
from trading_core.evaluation.backtest_metrics import aligned_correlations, attribute_fills, drawdown_bootstrap
from trading_core.evaluation.quant_backtest import BacktestConfig, _features, position_units, walk_forward


def bar(i, price=None):
    ts = datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)
    close = 100 + 0.2 * i + 1.4 * math.sin(i) if price is None else price
    return MarketState(ts, "BTC/USDT", close - 0.1, close + 0.5, close - 0.5, close, 200)


class BacktestTests(unittest.TestCase):
    def setUp(self):
        self.config = BacktestConfig(train_bars=40, test_bars=20, simulations=30)
        self.bars = [bar(i) for i in range(107)]

    def test_oos_windows_are_disjoint_and_cover_tail(self):
        report = walk_forward(self.bars, self.config)
        folds = report["folds"]
        self.assertEqual([f["test_bars"] for f in folds], [20, 20, 20, 7])
        for i, f in enumerate(folds):
            self.assertEqual(f["train_start"], bar(i * 20).ts.isoformat())
            self.assertEqual(f["train_end"], bar(i * 20 + 39).ts.isoformat())
            self.assertEqual(f["test_start"], bar(i * 20 + 40).ts.isoformat())
            score = f["training"][str(f["regime_lookback"])]["score"]
            self.assertEqual(score, max(m["score"] for m in f["training"].values()))
        self.assertEqual(folds[-1]["test_end"], self.bars[-1].ts.isoformat())
        result = report["out_of_sample"]
        self.assertAlmostEqual(result["net_pnl"], sum(f["out_of_sample"]["net_pnl"] for f in folds))
        self.assertEqual(result["bars"], sum(result["regimes"].values()))
        self.assertEqual(report, walk_forward(self.bars, self.config))

    def test_future_bars_and_csv_labels_cannot_change_fitted_results_or_earlier_trades(self):
        original = walk_forward(self.bars, self.config)
        changed = [replace(row, trend="range", volatility="extreme", liquidity="dry") for row in self.bars[:60]]
        changed.extend(bar(i, 200) for i in range(60, 107))
        updated = walk_forward(changed, self.config)
        self.assertEqual(original["folds"][0], updated["folds"][0])
        self.assertEqual(original["folds"][1]["training"], updated["folds"][1]["training"])

        def first_trades(result):
            return [f for f in result["out_of_sample"]["fills"] if f["timestamp"] < bar(60).ts.isoformat()]

        self.assertTrue(first_trades(original))
        self.assertEqual(first_trades(original), first_trades(updated))

    def test_adaptive_strategy_and_volatility(self):
        trend = [bar(i, 100 + i) for i in range(30)]
        flat = [bar(i, 130) for i in range(30, 50)]
        swing = [bar(i, 130 + (-1) ** i * 10) for i in range(50, 60)]
        features = _features(trend + flat + swing, 10, self.config)
        self.assertIsNone(features[24].selected)
        self.assertEqual(features[29].selected, "trend_following_v1")
        self.assertEqual(features[49].selected, "mean_reversion_v1")
        self.assertEqual(features[-1].market.volatility, "high")

    def test_broker_fills_next_bar_respects_participation_and_reports_net_pnl(self):
        cfg = replace(self.config, participation_rate=0.002)
        result = walk_forward(self.bars, cfg)["out_of_sample"]
        first = result["fills"][0]
        self.assertEqual(first["side"], "buy")
        self.assertEqual(first["timestamp"], bar(41).ts.isoformat())
        self.assertEqual(first["status"], "partially_filled")
        self.assertAlmostEqual(first["amount"], bar(41).volume * cfg.participation_rate)
        self.assertAlmostEqual(first["price"], bar(41).open * (1 + cfg.slippage_bps / 10000))
        self.assertGreater(result["fees"], 0)
        self.assertAlmostEqual(result["fees"], sum(f["fee"] for f in result["fills"]))
        self.assertAlmostEqual(result["net_pnl"], sum(s["net_pnl"] for s in result["strategies"].values()))
        self.assertAlmostEqual(result["net_pnl"], result["ending_equity"] - cfg.initial_cash)
        self.assertEqual(sum(s["fills"] for s in result["strategies"].values()), len(result["fills"]))

    def test_range_entry_keeps_its_owner_across_folds_until_liquidation(self):
        rows = [bar(i, 100 + 0.01 * math.sin(i)) for i in range(90)]
        rows += [bar(90, 99.8), bar(91, 99.7), bar(92, 100)]
        result = walk_forward(rows, replace(self.config, train_bars=90, test_bars=2))["out_of_sample"]
        self.assertEqual(result["strategies"]["mean_reversion_v1"]["trades"], 1)
        buy, sell = result["fills"]
        self.assertEqual(buy["entry_id"], sell["entry_id"])
        self.assertEqual(buy["entry_regime"], "range:low:deep")
        self.assertLess(buy["entry_risk_fraction"], self.config.risk_fraction)
        self.assertEqual(buy["signal_at"], rows[90].ts.isoformat())
        self.assertEqual(sell["reason"], "flatten")
        self.assertEqual(sell["timestamp"], rows[-1].ts.isoformat())

    def test_drawdown_and_governor_block_entries(self):
        dd = walk_forward(self.bars, replace(self.config, max_drawdown_pct=0.25))["out_of_sample"]
        self.assertEqual(dd["actions"]["buy_submitted"], 1)
        self.assertGreater(dd["actions"]["drawdown_limit_reached"], 0)
        thin = walk_forward(self.bars, replace(self.config, thin_volume=250))
        self.assertEqual(thin["out_of_sample"]["fills"], [])
        self.assertGreater(thin["out_of_sample"]["actions"]["governor_yellow_mode_blocks_entries"], 0)
        self.assertEqual(thin["monte_carlo"]["status"], "no_equity_variation")

    def test_sizing_tracks_stop_risk_equity_and_cash_limit(self):
        cfg = replace(self.config, fee_bps=0, slippage_bps=0)
        self.assertEqual(position_units(1000, 100, 90, 0.01, cfg), 1)
        self.assertEqual(position_units(1000, 100, 80, 0.01, cfg), 0.5)
        self.assertEqual(position_units(2000, 100, 80, 0.01, cfg), 1)
        self.assertEqual(position_units(1000, 100, 99, 0.01, cfg), 2.5)
        self.assertLess(position_units(1000, 100, 90, 0.01, self.config), 1)
        with self.assertRaises(ValueError):
            position_units(1000, 100, 100, 0.01, cfg)

    def test_validates_train_test_and_market_paths(self):
        for args in (
            {"train_bars": 25},
            {"test_bars": 1},
            {"fee_bps": -1},
            {"risk_fraction": 0.03},
            {"initial_cash": float("nan")},
            {"simulations": 0},
            {"participation_rate": 1.1},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                replace(self.config, **args)
        for bad in (
            bar(106),
            bar(200),
            replace(bar(107), volume=float("nan")),
            replace(bar(107), symbol="ETH/USDT"),
            replace(bar(107), ts=bar(107).ts.replace(tzinfo=None)),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                walk_forward([*self.bars, bad], self.config)
        with self.assertRaises(ValueError):
            walk_forward(self.bars[:59], self.config)
        with self.assertRaisesRegex(ValueError, "duplicate market"):
            walk_forward(self.bars, self.config, peers=[self.bars])

    def test_cli_emits_reproducible_json_and_reports_invalid_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
                for b in self.bars:
                    writer.writerow((b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume))
            args = [str(path), "--train-bars", "40", "--test-bars", "20", "--peer", f"ETH/USDT={path}", "--seed", "9"]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["mode"], "offline_backtest")
            self.assertEqual(report["correlations"][0]["intervals"], 66)
            self.assertEqual(report["monte_carlo"]["seed"], 9)
            self.assertEqual(list(Path(tmp).iterdir()), [path])
            path.write_text("timestamp,close\nnot-a-date,101\n", encoding="utf-8")
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("CSV line 2", err.getvalue())


class DiagnosticTests(unittest.TestCase):
    def test_partial_sales_belong_to_one_trade(self):
        fills = [
            {"side": "sell", "entry_id": "x", "strategy_id": "trend", "realized_pnl": n, "fee": 1} for n in (-1, 3)
        ]
        totals = attribute_fills(fills, ["trend", "range"])
        self.assertEqual(totals["trend"], {"net_pnl": 2, "fees": 2, "trades": 1, "fills": 2, "win_rate": 1})
        self.assertEqual(totals["range"]["trades"], 0)

    def test_peer_gaps_omit_both_neighbors_and_constant_series_undefined(self):
        rows = [bar(i) for i in range(9)]
        peer = [replace(b, close=b.close * 3) for i, b in enumerate(rows) if i != 3]
        result = aligned_correlations({"A": rows, "B": peer})[0]
        self.assertEqual(result["intervals"], 6)
        self.assertAlmostEqual(result["correlation"], 1)
        self.assertTrue(result["concentration_flag"])
        for other in (rows[:3], [bar(i, 100) for i in range(9)]):
            pair = aligned_correlations({"A": rows, "B": other})[0]
            self.assertIsNone(pair["correlation"])
            self.assertIsNone(pair["concentration_flag"])

    def test_monte_carlo_draws_with_replacement_and_compounds(self):
        result = drawdown_bootstrap([100, 90, 81], simulations=30, seed=1, limit_pct=15)
        self.assertAlmostEqual(result["p95_max_drawdown_pct"], 19)
        self.assertEqual(result["limit_hit_rate"], 1)
        mixed = drawdown_bootstrap([100, 90, 99], simulations=100, seed=1, limit_pct=15)
        self.assertGreater(mixed["p95_max_drawdown_pct"], mixed["median_max_drawdown_pct"])
        self.assertTrue(0 < mixed["limit_hit_rate"] < 1)
