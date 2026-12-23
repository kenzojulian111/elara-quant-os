from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Mapping

from trading_core.coordination.event_ledger import EventLedger


@dataclass(frozen=True)
class PaperDecisionReplay:
    trace_id: str
    action_id: str
    integrity_ok: bool
    integrity_reason: str
    market_data: Mapping[str, object] | None
    decision: Mapping[str, object] | None
    risk: Mapping[str, object] | None
    governance: Mapping[str, object] | None
    execution: Mapping[str, object] | None

    @property
    def found(self) -> bool:
        return self.decision is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "trace_id": self.trace_id,
            "action_id": self.action_id,
            "found": self.found,
            "integrity_ok": self.integrity_ok,
            "integrity_reason": self.integrity_reason,
            "market_data": self.market_data,
            "decision": self.decision,
            "risk": self.risk,
            "governance": self.governance,
            "execution": self.execution,
        }


class PaperAuditRepository:
    """Build read models only from the exact records checked by the ledger."""

    def __init__(self, ledger: EventLedger):
        self.ledger = ledger

    def replay(self, trace_id: str) -> PaperDecisionReplay:
        trace_id = str(trace_id or "").strip()
        events = {}
        last_market = None
        fills = []

        def collect(record):
            nonlocal last_market
            kind, data = record["event_type"], record["payload"]
            if kind == "market_data":
                last_market = data
            if (
                trace_id
                and record.get("trace_id") == trace_id
                and kind
                in {
                    "decision",
                    "risk",
                    "governance",
                    "execution",
                    "market_data",
                }
            ):
                events[kind] = data
                if kind == "decision" and last_market and last_market.get("action_id") == data.get("action_id"):
                    events["market_data"] = last_market
            execution = events.get("execution")
            if execution and execution.get("execution_id") == record.get("correlation_id"):
                if kind == "paper_fill":
                    fills.append(data)
                    execution["status"] = "paper_" + data["status"]
                elif kind == "paper_cancel":
                    execution["status"] = "paper_cancelled"

        ok, reason = self.ledger.scan_verified(collect)
        if not ok:
            events.clear()
        if "execution" in events:
            events["execution"]["fills"] = fills
        return PaperDecisionReplay(
            trace_id=trace_id,
            action_id=str(events.get("decision", {}).get("action_id") or ""),
            integrity_ok=ok,
            integrity_reason=reason,
            market_data=events.get("market_data"),
            decision=events.get("decision"),
            risk=events.get("risk"),
            governance=events.get("governance"),
            execution=events.get("execution"),
        )

    def recent_rows(self, limit: int = 20) -> list[dict[str, object]]:
        return self.summary(limit)["decisions"]

    def summary(self, limit: int = 20) -> dict:
        """One verified pass. Retain just the requested rows and the last 240 marks."""
        limit = max(1, int(limit))
        rows = OrderedDict()
        orders = {}
        history = deque(maxlen=240)
        strategies = {}
        last_market = None

        def stats(name):
            return strategies.setdefault(
                name,
                {
                    "strategy_id": name,
                    "decisions": 0,
                    "fills": 0,
                    "realized_pnl": 0.0,
                    "fees": 0.0,
                },
            )

        def collect(record):
            nonlocal last_market
            kind, data = record["event_type"], record["payload"]
            trace = record.get("trace_id") or data.get("trace_id")
            if kind == "market_data":
                last_market = data
            elif kind == "paper_mark":
                # A flatten can revalue the account at the same closing price.
                if history and history[-1]["timestamp"] == data["timestamp"]:
                    history.pop()
                history.append(data)
            elif kind == "decision" and trace:
                strategy = data.get("strategy_id") or "unknown"
                stats(strategy)["decisions"] += 1
                reasons = data.get("reasons") or []
                rows[trace] = {
                    "entry_time": data.get("created_at") or record.get("timestamp") or "",
                    "market_timestamp": (
                        last_market.get("timestamp")
                        if last_market and data.get("action_id") and data["action_id"] == last_market.get("action_id")
                        else None
                    ),
                    "symbol": data.get("symbol") or "",
                    "direction": data.get("decision") or "",
                    "status": data.get("status") or "observed",
                    "entry_reason": "; ".join(map(str, reasons[:3])) or "-",
                    "strategy_id": strategy,
                    "confidence": data.get("confidence"),
                    "trace_id": trace,
                    "execution_id": "",
                    "mode": "paper",
                }
                if len(rows) > limit:
                    _, expired = rows.popitem(last=False)
                    orders.pop(expired["execution_id"], None)
            elif kind == "execution" and trace in rows:
                row = rows[trace]
                oid = data.get("execution_id") or ""
                row.update(
                    status=data.get("status") or row["status"], execution_id=oid, mode=data.get("mode") or "paper"
                )
                if oid:
                    orders[oid] = row
            elif kind in {"paper_fill", "paper_cancel"}:
                row = orders.get(record.get("correlation_id"))
                if row:
                    row["status"] = "paper_cancelled" if kind == "paper_cancel" else "paper_" + data["status"]
                if kind == "paper_fill":
                    name = data.get("strategy_id") or (row and row["strategy_id"]) or "unattributed"
                    totals = stats(name)
                    totals["fills"] += 1
                    totals["fees"] += data["fee"]
                    totals["realized_pnl"] += data["realized_pnl"]

        ok, reason = self.ledger.scan_verified(collect)
        if not ok:
            return dict(integrity_ok=False, integrity_reason=reason, decisions=[], history=[], strategies=[])
        for row in rows.values():
            row["entry_reason"] += f" | trace={row['trace_id']}"
            if row["execution_id"]:
                row["entry_reason"] += f" execution={row['execution_id']}"
        return dict(
            integrity_ok=True,
            integrity_reason=reason,
            decisions=list(reversed(rows.values())),
            history=list(history),
            strategies=list(strategies.values()),
        )
