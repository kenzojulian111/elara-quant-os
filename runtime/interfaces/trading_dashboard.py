"""Read-only projection of the daemon's paper account and verified execution history."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

from trading_core.coordination.event_ledger import EventLedger
from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.execution.paper_broker import PaperBroker


def trading_health(config, status):
    status = status or {}
    mode = str(config.TRADING_MODE).lower()
    if mode not in {"paper", "live"} or str(status.get("mode", mode)).lower() != mode:
        mode = "unknown"
    try:
        stamp = datetime.fromisoformat(status["ts"])
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        stale = not (-5 <= age <= max(10, int(getattr(config, "TRADING_STATUS_MAX_AGE_SEC", 120))))
    except (TypeError, KeyError, ValueError):
        stale = True
    running = status.get("is_running") is True
    ready = running and status.get("ready") is True and not status.get("setup_error")
    stale = stale or bool(status.get("stale")) or mode == "unknown"
    trader = "unavailable" if stale else "running" if ready else "starting" if running else "stopped"
    if not stale and status.get("setup_error"):
        trader = "error"
    exchange = "unavailable"
    if mode == "paper":
        exchange = "simulated"
    elif ready and not stale and not status.get("simulation_fallback"):
        exchange = "clock drift" if status.get("exchange_time_drift_high") else "ready"
    blocked = None
    if not stale and status.get("control_state") in {"active", "blocked"}:
        blocked = status["control_state"] == "blocked" or bool(status.get("global_risk_blocked"))
    return mode, dict(
        trader=trader,
        exchange=exchange,
        stale=stale,
        blocked=blocked,
        feed=status.get("paper_feed") if mode == "paper" else None,
    )


def _account(path: Path):
    if not path.is_file():
        return {}
    state = PaperBroker(path).snapshot(require_existing=True)
    positions = []
    for symbol, p in state["positions"].items():
        positions.append(
            {
                "symbol": symbol,
                "amount": p["amount"],
                "avg_price": p["avg_price"],
                "mark_price": p["mark_price"],
                "unrealized_pnl": p["amount"] * p["mark_price"] - p["cost"],
            }
        )
    pending = [o for o in state["orders"].values() if o["status"] in {"open", "partially_filled"}]
    fields = ("equity", "initial_cash", "cash", "available_cash", "realized_pnl", "unrealized_pnl", "fees")
    account = {key: state[key] for key in fields}
    equity = account["equity"]
    account.update(
        order_count=len(state["orders"]),
        net_pnl=equity - account["initial_cash"],
        drawdown_pct=max(0.0, 100 * (1 - equity / state["peak_equity"])),
        exposure_pct=100 * (equity - account["cash"]) / equity if equity else None,
    )
    symbols = set(state["timestamps"]) | {o["symbol"] for o in state["orders"].values()}
    if len(symbols) > 1:
        raise ValueError("expected single instrument paper account")
    symbol = next(iter(symbols), None)
    return dict(
        account=account,
        positions=positions,
        pending_orders=pending,
        symbol=symbol,
        as_of=state["timestamps"].get(symbol),
    )


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class TradingDashboard:
    """Cache only one bounded audit view per app. Read health and account on each request."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stamp = None
        self._summary = None

    def summary(self, config, limit=20):
        path = Path(config.root_path) / config.PAPER_LEDGER_PATH
        with self._lock:
            stamp = _stamp(path)
            if not stamp or not stamp[2]:
                return dict(integrity_ok=None, decisions=[], history=[], strategies=[])
            if self._stamp != stamp:
                repo = PaperAuditRepository(EventLedger(str(path), read_only=True))
                self._summary = repo.summary(200)
                self._stamp = stamp
            return {**self._summary, "decisions": self._summary["decisions"][:limit]}

    def snapshot(self, config, status):
        mode, health = trading_health(config, status)
        result = dict(
            mode=mode,
            health=health,
            symbol=None,
            as_of=None,
            account=None,
            positions=[],
            pending_orders=[],
            history=[],
            strategies=[],
            decisions=[],
            integrity_ok=None,
        )
        if mode == "paper":
            result.update(self.summary(config))
            result.update(_account(Path(config.root_path) / config.PAPER_ACCOUNT_PATH))
            if result["history"]:
                last = result["history"][-1]
                if result["symbol"] and result["symbol"] != last["symbol"]:
                    raise ValueError("paper ledger and account symbols disagree")
                result["symbol"] = last["symbol"]
                result["as_of"] = result["as_of"] or last["timestamp"]
        return result
