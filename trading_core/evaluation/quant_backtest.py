"""Causal walk-forward research on a single instrument with an isolated paper account."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from math import isfinite
from typing import Iterable

from trading_core.data_contracts import DecisionEnvelope, IndicatorSnapshot, MarketState, TradeCandidate
from trading_core.evaluation.backtest_metrics import aligned_correlations, attribute_fills, drawdown_bootstrap
from trading_core.evaluation.metrics import compute_max_drawdown_pct
from trading_core.execution.paper_broker import InMemoryPaperBroker
from trading_core.indicators.basic import IndicatorCalculator
from trading_core.intelligence.regime import RegimeDetector, RegimeDetectorConfig
from trading_core.orchestration.decision_governor import DecisionGovernor
from trading_core.orchestration.decision_reasoner import DecisionReasoner
from trading_core.orchestration.paper_runner import PaperMarketDataValidator
from trading_core.portfolio.selector import StrategySelector
from trading_core.risk.risk_engine import RiskContext, RiskEngine, RiskLimits
from trading_core.strategy import MeanReversionStrategy, TrendFollowingStrategy
from trading_core.strategy.base import PositionState


@dataclass(frozen=True)
class BacktestConfig:
    train_bars: int = 120
    test_bars: int = 30
    initial_cash: float = 1000.0
    fee_bps: float = 10.0
    slippage_bps: float = 5.0
    participation_rate: float = 0.1
    risk_fraction: float = 0.01
    max_drawdown_pct: float = 15.0
    max_market_gap_sec: float = 900.0
    thin_volume: float = 100.0
    simulations: int = 500
    seed: int = 42

    def __post_init__(self):
        if any(type(v) is not int for v in (self.train_bars, self.test_bars, self.simulations, self.seed)):
            raise ValueError("window sizes, simulations and seed must be integers")
        if not all(isfinite(v) for v in asdict(self).values()):
            raise ValueError("non-finite backtest settings")
        if self.train_bars < 27 or self.test_bars < 2 or self.simulations < 1:
            raise ValueError("need train_bars >= 27, test_bars >= 2 and simulations >= 1")
        if not 0 < self.risk_fraction <= 0.02 or not 0 < self.max_drawdown_pct <= 100 or self.thin_volume < 0:
            raise ValueError("invalid risk fraction, drawdown limit or thin volume")
        if self.initial_cash <= 0 or not 0 < self.participation_rate <= 1 or self.max_market_gap_sec <= 0:
            raise ValueError("invalid cash, participation rate or market gap")
        if not (0 <= self.fee_bps < 10000 and 0 <= self.slippage_bps < 10000):
            raise ValueError("costs must be in [0, 10000) basis points")


def _validated(states: Iterable[MarketState], config: BacktestConfig) -> list[MarketState]:
    validator = PaperMarketDataValidator(max_gap_sec=config.max_market_gap_sec)
    rows = []
    for i, state in enumerate(states, 1):
        error = validator.validate(state)
        if error:
            raise ValueError(f"bar {i} {error}")
        state = replace(state, symbol=state.symbol.strip().upper())
        if rows and state.symbol != rows[0].symbol:
            raise ValueError(f"mixed symbols at bar {i}")
        rows.append(state)
    if not rows:
        raise ValueError("empty market series")
    return rows


@dataclass(frozen=True)
class _Bar:
    market: MarketState
    indicators: IndicatorSnapshot
    regime: str
    selected: str | None


def _features(rows: list[MarketState], lookback: int, config: BacktestConfig) -> list[_Bar]:
    calculator = IndicatorCalculator()
    detector = RegimeDetector(RegimeDetectorConfig(thin_liquidity_volume=config.thin_volume))
    selector = StrategySelector()
    profiles = [TrendFollowingStrategy().profile, MeanReversionStrategy().profile]
    bars = []
    for end, row in enumerate(rows, 1):
        # CSV regime annotations may have been computed with future data.
        regime = detector.assess(rows[max(0, end - lookback) : end])
        market = detector.apply_to_state(row, regime)
        if regime.trend in {"trend_up", "trend_down"}:
            market = replace(market, trend="trend")  # Shared vocabulary for selector and governor.
        selected = None
        if end >= calculator.ema_slow_period and market.trend in {"range", "trend"}:
            selected = selector.select(profiles, market)[0]
        bars.append(_Bar(market, calculator.update(market), regime.label, selected))
    return bars


def position_units(equity: float, entry: float, stop: float, risk_fraction: float, config: BacktestConfig) -> float:
    """Cap estimated loss at the slipped stop, and cap spot exposure at 25% including fees."""
    if not 0 < stop < entry or not 0 < risk_fraction <= config.risk_fraction or not equity > 0:
        raise ValueError("invalid position sizing parameters")
    fee = config.fee_bps / 10000
    paid = entry * (1 + fee)
    recovered = stop * (1 - config.slippage_bps / 10000) * (1 - fee)
    return min(equity * risk_fraction / (paid - recovered), 0.25 * equity / paid)


class _Simulation:
    def __init__(self, config: BacktestConfig):
        self.config = config
        self.broker = InMemoryPaperBroker(
            initial_cash=config.initial_cash,
            fee_bps=config.fee_bps,
            slippage_bps=config.slippage_bps,
            participation_rate=config.participation_rate,
        )
        self.risk = RiskEngine(RiskLimits(max_drawdown_pct=config.max_drawdown_pct))
        self.governor = DecisionGovernor()
        self.reasoner = DecisionReasoner()
        self.strategies = {s.profile.strategy_id: s for s in (TrendFollowingStrategy(), MeanReversionStrategy())}
        self.owner = ""
        self.entry = {}
        self.equity = [config.initial_cash]
        self.fills = []
        self.regimes = Counter()
        self.actions = Counter()

    def _record(self, fills):
        for fill in fills:
            self.fills.append(dict(fill, strategy_id=self.owner, **self.entry))

    def step(self, bar: _Bar, *, last: bool):
        market = bar.market
        self.regimes[bar.regime] += 1
        fills = self.broker.on_market(market)
        self._record(fills)
        if last:
            self._record(self.broker.flatten("end-of-sample"))
        self.broker.prune_closed_orders()
        account = self.broker.snapshot()
        self.equity.append(account["equity"])
        if last:
            return
        for order in account["orders"].values():
            if order["side"] == "sell":
                return  # Pending exits remain in force.
            self.broker.cancel(order["execution_id"])  # Entry is valid for one candle only.
        position = account["positions"].get(market.symbol)
        if any(f["side"] == "sell" for f in fills) or (position and position["stopping"]):
            return
        self._decide(bar, position, account)

    def _decide(self, bar, position, account):
        market = bar.market
        strategy_id = self.owner if position else bar.selected
        if not strategy_id:
            return
        strategy = self.strategies[strategy_id]
        held = PositionState()
        if position:
            held = PositionState(
                "long", position["avg_price"], position["stop_loss"], position["take_profit"], position["amount"]
            )
        signal = strategy.decide(market, bar.indicators, held)
        if signal.action not in {"enter_long", "exit"}:
            self.actions["short_ignored" if signal.action == "enter_short" else signal.action] += 1
            return
        drawdown = max(0.0, 100 * (1 - account["equity"] / account["peak_equity"]))
        oid = f"{strategy_id}:{market.ts.isoformat()}:{signal.action}"
        envelope = DecisionEnvelope(
            trace_id=oid,
            strategy_id=strategy_id,
            symbol=market.symbol,
            status="exit_requested",
            decision=signal.action,
            confidence=signal.confidence,
            reasons=signal.reasons,
            current_drawdown_pct=drawdown,
        )
        if signal.action == "enter_long":
            if not signal.stop_loss or not 0 < signal.stop_loss < market.close:
                self.actions["invalid_stop"] += 1
                return
            candidate = TradeCandidate(
                strategy_id,
                market.symbol,
                "long",
                market.close,
                signal.stop_loss,
                signal.take_profit,
                self.config.risk_fraction,
            )
            risk = self.risk.evaluate_contextual(
                candidate,
                drawdown,
                RiskContext(
                    uncertainty=1 - signal.confidence,
                    volatility=market.volatility,
                    liquidity=market.liquidity,
                ),
            )
            envelope = replace(
                envelope, status="ready" if risk.approved else "blocked_risk", risk=risk, candidate=candidate
            )
        governance = self.governor.assess(envelope=envelope, state=market, strategy_profile=strategy.profile)
        decision = self.reasoner.synthesize(
            replace(envelope, governance=governance), governance=governance
        ).reasoned_decision
        if envelope.risk and not envelope.risk.approved:
            self.actions[envelope.risk.reason] += 1
        elif not governance.approved:
            self.actions[governance.reason] += 1
        elif not decision or not decision.approved or decision.action != signal.action:
            self.actions["blocked_reasoning"] += 1
        elif signal.action == "exit":
            self.broker.submit_exit(oid, market.symbol, market.close)
            self.actions["sell_submitted"] += 1
        elif envelope.risk:
            amount = position_units(
                account["equity"], market.close, signal.stop_loss, envelope.risk.risk_budget_pct, self.config
            )
            self.broker.submit_limit(
                oid,
                market.symbol,
                "buy",
                amount,
                market.close,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
            )
            self.owner = strategy_id
            self.entry = {
                "entry_id": oid,
                "signal_at": market.ts.isoformat(),
                "entry_regime": bar.regime,
                "entry_risk_fraction": envelope.risk.risk_budget_pct,
            }
            self.actions["buy_submitted"] += 1


def _performance(equity):
    return {
        "net_pnl": equity[-1] - equity[0],
        "return_pct": 100 * (equity[-1] / equity[0] - 1),
        "max_drawdown_pct": compute_max_drawdown_pct(equity),
    }


def _fit(bars, start, stop, config):
    training = _Simulation(config)
    for i in range(start, stop):
        training.step(bars[i], last=i == stop - 1)
    metrics = _performance(training.equity)
    return {**metrics, "score": metrics["return_pct"] - metrics["max_drawdown_pct"]}


def walk_forward(
    states: Iterable[MarketState],
    config: BacktestConfig = BacktestConfig(),
    *,
    peers: Iterable[Iterable[MarketState]] = (),
) -> dict:
    rows = _validated(states, config)
    if len(rows) < config.train_bars + config.test_bars:
        raise ValueError("need at least one full train and test window")
    symbol = rows[0].symbol
    oos = rows[config.train_bars :]
    markets = {symbol: oos}
    for peer in peers:
        other = _validated(peer, config)
        name = other[0].symbol
        if name in markets:
            raise ValueError(f"duplicate market {name}")
        markets[name] = [r for r in other if oos[0].ts <= r.ts <= oos[-1].ts]

    features = {n: _features(rows, n, config) for n in (10, 20)}
    test = _Simulation(config)
    folds = []
    for anchor in range(config.train_bars, len(rows), config.test_bars):
        start, stop = anchor - config.train_bars, min(anchor + config.test_bars, len(rows))
        fits = {n: _fit(bars, start, anchor, config) for n, bars in features.items()}
        chosen = max(fits, key=lambda n: fits[n]["score"])
        before = len(test.equity) - 1
        for i in range(anchor, stop):
            test.step(features[chosen][i], last=i == len(rows) - 1)
        folds.append(
            {
                "train_start": rows[start].ts.isoformat(),
                "train_end": rows[anchor - 1].ts.isoformat(),
                "test_start": rows[anchor].ts.isoformat(),
                "test_end": rows[stop - 1].ts.isoformat(),
                "test_bars": stop - anchor,
                "training": {str(k): v for k, v in fits.items()},
                "regime_lookback": chosen,
                "out_of_sample": _performance(test.equity[before:]),
            }
        )
    account = test.broker.snapshot()
    return {
        "mode": "offline_backtest",
        "symbol": symbol,
        "config": asdict(config),
        "folds": folds,
        "out_of_sample": {
            **_performance(test.equity),
            "bars": len(oos),
            "ending_equity": test.equity[-1],
            "fees": account["fees"],
            "actions": dict(test.actions),
            "regimes": dict(test.regimes),
            "strategies": attribute_fills(test.fills, list(test.strategies)),
            "fills": test.fills,
        },
        "correlations": aligned_correlations(markets),
        "monte_carlo": drawdown_bootstrap(
            test.equity, simulations=config.simulations, seed=config.seed, limit_pct=config.max_drawdown_pct
        ),
    }
