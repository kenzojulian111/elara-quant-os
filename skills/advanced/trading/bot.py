from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from contextvars import copy_context
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial

from config.settings import Config
from core.events import trader_status_key
from core.runtime_events import append_runtime_event
from skills.advanced.trading.exchange import ExchangeConnector
from utils.observability import record_exchange_latency, record_exchange_order_event, record_trader_status


async def run_blocking_io(function, /, *args, **kwargs):
    """Defer cancellation until a synchronous operation finishes.

    Cancelling an asyncio waiter cannot interrupt a running thread. Do not
    release the order lock or close a resource while a worker still uses it.
    An executor future also survives asyncio.run cancelling outstanding tasks.
    """
    worker = asyncio.get_running_loop().run_in_executor(None, copy_context().run, partial(function, *args, **kwargs))
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError as exc:
            if worker.cancelled():
                raise
            cancelled = exc
        except Exception as exc:
            if cancelled is not None:
                raise cancelled from exc
            raise
    if cancelled is not None:
        raise cancelled
    return result


class TradingBot:
    def __init__(self, config, db_manager, life_manager=None, status_path=None, redis_client=None, *, paper=None):
        self.config = config
        self.db_manager = db_manager
        self.life_manager = life_manager
        self.status_path = status_path
        self.redis_client = redis_client
        self.log = logging.getLogger("TradingBot")
        self.connector = ExchangeConnector(config, self.log)
        self.paper = paper
        self._mode = str(getattr(config, "MODE", "paper") or "paper").lower()
        self._ready = False
        self._order_lock = asyncio.Lock()
        self._status_lock = threading.Lock()
        self._control_path = f"{status_path}.control.json" if status_path else None
        self._watchdog_block = False
        self._control_changed_at = 0.0
        self._runtime_cfg_last_values: dict[str, str] = {}
        self._credential_reload_pending = False
        self._open_order_sync_interval_sec = 60
        self._next_sync = 0.0
        self._status_interval_sec = max(2, int(getattr(Config, "TRADING_STATUS_UPDATE_SEC", 5) or 5))
        self._running = False
        self.last_setup_error = ""
        self.exchange_time_drift_high = False
        self.simulation_fallback = self._mode != "live"
        self.lite_mode = self.simulation_fallback
        self.lite_reason = "paper_mode" if self.simulation_fallback else ""
        self._control_state = "active"
        self._control_reason = ""
        self._last_command = ""
        self._last_command_error = ""
        self._processed_command_ids: dict[str, float] = {}
        self._accepted_commands: set[str] = set()
        self._command_dedup_ttl_sec = max(
            30,
            int(getattr(Config, "TRADING_EXECUTION_DEDUP_TTL_SEC", 600) or 600),
        )

    @staticmethod
    def _fingerprint(value: str) -> str:
        return "sha256:" + hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()

    def _refresh_runtime_settings(self, force: bool = False):
        _ = force
        if not self.db_manager or not hasattr(self.db_manager, "get_runtime_settings"):
            return {}
        settings = self.db_manager.get_runtime_settings("trading") or {}
        if not isinstance(settings, dict):
            return {}
        for raw_key, raw_value in settings.items():
            key = str(raw_key or "").strip().lower()
            if key == "daily_max_loss_pct":
                self.config.DAILY_MAX_LOSS_PCT = float(raw_value)
            elif key == "max_open_positions":
                self.config.MAX_OPEN_POSITIONS = int(raw_value)
            elif key == "rsi_buy_min":
                self.config.RSI_BUY_MIN = float(raw_value)
            elif key == "order_use_limit_chase":
                self.config.ORDER_USE_LIMIT_CHASE = bool(raw_value)
            elif key in {"api_key", "api_secret"}:
                value = str(raw_value or "")
                fingerprint = self._fingerprint(value)
                if self._runtime_cfg_last_values.get(key) == fingerprint:
                    continue
                self.connector.update_runtime_credentials(**{key: value})
                self._runtime_cfg_last_values[key] = fingerprint
                self._credential_reload_pending = True
        return settings

    async def _maybe_reload_exchange_credentials(self):
        if not self._credential_reload_pending:
            return False
        if str(self.config.MODE).lower() != self._mode:
            raise RuntimeError("mode change requires restart")
        ok = await self.connector.ensure_fresh_credentials()
        if ok:
            self._credential_reload_pending = False
            return True
        return False

    async def _sync_open_orders_with_exchange(self, force: bool = False):
        if not force and (self._mode != "live" or time.monotonic() < self._next_sync):
            return False
        if not self.db_manager or not hasattr(self.db_manager, "get_trades_with_open_exchange_orders"):
            return False

        self._next_sync = time.monotonic() + self._open_order_sync_interval_sec
        changed = False
        rows = await run_blocking_io(self.db_manager.get_trades_with_open_exchange_orders, limit=200) or []
        for row in rows:
            symbol = str(row.get("symbol") or "")
            order_id = str(row.get("exchange_order_id") or "")
            trade_id = row.get("trade_id")
            if not symbol or not order_id or trade_id is None:
                continue
            async with self._order_lock:
                try:
                    fetched = await self.connector.fetch_order(symbol, order_id)
                except Exception as exc:
                    self.log.warning("Order sync failed (%s)", type(exc).__name__)
                    continue
                if not fetched:
                    continue
                if str(fetched.get("id") or "") != order_id:
                    self.log.warning("Ignoring exchange response for a different order")
                    continue
                updates = self._order_updates(fetched, is_sell=row.get("direction") == "SELL")
                await run_blocking_io(self._persist_order_sync, trade_id, updates)
                changed = True
        return changed

    def _persist_order_sync(self, trade_id, updates):
        if hasattr(self.db_manager, "update_trade"):
            self.db_manager.update_trade(trade_id, updates)
        if hasattr(self.db_manager, "log_trade_update"):
            self.db_manager.log_trade_update(
                {
                    "trade_id": trade_id,
                    "event_type": "order_sync",
                    "detail": json.dumps({"exchange_order_status": updates["exchange_order_status"]}),
                    "timestamp": datetime.now(timezone.utc).replace(tzinfo=None),
                }
            )

    @staticmethod
    def _order_updates(order: dict, *, is_sell: bool = False) -> dict:
        # A submitted order is not a filled position. Only the exchange can
        # confirm filled quantity, including on partial fills before cancel.
        status = str(order.get("status") or "pending").lower()
        updates = {
            "exchange_order_status": status,
            "exchange_order_last_sync": datetime.now(timezone.utc).replace(tzinfo=None),
        }
        if order.get("filled") is not None:
            filled = Decimal(str(order["filled"]))
            if not filled.is_finite() or filled < 0:
                raise ValueError("invalid exchange fill")
            updates["current_size"] = filled
            if filled > 0:
                updates["status"] = "SOLD" if is_sell else "OPEN"
                if order.get("average") is not None:
                    average = Decimal(str(order["average"]))
                    if not average.is_finite() or average <= 0:
                        raise ValueError("invalid exchange fill price")
                    updates["entry_price"] = average
            elif status in {"canceled", "cancelled", "expired", "rejected"}:
                updates["status"] = "CANCELED"
        return updates

    @staticmethod
    def _to_float(value, default: float = 0.0) -> float:
        try:
            if value is None:
                return float(default)
            if isinstance(value, Decimal):
                return float(value)
            return float(value)
        except Exception:
            return float(default)

    def _collect_status_metrics(self) -> tuple[float, float, int]:
        if not self.db_manager or not hasattr(self.db_manager, "get_trading_metrics"):
            return 0.0, 0.0, 0
        try:
            metrics = self.db_manager.get_trading_metrics() or {}
        except Exception as e:
            self.log.debug(f"Trading metrics unavailable for status payload: {e}")
            return 0.0, 0.0, 0

        equity = self._to_float(metrics.get("equity"), 0.0)
        cash = self._to_float(metrics.get("cash"), 0.0)
        open_positions = 0
        try:
            rows = metrics.get("open_positions")
            if isinstance(rows, (list, tuple, set)):
                open_positions = len(rows)
            elif rows is not None:
                open_positions = int(rows)
        except Exception:
            open_positions = 0
        return equity, cash, max(0, open_positions)

    @staticmethod
    def _write_json_atomic(path: str, payload: dict):
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        last_error = None
        for attempt in range(3):
            tmp_path = f"{path}.tmp.{os.getpid()}.{int(datetime.now(timezone.utc).timestamp() * 1000)}.{attempt}"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
                os.replace(tmp_path, path)
                return
            except PermissionError as e:
                last_error = e
                time.sleep(0.05 * (attempt + 1))
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except Exception:
                    pass
        if last_error:
            raise last_error

    def _build_status_payload(
        self,
        *,
        is_running: bool,
        setup_in_progress: bool = False,
        setup_stage: str = "",
        setup_error: str = "",
    ) -> dict:
        equity, cash, open_positions = self._collect_status_metrics() if self._mode == "live" else (0.0, 0.0, 0)
        derived_lite_mode = bool(self.simulation_fallback or self._control_state != "active")
        derived_lite_reason = str(self.lite_reason or "")
        if self._control_state != "active":
            derived_lite_reason = self._control_reason or self._control_state
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "is_running": bool(is_running),
            "setup_in_progress": bool(setup_in_progress),
            "setup_stage": str(setup_stage or "").strip(),
            "setup_error": str(setup_error or "").strip(),
            "mode": self._mode,
            "ready": self._ready,
            "simulation_fallback": bool(self.simulation_fallback),
            "exchange_time_drift_high": bool(self.exchange_time_drift_high),
            "life_blocked": False,
            "daily_risk_blocked": False,
            "daily_drawdown_pct": 0.0,
            "global_risk_blocked": False,
            "global_drawdown_pct": 0.0,
            "max_drawdown_limit_pct": self._to_float(getattr(self.config, "MAX_DRAWDOWN_PCT", 10.0), 10.0),
            "lite_mode": derived_lite_mode,
            "lite_reason": derived_lite_reason,
            "control_state": str(self._control_state or "active"),
            "control_reason": self._control_reason,
            "last_command": str(self._last_command or ""),
            "last_command_error": self._last_command_error,
            "ram_usage_pct": 0.0,
            "open_positions": int(open_positions),
            "equity": float(equity),
            "cash": float(cash),
        }
        if self._mode == "paper" and self.paper is not None:
            try:
                metrics = self.paper.metrics()
                for key in (
                    "cash", "equity", "open_positions", "realized_pnl", "fees", "pending_orders",
                    "available_cash", "unrealized_pnl", "global_drawdown_pct", "global_risk_blocked",
                    "paper_last_candle", "paper_feed", "paper_strategy_enabled",
                ):
                    if key in metrics:
                        payload[key] = metrics[key]
            except Exception as exc:
                self.log.error("Paper metrics unavailable (%s)", type(exc).__name__)
                payload["ready"] = False
                payload["setup_error"] = "paper metrics unavailable"
        return payload

    def _cleanup_processed_command_ids(self) -> None:
        now = time.time()
        stale = [key for key, expires_at in self._processed_command_ids.items() if expires_at <= now]
        for key in stale:
            self._processed_command_ids.pop(key, None)
            self._accepted_commands.discard(key)

    @staticmethod
    def _stable_command_fingerprint(command: dict) -> str:
        comparable = {
            key: value
            for key, value in dict(command or {}).items()
            if key not in {"ts", "timestamp"}
        }
        raw = json.dumps(comparable, sort_keys=True, separators=(",", ":"), default=str)
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _command_identity(self, command: dict) -> str:
        for key in ("execution_id", "command_id", "decision_id"):
            value = str((command or {}).get(key) or "").strip()
            if value:
                return f"{key}:{value}"
        return self._stable_command_fingerprint(command)

    def _dedup_setting_key(self, identity: str) -> str:
        digest = hashlib.sha256(str(identity or "").encode("utf-8")).hexdigest()
        return f"executed_command:{digest}"

    @staticmethod
    def _is_trade_execution_command(command: dict) -> bool:
        return str((command or {}).get("cmd") or "").strip().lower() in {"limit_order"}

    @staticmethod
    def _stable_execution_id(identity: str) -> str:
        digest = hashlib.sha256(str(identity or "").encode("utf-8")).hexdigest()
        return f"exec-{digest[:40]}"

    @staticmethod
    def _stable_client_order_id(execution_id: str) -> str:
        digest = hashlib.sha256(str(execution_id or "").encode("utf-8")).hexdigest()
        return f"elara-{digest[:26]}"

    @staticmethod
    def _config_hash() -> str:
        try:
            return Config.config_hash()
        except Exception:
            return ""

    def _exchange_label(self) -> str:
        return str(
            getattr(self.config, "EXCHANGE_NAME", "")
            or getattr(Config, "EXCHANGE_NAME", "")
            or "unknown"
        ).strip().lower() or "unknown"

    def _ensure_trade_command_ids(self, command: dict, identity: str) -> tuple[str, str]:
        execution_id = str((command or {}).get("execution_id") or "").strip()
        if not execution_id:
            execution_id = self._stable_execution_id(identity)
            command["execution_id"] = execution_id
        client_order_id = str((command or {}).get("client_order_id") or "").strip()
        if not client_order_id:
            client_order_id = self._stable_client_order_id(execution_id)
            command["client_order_id"] = client_order_id
        if "config_hash" not in command:
            command["config_hash"] = self._config_hash()
        return execution_id, client_order_id

    def _emit_order_event(self, event_type: str, command: dict, payload: dict | None = None) -> None:
        event_payload = {
            "cmd": str((command or {}).get("cmd") or ""),
            "symbol": str((command or {}).get("symbol") or ""),
            "side": str((command or {}).get("side") or ""),
            **dict(payload or {}),
        }
        append_runtime_event(
            event_type,
            source="trading_bot",
            payload=event_payload,
            correlation_id=str((command or {}).get("command_id") or (command or {}).get("execution_id") or ""),
            trace_id=str((command or {}).get("trace_id") or ""),
            decision_id=str((command or {}).get("decision_id") or ""),
            execution_id=str((command or {}).get("execution_id") or ""),
            config_hash=str((command or {}).get("config_hash") or self._config_hash()),
        )

    def _mark_command_execution_status(self, command: dict, status: str, payload: dict | None = None) -> None:
        if not self.db_manager or not hasattr(self.db_manager, "mark_trade_execution_status"):
            return
        execution_id = str((command or {}).get("execution_id") or "").strip()
        if not execution_id:
            return
        try:
            self.db_manager.mark_trade_execution_status(
                execution_id,
                status,
                payload=payload or {},
            )
        except Exception as e:
            self.log.debug(f"Command execution status update failed: {e}")

    def _claim_command_identity(self, command: dict) -> bool:
        identity = self._command_identity(command)
        if not identity:
            return True
        self._cleanup_processed_command_ids()
        now = time.time()
        if self._processed_command_ids.get(identity, 0.0) > now:
            return False

        if (
            self._is_trade_execution_command(command)
            and self.db_manager
            and hasattr(self.db_manager, "claim_trade_execution")
        ):
            execution_id, client_order_id = self._ensure_trade_command_ids(command, identity)
            try:
                claimed = self.db_manager.claim_trade_execution(
                    execution_id,
                    command_id=str((command or {}).get("command_id") or "").strip(),
                    decision_id=str((command or {}).get("decision_id") or "").strip(),
                    client_order_id=client_order_id,
                    cmd=str((command or {}).get("cmd") or "").strip().lower(),
                    payload=dict(command or {}),
                )
            except Exception as e:
                self.log.warning("Trade execution journal claim failed: %s", e)
                return False
            if not claimed:
                self._processed_command_ids[identity] = now + self._command_dedup_ttl_sec
                return False
            self._processed_command_ids[identity] = now + self._command_dedup_ttl_sec
            return True

        setting_key = self._dedup_setting_key(identity)
        if self.db_manager and hasattr(self.db_manager, "get_runtime_setting"):
            try:
                existing = self.db_manager.get_runtime_setting(
                    setting_key,
                    default=None,
                    scope="trade_execution",
                )
                if existing:
                    self._processed_command_ids[identity] = now + self._command_dedup_ttl_sec
                    return False
            except Exception as e:
                self.log.debug(f"Command dedup read failed: {e}")

        self._processed_command_ids[identity] = now + self._command_dedup_ttl_sec
        if self.db_manager and hasattr(self.db_manager, "set_runtime_setting"):
            try:
                self.db_manager.set_runtime_setting(
                    setting_key,
                    {
                        "identity": identity,
                        "cmd": str((command or {}).get("cmd") or ""),
                        "claimed_at": datetime.now(timezone.utc).isoformat(),
                    },
                    scope="trade_execution",
                    updated_by="trader_command_dedup",
                )
            except Exception as e:
                self.log.debug(f"Command dedup persist failed: {e}")
        return True

    def _write_command_status(self, *, stage: str, error: str = "") -> None:
        self._last_command_error = error
        self._publish_status(stage, error)

    def _write_status(self, payload: dict) -> None:
        try:
            stale_after = max(5.0, float(self._status_interval_sec or 5) * 3.0)
            record_trader_status(payload, source="trading_bot", stale_after_sec=stale_after)
        except Exception as e:
            self.log.debug(f"Failed recording trading status metrics: {e}")

        if self.status_path and bool(getattr(Config, "TRADING_STATUS_FILE_FALLBACK_ENABLED", True)):
            try:
                self._write_json_atomic(self.status_path, payload)
            except Exception as e:
                self.log.warning(f"Failed writing trading status file: {e}")

        if self.redis_client:
            try:
                redis_prefix = str(getattr(Config, "REDIS_PREFIX", "elara:") or "elara:")
                redis_key = str(
                    getattr(Config, "TRADING_STATUS_KEY", trader_status_key(redis_prefix))
                    or trader_status_key(redis_prefix)
                ).strip()
                self.redis_client.set(redis_key, json.dumps(payload))
            except Exception as e:
                self.log.debug(f"Failed writing trading status to Redis: {e}")

    def _reject(self, command: dict, reason: str) -> bool:
        self._mark_command_execution_status(command, "rejected", {"reason": reason})
        self._emit_order_event("ORDER_REJECTED", command, {"reason": reason})
        record_exchange_order_event(
            exchange=self._exchange_label(), symbol=str(command.get("symbol") or ""),
            side=str(command.get("side") or ""), status="rejected",
        )
        self._write_command_status(stage="limit_order_rejected", error=reason)
        return False

    async def _process_limit_order_command(self, command: dict, reason: str) -> bool:
        if self._control_state != "active" or not self._ready or self._credential_reload_pending:
            return await run_blocking_io(self._reject, command, "trader blocked or not ready")
        if str(self.config.MODE).lower() != self._mode:
            return await run_blocking_io(self._reject, command, "mode change requires restart")
        symbol = str(command.get("symbol") or "").strip()
        side = str(command.get("side") or "").strip().lower()
        try:
            amount = Decimal(str(command.get("amount")))
            price = Decimal(str(command.get("price")))
        except (ArithmeticError, ValueError):
            return await run_blocking_io(self._reject, command, "invalid amount/price")
        if (not symbol or side not in {"buy", "sell"} or
                any(not n.is_finite() or n <= 0 or abs(n.adjusted()) > 100 for n in (amount, price))):
            return await run_blocking_io(self._reject, command, "invalid order payload")
        command.update(symbol=symbol, side=side, amount=str(amount), price=str(price))
        if self._mode == "paper":
            return await run_blocking_io(self._submit_paper_order, command)

        if self._mode != "live" or self.simulation_fallback or not self.connector.async_exchange:
            return await run_blocking_io(self._reject, command, "live exchange connector unavailable")
        try:
            qty, px = self.connector.prepare_limit_order(symbol, amount, price, side)
        except Exception:
            return await run_blocking_io(self._reject, command, "invalid market, precision or order limits")
        exchange = self._exchange_label()
        started = time.perf_counter()
        try:
            order = await self.connector.async_exchange.create_limit_order(
                symbol, side, qty, px, params={"clientOrderId": command["client_order_id"]},
            )
            if not isinstance(order, dict) or not order.get("id"):
                raise ValueError("missing exchange order ID")
            updates = self._order_updates(order, is_sell=side == "sell")
        except (Exception, asyncio.CancelledError) as exc:
            # A timeout can happen after the exchange accepted the request. Do
            # not resubmit or let new entries proceed until reconciliation.
            record_exchange_latency(exchange=exchange, operation="create_limit_order", symbol=symbol,
                                    duration_sec=time.perf_counter() - started, status="error")
            self.log.warning("Exchange order outcome unknown (%s)", type(exc).__name__)
            await run_blocking_io(self._record_unknown_order, command)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False
        record_exchange_latency(exchange=exchange, operation="create_limit_order", symbol=symbol,
                                duration_sec=time.perf_counter() - started, status="ok")
        return await run_blocking_io(self._persist_exchange_order, command, reason, order, updates, qty, px)

    def _submit_paper_order(self, command):
        symbol, side = command["symbol"], command["side"]
        try:
            result = self.paper.submit_limit(command)
        except ValueError as exc:
            return self._reject(command, str(exc))
        except Exception:
            self._set_block("paper_account_error")
            return self._reject(command, "paper account unavailable")
        status = result["status"]
        self._mark_command_execution_status(command, status, result)
        self._emit_order_event("ORDER_SIMULATED", command, result)
        record_exchange_order_event(exchange="paper", symbol=symbol, side=side, status=status)
        self._write_command_status(stage=f"paper_limit_order_{status}")
        return status in {"open", "partially_filled", "filled"}

    def _record_unknown_order(self, command):
        self._set_block("order_reconciliation_required")
        self._mark_command_execution_status(command, "unknown", {"reason": self._control_reason})
        self._emit_order_event("ORDER_UNKNOWN", command, {"client_order_id": command["client_order_id"]})
        self._write_command_status(stage="limit_order_unknown", error=self._control_reason)

    def _persist_exchange_order(self, command, reason, order, updates, qty, px):
        symbol, side = command["symbol"], command["side"]
        exchange = self._exchange_label()
        order_id = str(order["id"])
        status = updates["exchange_order_status"]
        if status in {"rejected", "expired", "canceled", "cancelled"} and not updates.get("current_size"):
            return self._reject(command, f"exchange {status}: {order_id}")
        detail = {
            "symbol": symbol, "side": side, "amount": str(qty), "price": str(px),
            "exchange_order_id": order_id, "exchange_order_status": status,
            "client_order_id": command["client_order_id"], "execution_id": command["execution_id"],
        }
        self._mark_command_execution_status(command, "submitted", detail)
        self._emit_order_event("ORDER_SUBMITTED", command, detail)
        record_exchange_order_event(exchange=exchange, symbol=symbol, side=side, status="submitted")
        try:
            trade_id = self.db_manager.create_new_trade({
                "symbol": symbol, "direction": "LONG" if side == "buy" else "SELL",
                "status": "PENDING", "entry_price": px, "initial_size": qty, "current_size": Decimal(0),
                "entry_reason": reason or str(command.get("source") or "limit_order"),
                "exchange_order_id": order_id, **updates,
            })
        except Exception:
            trade_id = None
        if not trade_id:
            self._set_block("submitted_order_not_persisted")
            self._write_command_status(stage="limit_order_submitted", error=self._control_reason)
            return False
        if hasattr(self.db_manager, "log_trade_update"):
            self.db_manager.log_trade_update({
                "trade_id": trade_id, "event_type": "limit_order_submitted",
                "message": "Limit order submitted to exchange", "detail": json.dumps(detail, sort_keys=True),
                "timestamp": datetime.now(timezone.utc).replace(tzinfo=None),
            })
        self._write_command_status(stage="limit_order_submitted")
        return True

    def _set_block(self, reason: str, *, watchdog: bool = False) -> bool:
        self._control_state = "blocked"
        self._control_changed_at = time.time()
        self._control_reason = reason
        self._watchdog_block = watchdog
        if self._control_path:
            try:
                self._write_json_atomic(self._control_path, {
                    "state": "blocked", "reason": reason, "changed_at": self._control_changed_at,
                })
            except OSError:
                self.log.error("Trading remains blocked but control state could not be persisted")
                return False
        return True

    def _restore_block(self):
        if not self._control_path:
            return
        try:
            with open(self._control_path, encoding="utf-8") as f:
                saved = json.load(f)
        except FileNotFoundError:
            return
        except (ValueError, OSError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        if not math.isfinite(self._to_float(saved.get("changed_at"), float("nan"))):
            saved = {}
        self._control_changed_at = float(saved.get("changed_at", time.time()))
        if saved.get("state") != "active":
            # A restarted process cannot infer that a previous outage is over.
            self._control_state = "blocked"
            self._watchdog_block = False
            self._control_reason = str(saved.get("reason") or "restored_block")

    async def setup(self):
        async with self._order_lock:
            self._ready = False
            await run_blocking_io(self._restore_block)
            self.last_setup_error = ""
            try:
                await run_blocking_io(self._refresh_runtime_settings, force=True)
                if str(self.config.MODE).lower() != self._mode:
                    raise ValueError("mode change requires restart")
                if self._mode == "live":
                    if not all(str(getattr(self.config, key, "") or "").strip() for key in ("API_KEY", "API_SECRET")):
                        self.last_setup_error = "live mode requires API_KEY and API_SECRET"
                        raise ValueError(self.last_setup_error)
                    if not self.db_manager or not all(callable(getattr(self.db_manager, name, None)) for name in (
                        "claim_trade_execution", "mark_trade_execution_status", "create_new_trade",
                    )):
                        self.last_setup_error = "live mode requires execution journal"
                        raise ValueError(self.last_setup_error)
                    self._credential_reload_pending = True
                    if not await self._maybe_reload_exchange_credentials():
                        self.last_setup_error = "live exchange readiness failed"
                        raise RuntimeError(self.last_setup_error)
                elif self._mode == "paper":
                    if self.paper is None:
                        from skills.advanced.trading.paper_session import PaperSession
                        self.paper = await run_blocking_io(PaperSession.from_config, self.config)
                    self._credential_reload_pending = False
                    await run_blocking_io(self.paper.metrics)
                    if self._control_state == "blocked":
                        await run_blocking_io(self.paper.cancel_all)
                elif self._mode != "backtest":
                    self.last_setup_error = "unsupported trading mode"
                    raise ValueError(self.last_setup_error)
                self._ready = True
                await run_blocking_io(self._write_command_status, stage="ready")
                return True
            except asyncio.CancelledError:
                self._ready = False
                await self.connector.close_connection()
                await run_blocking_io(self._publish_status, "setup_cancelled")
                raise
            except Exception as exc:
                self._ready = False
                await self.connector.close_connection()
                self.last_setup_error = self.last_setup_error or f"trader setup failed ({type(exc).__name__})"
                await run_blocking_io(self._write_command_status, stage="setup_failed", error=self.last_setup_error)
                return False

    async def process_market(self, state):
        async with self._order_lock:
            if not self._ready or self._mode != "paper" or str(self.config.MODE).lower() != self._mode:
                raise RuntimeError("market replay requires a ready paper trader")
            return await run_blocking_io(self._process_paper_market, state)

    def _process_paper_market(self, state):
        result = self.paper.process_market(state, allow_entries=self._control_state == "active")
        for fill in result.get("fills", []):
            if fill.get("reason") == "limit":
                self._mark_command_execution_status(fill, fill["status"], fill)
            self._emit_order_event("PAPER_FILL", fill, fill)
        # The daemon's periodic heartbeat and shutdown snapshot cover fast CSV
        # replay. Every order, fill and market event still persists above.
        if not self._running or getattr(self.config, "PAPER_FEED", "off") != "csv":
            self._publish_status("running" if self._control_state == "active" else "blocked")
        return result

    async def process_watchdog_command(self, command: dict):
        # Ownership comes from the local watcher, never from command fields.
        async with self._order_lock:
            if self._control_state == "blocked" and not self._watchdog_block:
                return False
            return await self._process_command(command, watchdog=True)

    async def process_command(self, command: dict | str):
        async with self._order_lock:
            return await self._process_command(dict(command) if isinstance(command, dict) else {"cmd": command})

    async def _process_command(self, command: dict, *, watchdog: bool = False):
        cmd = str(command.get("cmd") or "").strip().lower()
        reason = str(command.get("reason") or "").strip()
        self._last_command = cmd
        if cmd in {"resume", "limit_order"} and "ts" in command:
            # Delayed IPC messages must not undo a newer manual stop or
            # release orders left over from the previous trading session.
            timestamp = self._to_float(command["ts"], float("nan"))
            if not math.isfinite(timestamp) or timestamp < self._control_changed_at:
                return False
        if cmd in {"block", "stop", "flatten", "resume"}:
            return await run_blocking_io(self._control_command, command, cmd, reason, watchdog)
        if cmd != "limit_order":
            return False
        identity = self._command_identity(command)
        if not await run_blocking_io(self._claim_command_identity, command):
            return self._ready and self._control_state == "active" and identity in self._accepted_commands
        self._ensure_trade_command_ids(command, identity)
        accepted = await self._process_limit_order_command(command, reason)
        if accepted:
            self._accepted_commands.add(identity)
        return accepted

    def _control_command(self, command, cmd, reason, watchdog):
        if cmd in {"block", "stop", "flatten"}:
            persisted = self._set_block(reason or cmd, watchdog=watchdog)
            if self._mode == "paper" and self.paper is not None:
                try:
                    for order in self.paper.cancel_all():
                        self._mark_command_execution_status(order, "cancelled", order)
                    if cmd == "flatten":
                        if not self._ready:
                            raise RuntimeError("paper session not ready")
                        if not any(command.get(k) for k in ("command_id", "execution_id", "decision_id")):
                            command["command_id"] = str(uuid.uuid4())
                        self._ensure_trade_command_ids(command, self._command_identity(command))
                        result = self.paper.flatten(command)
                        if result.get("status") != "flattened" or self.paper.metrics().get("open_positions") != 0:
                            raise RuntimeError("paper positions remain open")
                        self._emit_order_event("PAPER_FLATTENED", command, result)
                except Exception as exc:
                    self._write_command_status(stage=f"{cmd}_failed", error=f"paper {cmd} failed ({type(exc).__name__})")
                    return False
            elif cmd == "flatten":
                # Wallet assets may be unrelated to this daemon. The trade log
                # cannot establish current net, account-scoped ownership.
                self._write_command_status(stage="flatten_failed", error="flatten unavailable, verify positions manually")
                return False
            self._write_command_status(stage="flattened" if cmd == "flatten" else "blocked",
                                       error="" if persisted else "control state persistence failed")
            return persisted
        if cmd == "resume":
            if not self._ready or self._credential_reload_pending or (watchdog and not self._watchdog_block):
                return False
            if self._control_state == "active":
                return True
            changed_at = time.time()
            if self._control_path:
                try:
                    self._write_json_atomic(self._control_path, {"state": "active", "changed_at": changed_at})
                except OSError:
                    self._write_command_status(stage="blocked", error="control state persistence failed")
                    return False
            self._control_state = "active"
            self._control_changed_at = changed_at
            self._control_reason = ""
            self._watchdog_block = False
            self._write_command_status(stage="running")
            return True

    def _publish_status(self, stage, error=None):
        # Serialize snapshot + publication on worker threads. A slow heartbeat
        # must not hold the order lock while an operator tries to stop entries.
        with self._status_lock:
            if stage == "running" and self._control_state != "active":
                stage = "blocked"
            self._write_status(self._build_status_payload(
                is_running=self._running, setup_stage=stage,
                setup_error=self.last_setup_error if error is None else error,
            ))

    async def run_live(self):
        async with self._order_lock:
            if not self._ready or self._running:
                raise RuntimeError("trader must be ready and idle")
            self._running = True
        try:
            while self._running:
                async with self._order_lock:
                    if not self._running:
                        break
                    await run_blocking_io(self._refresh_runtime_settings, force=False)
                    if self._credential_reload_pending:
                        self._ready = await self._maybe_reload_exchange_credentials()
                        self.last_setup_error = "" if self._ready else "exchange credential reload failed"
                if self._ready:
                    await self._sync_open_orders_with_exchange(force=False)
                if self._running:
                    stage = "running" if self._ready else "exchange_unavailable"
                    await run_blocking_io(self._publish_status, stage)
                await asyncio.sleep(self._status_interval_sec)
        except Exception as e:
            self.last_setup_error = f"trader loop failed ({type(e).__name__})"
            raise
        finally:
            async with self._order_lock:
                if self._running:  # An explicit shutdown already published its final status.
                    self._running = False
                    self._ready = False
                    await run_blocking_io(self._publish_status, "runtime_error" if self.last_setup_error else "stopped")

    async def shutdown(self):
        async with self._order_lock:
            self._running = False
            self._ready = False
            await self.connector.close_connection()
            await run_blocking_io(self._publish_status, "shutdown")
        return True
