from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path

from trading_core.coordination.event_types import EXECUTION_EVENT
from trading_core.data_contracts import ExecutionPlan, MarketState
from trading_core.execution.adapter import ExecutionAdapter, ExecutionReceipt
from trading_core.execution.paper_broker import PaperBroker
from trading_core.orchestration.portfolio_brain import PortfolioBrain
from trading_core.orchestration.shadow_pipeline import ShadowPipelineConfig, ShadowTradingPipeline
from trading_core.strategy.base import PositionState


@dataclass
class PaperPipelineConfig(ShadowPipelineConfig):
    ledger_path: str = "runtime/paper_ledger.jsonl"
    paper_state_path: str = "runtime/paper_account.json"
    source: str = "paper_pipeline"
    initial_cash: float = 1000.0
    fee_bps: float = 10.0
    slippage_bps: float = 5.0
    participation_rate: float = 0.1
    symbol: str = "BTC/USDT"
    strategy_enabled: bool = True
    historical_replay: bool = False


def _resting(account):
    return [order for order in account["orders"].values() if order["status"] in {"open", "partially_filled"}]


def _drawdown(account):
    return max(0.0, 100.0 * (1 - account["equity"] / account["peak_equity"]))


class BrokerExecutionAdapter(ExecutionAdapter):
    """Convert an approved fraction of equity into a resting spot limit order."""

    def __init__(self, broker: PaperBroker):
        self.broker = broker

    def execute(self, plan, context):
        try:
            if plan.direction == "exit":
                order = self.broker.submit_exit(plan.execution_id, plan.symbol, plan.entry_price)
            else:
                if plan.direction != "long":
                    raise ValueError("short selling unavailable in spot paper account")
                account = self.broker.snapshot()
                if _resting(account) or account["positions"]:
                    raise ValueError("existing order or inventory")
                if not 0 < plan.size_pct <= 1 or not plan.entry_price > 0:
                    raise ValueError("invalid paper allocation")
                amount = account["equity"] * plan.size_pct / plan.entry_price
                order = self.broker.submit_limit(
                    plan.execution_id, plan.symbol, "buy", amount, plan.entry_price,
                    stop_loss=plan.stop_loss, take_profit=plan.take_profit,
                )
            status, detail = "paper_" + order["status"], "spot limit submitted"
        except ValueError as exc:
            status, detail = "paper_rejected", str(exc)
        return ExecutionReceipt(
            execution_id=plan.execution_id, action_id=context.action_id, trace_id=plan.trace_id,
            strategy_id=plan.strategy_id, symbol=plan.symbol, direction=plan.direction,
            entry_price=plan.entry_price, size_pct=plan.size_pct, stop_loss=plan.stop_loss,
            take_profit=plan.take_profit, status=status, mode="paper", detail=detail,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )


