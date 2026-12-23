"""Local spot account for a single quote currency. No exchange or network access."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from trading_core.data_contracts import MarketState


_OPEN = {"open", "partially_filled"}
_ZERO = Decimal(0)
_LOCK = threading.RLock()


def _number(value, *, allow_zero=False) -> Decimal:
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid paper amount or price") from exc
    if not n.is_finite() or n < 0 or (n == 0 and not allow_zero) or (n and abs(n.adjusted()) > 100):
        raise ValueError("invalid paper amount or price")
    return n


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing paper order id or symbol")
    return value.strip()


def _public(value):
    """Expose JSON numbers to API callers, retaining exact decimals on disk."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_public(v) for v in value]
    return value


def _decode(row):
    if set(row) == {"$decimal"} and isinstance(row["$decimal"], str):
        value = Decimal(row["$decimal"])
        if not value.is_finite():
            raise ValueError("non-finite balance in paper account")
        return value
    return row


class PaperBroker:
    """FIFO limit orders consume a shared fraction of each successive candle.

    Positions are long only, with weighted average cost and optional net-position
    stop/target protection. Stops take precedence when both levels are crossed.
    A buy cannot use the candle whose close prompted it as historical liquidity.
    """

    SCHEMA = "elara.paper_account.v1"

    def __init__(self, state_path, *, initial_cash=1000, fee_bps=10, slippage_bps=5, participation_rate=0.1):
        self.state_path = Path(state_path)
        self.initial_cash = _number(initial_cash)
        self.fee = _number(fee_bps, allow_zero=True) / 10000
        self.slip = _number(slippage_bps, allow_zero=True) / 10000
        self.participation = _number(participation_rate)
        if self.fee >= 1 or self.slip >= 1 or self.participation > 1:
            raise ValueError("invalid paper execution rates")

    def _empty_account(self):
        return {
            "schema": self.SCHEMA,
            "initial_cash": self.initial_cash,
            "cash": self.initial_cash,
            "peak_equity": self.initial_cash,
            "realized_pnl": _ZERO,
            "fees": _ZERO,
            "positions": {},
            "orders": {},
            "candles": {},
            "flattened": {},
        }

    def _read(self, *, require_existing=False):
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if require_existing:
                raise
            return self._empty_account()
        account = json.loads(raw, object_hook=_decode)
        if not isinstance(account, dict) or account.get("schema") != self.SCHEMA:
            raise ValueError("unrecognized paper account state")
        return account

    @contextmanager
    def _transaction(self):
        # The daemon owns this account. Serialize its workers across instances and
        # never expose a partial write, even if interrupted during a checkpoint.
        with _LOCK:
            account = self._read()
            yield account
            account["peak_equity"] = max(account["peak_equity"], self._equity(account))
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            stream = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.state_path.parent, suffix=".part", delete=False
            )
            try:
                with stream:
                    json.dump(account, stream, default=lambda n: {"$decimal": str(n)}, allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(stream.name, self.state_path)
            finally:
                Path(stream.name).unlink(missing_ok=True)

    @staticmethod
    def _equity(account):
        return account["cash"] + sum(p["amount"] * p["mark_price"] for p in account["positions"].values())

    @staticmethod
    def _pending(account, symbol=None):
        for order in account["orders"].values():
            if order["status"] in _OPEN and (symbol is None or order["symbol"] == symbol):
                yield order

    def _available_cash(self, account):
        return account["cash"] - sum(
            order["remaining"] * order["price"] * (1 + order["fee_rate"])
            for order in self._pending(account)
            if order["side"] == "buy"
        )

    def snapshot(self, *, require_existing=False) -> dict:
        with _LOCK:
            account = self._read(require_existing=require_existing)
        equity = self._equity(account)
        return _public(
            {
                "initial_cash": account["initial_cash"],
                "cash": account["cash"],
                "available_cash": self._available_cash(account),
                "equity": equity,
                "peak_equity": account["peak_equity"],
                "fees": account["fees"],
                "realized_pnl": account["realized_pnl"],
                "unrealized_pnl": equity - account["initial_cash"] - account["realized_pnl"],
                "positions": account["positions"],
                "orders": account["orders"],
                "candles": account["candles"],
                "timestamps": {k: v["timestamp"] for k, v in account["candles"].items()},
            }
        )

    def submit_limit(self, execution_id, symbol, side, amount, price, *, stop_loss=None, take_profit=None) -> dict:
        price = _number(price)
        stop = _number(stop_loss) if stop_loss is not None else None
        target = _number(take_profit) if take_profit is not None else None
        if side not in ("buy", "sell") or (side == "sell" and (stop or target)):
            raise ValueError("invalid paper order side or exit levels")
        if (stop and stop >= price) or (target and target <= price):
            raise ValueError("invalid paper stop or target")
        return self._submit(execution_id, symbol, side, _number(amount), price, stop, target)

    def submit_exit(self, execution_id, symbol, price) -> dict:
        """Cancel the remaining entry and offer the exact inventory on the next eligible bar."""
        return self._submit(execution_id, symbol, "sell", None, _number(price), None, None)

    def _submit(self, execution_id, symbol, side, amount, price, stop, target):
        execution_id, symbol = _identifier(execution_id), _identifier(symbol).upper()
        request = dict(
            execution_id=execution_id,
            symbol=symbol,
            side=side,
            close_position=amount is None,
            price=price,
            stop_loss=stop,
            take_profit=target,
        )
        if amount is not None:
            request["amount"] = amount
        with self._transaction() as account:
            existing = account["orders"].get(execution_id)
            if existing and all(existing[k] == v for k, v in request.items()):
                return _public(existing)
            if existing or execution_id in account["flattened"]:
                raise ValueError("conflicting paper execution id")
            position = account["positions"].get(symbol, {})
            if position.get("stopping"):
                raise ValueError("paper stop exit in progress")
            if amount is None:
                if not position:
                    raise ValueError("no paper position to close")
                if any(o["side"] == "sell" for o in self._pending(account, symbol)):
                    raise ValueError("paper exit already pending")
                self._cancel_pending(account, symbol)
                amount = request["amount"] = position["amount"]
            if side == "buy":
                if any(o["close_position"] for o in self._pending(account, symbol)):
                    raise ValueError("paper exit already pending")
                if amount * price * (1 + self.fee) > self._available_cash(account):
                    raise ValueError("insufficient paper cash")
            else:
                reserved = sum(o["remaining"] for o in self._pending(account, symbol) if o["side"] == "sell")
                if amount > position.get("amount", _ZERO) - reserved:
                    raise ValueError("insufficient paper position")
            order = dict(
                request, filled=_ZERO, remaining=amount, average=_ZERO, fees=_ZERO, status="open", fee_rate=self.fee
            )
            account["orders"][execution_id] = order
            return _public(order)

    def cancel(self, execution_id: str) -> dict:
        with self._transaction() as account:
            order = account["orders"].get(_identifier(execution_id))
            if not order:
                raise ValueError("unknown paper order")
            if order["status"] in _OPEN:
                order["status"] = "cancelled"
            return _public(order)

    def _cancel_pending(self, account, symbol=None):
        cancelled = list(self._pending(account, symbol))
        for order in cancelled:
            order["status"] = "cancelled"
        return cancelled

    def cancel_all(self) -> list[dict]:
        with self._transaction() as account:
            return _public(self._cancel_pending(account))

    def _settle(self, account, symbol, execution_id, amount, price, reason, order=None):
        candle = account["candles"][symbol]
        gross = amount * price
        fee = gross * (order["fee_rate"] if order else self.fee)
        account["fees"] += fee
        side = order["side"] if order else "sell"
        realized = _ZERO
        if side == "buy":
            pos = account["positions"].setdefault(
                symbol,
                dict(
                    amount=_ZERO,
                    avg_price=_ZERO,
                    cost=_ZERO,
                    stop_loss=None,
                    take_profit=None,
                    entry_id=execution_id,
                    mark_price=candle["close"],
                    stopping=False,
                ),
            )
            pos["avg_price"] = (pos["avg_price"] * pos["amount"] + gross) / (pos["amount"] + amount)
            pos["amount"] += amount
            pos["cost"] += gross + fee
            for level in ("stop_loss", "take_profit"):
                if order[level] is not None:
                    pos[level] = order[level]
            account["cash"] -= gross + fee
        else:
            pos = account["positions"][symbol]
            cost = pos["cost"] if amount == pos["amount"] else pos["cost"] * amount / pos["amount"]
            realized = gross - fee - cost
            account["realized_pnl"] += realized
            account["cash"] += gross - fee
            pos["cost"] -= cost
            pos["amount"] -= amount
            if not pos["amount"]:
                del account["positions"][symbol]

        if order:
            order["average"] = (order["average"] * order["filled"] + gross) / (order["filled"] + amount)
            order["filled"] += amount
            order["remaining"] = order["amount"] - order["filled"]
            order["fees"] += fee
            status = order["status"] = "partially_filled" if order["remaining"] else "filled"
        else:
            status = "partially_filled" if pos["amount"] else "filled"
        return dict(
            execution_id=execution_id,
            entry_id=pos["entry_id"],
            symbol=symbol,
            side=side,
            amount=amount,
            price=price,
            fee=fee,
            realized_pnl=realized,
            timestamp=candle["timestamp"],
            reason=reason,
            status=status,
        )

    def _protect(self, account, symbol, candle, volume):
        pos = account["positions"].get(symbol)
        if not pos:
            return []
        pos["mark_price"] = candle["close"]
        stop, target = pos["stop_loss"], pos["take_profit"]
        if pos["stopping"] or (stop and candle["low"] <= stop):
            # A gapped or previously triggered stop is a market sell at the next open.
            base = candle["open"] if pos["stopping"] else min(candle["open"], stop)
            pos["stopping"] = True
            price, reason = max(candle["low"], base * (1 - self.slip)), "stop_loss"
        elif target and candle["high"] >= target:
            price, reason = max(target, candle["open"] * (1 - self.slip)), "take_profit"
        else:
            return []
        self._cancel_pending(account, symbol)
        if not volume:
            return []
        return [self._settle(account, symbol, f"{pos['entry_id']}:{reason}", min(volume, pos["amount"]), price, reason)]

    def on_market(self, state: MarketState) -> list[dict]:
        symbol = _identifier(state.symbol).upper()
        if not isinstance(state.ts, datetime) or state.ts.utcoffset() is None:
            raise ValueError("paper timestamp must be timezone aware")
        candle = {k: _number(getattr(state, k)) for k in ("open", "high", "low", "close")}
        candle.update(timestamp=state.ts.isoformat(), volume=_number(state.volume, allow_zero=True))
        if any(not candle["low"] <= candle[k] <= candle["high"] for k in ("open", "close")):
            raise ValueError("invalid paper candle range")

        with self._transaction() as account:
            previous = account["candles"].get(symbol)
            if previous == candle:
                return []
            if previous and state.ts <= datetime.fromisoformat(previous["timestamp"]):
                raise ValueError("stale or conflicting paper candle")
            account["candles"][symbol] = candle
            volume = candle["volume"] * self.participation
            fills = self._protect(account, symbol, candle, volume)
            volume -= sum(f["amount"] for f in fills)
            for order in self._pending(account, symbol):
                if not volume:
                    break
                limit = order["price"]
                if order["side"] == "buy":
                    if candle["low"] > limit:
                        continue
                    price = min(limit, candle["high"], candle["open"] * (1 + self.slip))
                else:
                    if candle["high"] < limit:
                        continue
                    price = max(limit, candle["low"], candle["open"] * (1 - self.slip))
                amount = min(volume, order["remaining"])
                fills.append(self._settle(account, symbol, order["execution_id"], amount, price, "limit", order))
                volume -= amount
            return _public(fills)

    def flatten(self, execution_id: str) -> list[dict]:
        """Emergency simulation at last marks less slippage, without a volume cap."""
        return self.flatten_once(execution_id)[0]

    def flatten_once(self, execution_id: str) -> tuple[list[dict], bool]:
        """Return the original receipt on retry, signalling whether to record new fills."""
        execution_id = _identifier(execution_id)
        with self._transaction() as account:
            if execution_id in account["orders"]:
                raise ValueError("conflicting paper execution id")
            if execution_id in account["flattened"]:
                return _public(account["flattened"][execution_id]), False
            self._cancel_pending(account)
            fills = []
            for symbol, pos in list(account["positions"].items()):
                price = pos["mark_price"] * (1 - self.slip)
                fills.append(self._settle(account, symbol, execution_id, pos["amount"], price, "flatten"))
            account["flattened"][execution_id] = fills
            return _public(fills), True


class InMemoryPaperBroker(PaperBroker):
    """Isolated backtest account using the same fill model without disk checkpoints."""

    def __init__(self, **rates):
        super().__init__(".", **rates)
        self._account = self._empty_account()

    def _read(self, *, require_existing=False):
        return self._account

    @contextmanager
    def _transaction(self):
        # Publish only on success, like the file-backed broker's atomic replace.
        account = deepcopy(self._account)
        yield account
        account["peak_equity"] = max(account["peak_equity"], self._equity(account))
        self._account = account

    def prune_closed_orders(self):
        """Release completed orders after attribution. Callers must use unique IDs."""
        self._account["orders"] = {o["execution_id"]: o for o in self._pending(self._account)}
