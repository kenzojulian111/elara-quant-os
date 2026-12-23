from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Iterable

from trading_core.data_contracts import MarketState, StrategyProfile
from trading_core.execution.adapter import ExecutionReceipt
from trading_core.library.strategy_library import StrategyLibrary
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig, PaperTradingPipeline
from trading_core.orchestration.portfolio_brain import PortfolioBrain


@dataclass(frozen=True)
class PaperRunReport:
    processed_states: int
    receipts: tuple[ExecutionReceipt, ...]
    rejected_states: tuple[str, ...] = ()
    fills: tuple[dict, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.rejected_states


class PaperMarketDataValidator:
    """Small, deterministic ingress guard for the MVP paper runner."""

    def __init__(self, *, max_gap_sec: float = 900.0):
        self.max_gap_sec = float(max_gap_sec)
        if not isfinite(self.max_gap_sec) or self.max_gap_sec <= 0:
            raise ValueError("invalid paper gap limit")
        self._last_timestamp: datetime | None = None

    def validate(self, state: MarketState) -> str | None:
        values = (state.open, state.high, state.low, state.close, state.volume)
        if not str(state.symbol or "").strip():
            return "market_symbol_missing"
        if not all(isfinite(value) for value in values):
            return "market_value_non_finite"
        if any(float(value) < 0 for value in values):
            return "market_value_negative"
        if state.low <= 0 or not all(state.low <= v <= state.high for v in (state.open, state.close)):
            return "market_ohlcv_invalid"
        if not isinstance(state.ts, datetime) or state.ts.utcoffset() is None:
            return "market_timestamp_not_timezone_aware"
        if self._last_timestamp is not None:
            gap = (state.ts - self._last_timestamp).total_seconds()
            if gap <= 0:
                return "market_timestamp_not_monotonic"
            if gap > self.max_gap_sec:
                return f"market_data_stale_gap={gap:.1f}"
        self._last_timestamp = state.ts
        return None


class PaperTradingRunner:
    """Runs one configured strategy from validated market states into paper mode."""

    def __init__(self, pipeline: PaperTradingPipeline, *, max_market_gap_sec: float = 900.0):
        self.pipeline = pipeline
        self.validator = PaperMarketDataValidator(max_gap_sec=max_market_gap_sec)
        previous = pipeline.broker.snapshot()["timestamps"].get(pipeline.symbol)
        if previous:
            self.validator._last_timestamp = datetime.fromisoformat(previous)

    @classmethod
    def with_trend_strategy(
        cls,
        *,
        config: PaperPipelineConfig | None = None,
        strategy_id: str = "trend_following_v1",
        max_market_gap_sec: float = 900.0,
    ) -> "PaperTradingRunner":
        library = StrategyLibrary()
        library.register_profile(
            StrategyProfile(
                strategy_id=strategy_id,
                name="Trend Following MVP",
                tags={"trend"},
            )
        )
        return cls(
            PaperTradingPipeline(PortfolioBrain(library), config=config),
            max_market_gap_sec=max_market_gap_sec,
        )

    def process_market(self, state: MarketState, *, allow_entries: bool = True) -> list[ExecutionReceipt]:
        if state.symbol != self.pipeline.symbol:
            raise ValueError("unexpected paper symbol")
        rejection = self.validator.validate(state)
        if rejection:
            raise ValueError(rejection)
        return self.pipeline.process_state(state, operator_allows_trading=allow_entries)

    def run(self, states: Iterable[MarketState]) -> PaperRunReport:
        receipts: list[ExecutionReceipt] = []
        fills = []
        rejected: list[str] = []
        processed = 0
        for state in states:
            try:
                receipts.extend(self.process_market(state))
            except ValueError as exc:
                rejected.append(f"{state.symbol}:{state.ts}:{exc}")
                break
            processed += 1
            fills.extend(self.pipeline.last_fills)
        return PaperRunReport(processed, tuple(receipts), tuple(rejected), tuple(fills))