class PaperTradingPipeline(ShadowTradingPipeline):
    """One instrument and one strategy per account. Only fills change inventory."""

    def __init__(self, portfolio_brain: PortfolioBrain, config: PaperPipelineConfig | None = None):
        config = config or PaperPipelineConfig()
        if Path(config.paper_state_path).resolve() == Path(config.ledger_path).resolve():
            raise ValueError("paper ledger and account must use different files")
        if not isfinite(config.max_drawdown_pct) or not 0 < config.max_drawdown_pct <= 100:
            raise ValueError("invalid paper drawdown limit")
        self.symbol = config.symbol.strip().upper()
        if not self.symbol or len(portfolio_brain.library.profiles) != 1:
            raise ValueError("paper account requires one symbol and one strategy")
        self.strategy_id = next(iter(portfolio_brain.library.profiles))
        self.broker = PaperBroker(
            config.paper_state_path, initial_cash=config.initial_cash, fee_bps=config.fee_bps,
            slippage_bps=config.slippage_bps, participation_rate=config.participation_rate,
        )
        account = self.broker.snapshot()
        symbols = set(account["timestamps"]) | set(account["positions"])
        symbols.update(order["symbol"] for order in account["orders"].values())
        if symbols - {self.symbol}:
            raise ValueError("paper account belongs to another symbol")
        self.last_fills = []
        # The account persists order IDs and the last consumed candle. A global
        # Redis key would suppress identical signals in independent replays.
        super().__init__(portfolio_brain, config=config, execution_adapter=BrokerExecutionAdapter(self.broker),
                         shared_idempotency=False)

    def _runtime_metrics(self):
        # Local CPU/RAM today cannot describe the conditions of a historical run.
        return {} if self.config.historical_replay else super()._runtime_metrics()

    def _apply_stop_take(self, position, state):
        # The broker already evaluated both levels against the available volume.
        return position, None, None

    def _submit_exit(self, state, position, envelope, context):
        plan = ExecutionPlan(
            strategy_id=envelope.strategy_id, symbol=state.symbol, direction="exit", entry_price=state.close,
            size_pct=1.0, stop_loss=position.stop_loss or 0.0, take_profit=position.take_profit,
            trace_id=envelope.trace_id, execution_id=self._execution_id(state, envelope.strategy_id, "exit"),
        )
        return self.execution.execute(plan, context)

    def record_fills(self, fills):
        for fill in fills:
            owner = fill["entry_id"]
            strategy = self.strategy_id if owner.startswith("paper-") else "manual"
            self.ledger.append("paper_fill", {**fill, "strategy_id": strategy},
                               correlation_id=fill["execution_id"], source=self.config.source)

    def record_mark(self, account):
        """Capture marked equity even for manual inventory and strategy-off sessions."""
        candle = account["candles"].get(self.symbol)
        if candle:
            self.ledger.append("paper_mark", {
                **candle, "symbol": self.symbol, "equity": account["equity"],
                "net_pnl": account["equity"] - account["initial_cash"],
            }, source=self.config.source)

    def _record_cancellations(self, orders, account=None):
        for order in orders:
            if account is not None:
                order = account["orders"][order["execution_id"]]
            if order["status"] == "cancelled":
                self.ledger.append("paper_cancel", order, correlation_id=order["execution_id"], source=self.config.source)

    def cancel_all(self):
        cancelled = self.broker.cancel_all()
        self._record_cancellations(cancelled)
        return cancelled

    def submit_manual(self, command):
        if str(command["symbol"]).strip().upper() != self.symbol:
            raise ValueError("symbol does not match paper feed")
        if str(command["execution_id"]).startswith("paper-"):
            raise ValueError("reserved strategy execution id")
        account = self.broker.snapshot()
        side = str(command["side"]).strip().lower()
        if side == "buy":
            if _drawdown(account) >= self.config.max_drawdown_pct:
                raise ValueError("drawdown limit reached")
            if any(o["execution_id"].startswith("paper-") for o in _resting(account)) or any(
                p["entry_id"].startswith("paper-") for p in account["positions"].values()
            ):
                raise ValueError("cannot add manual buys to a strategy position")
        order = self.broker.submit_limit(command["execution_id"], self.symbol, side, command["amount"], command["price"])
        self.ledger.append("paper_order", order, correlation_id=order["execution_id"], source=self.config.source)
        return order

    def process_state(self, state: MarketState, *, current_drawdown_pct=0.0, operator_allows_trading=True, **kwargs):
        self.last_fills = []
        if state.symbol != self.symbol:
            raise ValueError("unexpected paper symbol")
        previous = self.broker.snapshot()
        previous_ts = previous["timestamps"].get(state.symbol)
        if previous_ts and state.ts == datetime.fromisoformat(previous_ts):
            self.broker.on_market(state)  # A replay must be identical, including volume.
            return []
        if not isfinite(current_drawdown_pct):
            raise ValueError("invalid drawdown")
        resting = _resting(previous)
        if resting and (
            not operator_allows_trading or max(current_drawdown_pct, _drawdown(previous)) >= self.config.max_drawdown_pct
        ):
            self.cancel_all()
            resting = []
        self.last_fills = self.broker.on_market(state)
        account = self.broker.snapshot()
        # Protection can cancel an entry even without fill volume or a strategy run.
        self._record_cancellations(resting, account)
        self.record_fills(self.last_fills)
        self.record_mark(account)
        position = account["positions"].get(state.symbol)
        before = previous["positions"].get(state.symbol)
        if before and before["entry_id"].startswith("paper-"):
            for fill in self.last_fills:
                if fill["side"] == "sell":
                    self.temporal.record_trade_outcome(
                        self.strategy_id, pnl_pct=fill["realized_pnl"] / before["cost"], reason=fill["reason"],
                    )
        owned = position and position["entry_id"].startswith("paper-")
        self.positions[self.strategy_id] = PositionState(
            direction="long", entry_price=position["avg_price"], stop_loss=position["stop_loss"],
            take_profit=position["take_profit"], units=position["amount"],
        ) if owned else PositionState()
        if not self.config.strategy_enabled:
            return []
        pending = _resting(account)
        # Keep indicators warm even if the inventory is manual or an exit is already resting.
        if (position and (not owned or position["stopping"])) or any(o["side"] == "sell" for o in pending):
            self.indicators.update(state)
            return []
        receipts = super().process_state(
            state, current_drawdown_pct=max(current_drawdown_pct, _drawdown(account)),
            exposure_pct=100 * (account["equity"] - account["cash"]) / account["equity"] if account["equity"] else None,
            operator_allows_trading=operator_allows_trading and not pending and not (before and not position),
            **kwargs,
        )
        if receipts and pending:
            self._record_cancellations(pending, self.broker.snapshot())
        for receipt in receipts:
            self.ledger.append_dataclass(EXECUTION_EVENT, receipt)
        return receipts
