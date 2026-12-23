"""Opt-in public spot candles for the paper trader. No private exchange calls."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone

from trading_core.data_contracts import MarketState
from trading_core.orchestration.paper_runner import PaperMarketDataValidator


log = logging.getLogger(__name__)
_MINUTE_MS = 60_000


def _require_paper(cfg):
    if str(cfg.MODE).lower() != "paper":
        raise ValueError("public paper feed requires paper mode")


def _closed_bars(rows, symbol, requested_ms, now_ms, gap_ms):
    """Validate the entire response before passing any closed bar to the broker."""
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError("missing public paper candles")
    validator = PaperMarketDataValidator(max_gap_sec=gap_ms / 1000)
    bars = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 6:
            raise ValueError("malformed public paper candle")
        stamp, *values = row
        if type(stamp) is not int or stamp < 0 or stamp % _MINUTE_MS or stamp > now_ms:
            raise ValueError("invalid public paper candle timestamp")
        if any(type(v) not in (int, float) for v in values):
            raise ValueError("invalid public paper candle value")
        state = MarketState(datetime.fromtimestamp(stamp / 1000, timezone.utc), symbol, *values)
        rejection = validator.validate(state)
        if rejection:
            raise ValueError(rejection)
        # A response requested before the minute boundary may contain a partial
        # bar even if the HTTP response arrived after that boundary.
        if stamp + _MINUTE_MS <= requested_ms:
            bars.append((stamp, state))
    if not bars or now_ms - (bars[-1][0] + _MINUTE_MS) > gap_ms:
        raise ValueError("stale public paper candles")
    return bars


async def run_public_feed(stop_event, bot, cfg):
    """Run until shutdown. Invalid market data or broker errors terminate this task."""
    _require_paper(cfg)
    if stop_event.is_set():
        return
    gap_sec = float(cfg.PAPER_MAX_GAP_SEC)
    if not math.isfinite(gap_sec) or gap_sec < 60:
        raise ValueError("paper gap must allow at least one minute")
    gap_ms = gap_sec * 1000
    symbol = str(cfg.PAPER_SYMBOL or "").strip().upper()
    if symbol.count("/") != 1 or ":" in symbol or not all(symbol.split("/")):
        raise ValueError("public paper feed requires a spot symbol")

    import ccxt.async_support as ccxt

    exchange = str(cfg.EXCHANGE_NAME).strip().lower()
    if exchange not in ccxt.exchanges:
        raise ValueError("unsupported public paper exchange")
    client = getattr(ccxt, exchange)(
        {
            "enableRateLimit": True,
            "timeout": int(getattr(cfg, "EXCHANGE_TIMEOUT_MS", 3000)),
            "options": {"defaultType": "spot"},
        }
    )
    try:
        # Orders already resting at startup must not fill against historical bars.
        first_ms = math.ceil(time.time() / 60) * _MINUTE_MS
        last_ms, last_state = None, None
        last_success = time.monotonic()
        while not stop_event.is_set():
            _require_paper(cfg)
            requested_ms = int(time.time() * 1000)
            try:
                rows = await client.fetch_ohlcv(symbol, timeframe="1m", limit=3)
            except (ccxt.NetworkError, OSError) as exc:
                if time.monotonic() - last_success >= gap_sec:
                    raise RuntimeError("public paper feed timed out") from exc
                log.warning("Public paper fetch failed (%s), retrying", type(exc).__name__)
            else:
                if stop_event.is_set():
                    break
                now_ms = int(time.time() * 1000)
                bars = _closed_bars(rows, symbol, requested_ms, now_ms, gap_ms)
                if last_ms is not None and bars[-1][0] < last_ms:
                    raise ValueError("public paper candle timestamp regressed")
                for stamp, state in bars:
                    if stamp == last_ms and state != last_state:
                        raise ValueError("public paper candle changed after close")
                    if stamp < first_ms or (last_ms is not None and stamp <= last_ms):
                        continue
                    if now_ms - (stamp + _MINUTE_MS) > gap_ms or (last_ms is not None and stamp - last_ms > gap_ms):
                        raise ValueError("public paper candle gap exceeded")
                    if stop_event.is_set():
                        return
                    _require_paper(cfg)
                    await bot.process_market(state)
                    last_ms, last_state = stamp, state
                last_success = time.monotonic()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=10)
            except TimeoutError:
                pass
    finally:
        await client.close()
