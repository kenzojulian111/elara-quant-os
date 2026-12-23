from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP
from typing import Any


class ExchangeConnector:
    def __init__(self, config, logger: logging.Logger | None = None):
        self.config = config
        self.log = logger or logging.getLogger("elara.trading.exchange")
        self.async_exchange = None
        self._last_ws_seq: dict[str, int] = {}

    def _new_client(self):
        # Only the live runtime constructs an authenticated client.
        import ccxt.async_support as ccxt

        name = str(self.config.EXCHANGE_NAME).strip().lower()
        if name not in ccxt.exchanges:
            raise ValueError("unsupported exchange")
        return getattr(ccxt, name)({
            "apiKey": self.config.API_KEY,
            "secret": self.config.API_SECRET,
            "enableRateLimit": True,
            "timeout": int(getattr(self.config, "EXCHANGE_TIMEOUT_MS", 3000)),
            "options": {"defaultType": "spot"},
        })

    async def _close_client(self, client):
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                self.log.warning("Exchange close failed (%s)", type(exc).__name__)

    async def close_connection(self):
        client, self.async_exchange = self.async_exchange, None
        await self._close_client(client)

    async def ensure_fresh_credentials(self):
        await self.close_connection()
        if str(self.config.MODE).lower() != "live":
            return True
        if not str(self.config.API_KEY or "").strip() or not str(self.config.API_SECRET or "").strip():
            return False
        client = None
        try:
            client = self._new_client()
            markets = await client.load_markets()
            if not any(m.get("spot") is True and m.get("active") is not False for m in markets.values()):
                return False
            balance = await client.fetch_balance()
            if not isinstance(balance, dict) or not any(isinstance(balance.get(k), dict) for k in ("free", "total")):
                return False
            self.async_exchange = client
            return True
        except Exception as exc:
            # Provider errors may contain signed request URLs or request bodies.
            self.log.warning("Exchange readiness failed (%s)", type(exc).__name__)
            return False
        finally:
            if client is not None and client is not self.async_exchange:
                await self._close_client(client)

    def _market_steps(self, symbol: str) -> tuple[D, D]:
        markets = getattr(self.async_exchange, "markets", {}) or {}
        info = markets.get(symbol, {}) if isinstance(markets, dict) else {}
        precision = info.get("precision", {}) if isinstance(info, dict) else {}
        if getattr(self.async_exchange, "is_tick_precision", lambda: False)():
            return D(str(precision["amount"])), D(str(precision["price"]))
        if getattr(self.async_exchange, "is_significant_precision", lambda: False)():
            raise ValueError("unsupported significant digit precision")
        return D(1).scaleb(-int(precision.get("amount", 6))), D(1).scaleb(-int(precision.get("price", 2)))

    def _apply_exchange_precision(self, symbol: str, amount: D, price: D, side: str = "buy") -> tuple[D, D]:
        qty_step, px_step = self._market_steps(symbol)
        if qty_step <= 0 or px_step <= 0:
            raise ValueError("invalid market precision")
        if self.async_exchange and hasattr(self.async_exchange, "amount_to_precision"):
            qty = D(str(self.async_exchange.amount_to_precision(symbol, amount)))
        else:
            qty = (D(amount) / qty_step).to_integral_value(rounding=ROUND_DOWN) * qty_step
        rounding = ROUND_UP if str(side or "").lower() == "sell" else ROUND_DOWN
        px = (D(price) / px_step).to_integral_value(rounding=rounding) * px_step
        return qty, px

    def prepare_limit_order(self, symbol: str, amount: D, price: D, side: str) -> tuple[D, D]:
        market = self.async_exchange.markets.get(symbol)
        if not market or market.get("spot") is not True or market.get("active") is False:
            raise ValueError("market unavailable")
        if self.get_symbol_health(symbol)["risk"] != "ok":
            raise ValueError("market flagged for delisting")
        qty, px = self._apply_exchange_precision(symbol, amount, price, side)
        if not qty.is_finite() or not px.is_finite() or qty <= 0 or px <= 0 or qty > amount:
            raise ValueError("invalid rounded order")
        if (side == "buy" and px > price) or (side == "sell" and px < price):
            raise ValueError("rounding violates limit price")
        for field, value in (("amount", qty), ("price", px), ("cost", qty * px)):
            limits = (market.get("limits") or {}).get(field) or {}
            if limits.get("min") is not None and value < D(str(limits["min"])):
                raise ValueError("order below market minimum")
            if limits.get("max") is not None and value > D(str(limits["max"])):
                raise ValueError("order above market maximum")
        return qty, px

    @staticmethod
    def extract_order_amount(order: dict[str, Any], default: D) -> D:
        try:
            return D(str(order.get("filled", order.get("amount", default))))
        except Exception:
            return D(default)

    @staticmethod
    def extract_order_price(order: dict[str, Any], default: D) -> D:
        try:
            return D(str(order.get("average", order.get("price", default))))
        except Exception:
            return D(default)

    async def get_bid_ask_spread_pct(self, symbol: str) -> float:
        if not self.async_exchange:
            return 0.0
        ticker = {}
        try:
            ticker = await self.async_exchange.fetch_ticker(symbol)
        except Exception:
            ticker = {}
        ask = float(ticker.get("ask") or 0.0)
        bid = float(ticker.get("bid") or 0.0)
        if ask <= 0 or bid <= 0:
            order_book = await self.async_exchange.fetch_order_book(symbol, limit=5)
            asks = order_book.get("asks") or []
            bids = order_book.get("bids") or []
            ask = float((asks[0][0] if asks else 0.0) or 0.0)
            bid = float((bids[0][0] if bids else 0.0) or 0.0)
        if ask <= 0 or bid <= 0:
            return 0.0
        mid = (ask + bid) / 2.0
        if mid <= 0:
            return 0.0
        return ((ask - bid) / mid) * 100.0

    async def create_market_order(self, symbol: str, side: str, amount: D, params: dict[str, Any] | None = None):
        if not self.async_exchange:
            return None

        spread_pct = await self.get_bid_ask_spread_pct(symbol)
        max_spread = float(getattr(self.config, "MARKET_ORDER_MAX_SPREAD_PCT", 1.0) or 1.0)
        if spread_pct > max_spread:
            return None

        if bool(getattr(self.config, "ORDER_USE_LIMIT_CHASE", False)):
            order_book = await self.async_exchange.fetch_order_book(symbol, limit=5)
            asks = order_book.get("asks") or []
            bids = order_book.get("bids") or []
            ref_price = asks[0][0] if str(side or "").lower() == "buy" else bids[0][0]
            qty, px = self._apply_exchange_precision(symbol, D(amount), D(str(ref_price)), side=side)
            order = await self.async_exchange.create_limit_order(symbol, side, qty, px)
            deadline = asyncio.get_running_loop().time() + float(getattr(self.config, "ORDER_CHASE_TIMEOUT_SEC", 3.0) or 3.0)
            poll_sec = float(getattr(self.config, "ORDER_CHASE_POLL_SEC", 0.3) or 0.3)
            while asyncio.get_running_loop().time() < deadline:
                fetched = await self.async_exchange.fetch_order(order["id"], symbol)
                if str(fetched.get("status") or "").lower() in {"closed", "filled"}:
                    return fetched
                await asyncio.sleep(poll_sec)
            await self.async_exchange.cancel_order(order["id"], symbol)
            return None

        return await self.async_exchange.create_market_order(symbol, side, amount, params=params)

    async def fetch_order(self, symbol: str, order_id: str):
        if not self.async_exchange:
            return None
        return await self.async_exchange.fetch_order(order_id, symbol)

    def _check_ws_sequence(self, stream_key: str, payload: dict[str, Any]) -> bool:
        if not bool(getattr(self.config, "WS_SEQUENCE_CHECK_ENABLED", True)):
            return True
        start_seq = int(payload.get("U", payload.get("u", 0)) or 0)
        end_seq = int(payload.get("u", start_seq) or start_seq)
        previous = self._last_ws_seq.get(stream_key)
        self._last_ws_seq[stream_key] = end_seq
        if previous is None:
            return True
        return start_seq <= (previous + 1)

    def get_symbol_health(self, symbol: str) -> dict[str, Any]:
        markets = getattr(self.async_exchange, "markets", {}) or {}
        info = markets.get(symbol, {}) if isinstance(markets, dict) else {}
        status = str((info.get("info", {}) or {}).get("status", "") or "").lower()
        risk_flags = [str(item).lower() for item in getattr(self.config, "DELIST_STATUS_RISK_FLAGS", []) or []]
        if any(flag in status for flag in risk_flags):
            return {"risk": "delist_warning", "status": status}
        return {"risk": "ok", "status": status}

    async def fetch_balances(self) -> dict[str, dict[str, D]]:
        if not self.async_exchange:
            return {}
        raw = await self.async_exchange.fetch_balance()
        out: dict[str, dict[str, D]] = defaultdict(dict)
        for bucket in ("free", "used", "total"):
            for asset, value in dict(raw.get(bucket) or {}).items():
                out[str(asset)][bucket] = D(str(value))
        return dict(out)

    def update_runtime_credentials(self, api_key=None, api_secret=None):
        if api_key is not None:
            setattr(self.config, "API_KEY", api_key)
        if api_secret is not None:
            setattr(self.config, "API_SECRET", api_secret)
        return True

