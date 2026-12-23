"""Read-only explanations of a paper decision using its original recorded evidence.

No model or strategy is run again. The signal, the gate verdict and the broker's
receipt describe different stages and can legitimately have different outcomes.
"""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite

from trading_core.coordination.paper_audit import PaperDecisionReplay


def _text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _number(value, *, fraction=False):
    if type(value) not in (int, float) or (isinstance(value, float) and not isfinite(value)):
        return None
    return value if not fraction or 0 <= value <= 1 else None


def _gate(event):
    approved = event.get("approved")
    return {"approved": approved if isinstance(approved, bool) else None, "reason": _text(event.get("reason"))}


def _reasons(*groups):
    """Preserve the first occurrence of each recorded reason code."""
    return list(
        dict.fromkeys(
            text
            for group in groups
            for item in (group if isinstance(group, (tuple, list)) else (group,))
            if (text := _text(item))
        )
    )


def _factors(reasoning):
    components = reasoning.get("components")
    if not isinstance(components, (list, tuple)):
        return []
    return [
        {
            "source": _text(item.get("source")),
            "verdict": _text(item.get("verdict")),
            "confidence": _number(item.get("confidence"), fraction=True),
            "reasons": _reasons(item.get("reasons")),
        }
        for item in components
        if isinstance(item, Mapping)
    ]


def _outcome(report, decision, reasoning):
    signal = report["signal"]
    status = decision.get("status")
    if signal == "hold" and status == "hold":
        return "hold"
    if any(
        decision.get(f"{gate}_approved") is not None
        and report[gate]["approved"] is not None
        and decision[f"{gate}_approved"] is not report[gate]["approved"]
        for gate in ("risk", "governance")
    ):
        return "incomplete"
    if (
        str(status).startswith("blocked_")
        or report["risk"]["approved"] is False
        or report["governance"]["approved"] is False
        or reasoning.get("approved") is False
    ):
        return "blocked"
    # The governor can permit a protective exit in red mode without an entry risk assessment.
    if (
        report["governance"]["approved"] is True
        and reasoning.get("approved") is True
        and reasoning.get("action") == signal
    ):
        if status == "exit_requested" and signal == "exit":
            return "approved"
        if status == "ready" and signal in ("enter_long", "enter_short") and report["risk"]["approved"] is True:
            return "approved"
    return "incomplete"


def _explain(reason):
    messages = {
        "ema_fast_above_slow": "The fast EMA was above the slow EMA.",
        "ema_fast_below_slow": "The fast EMA was below the slow EMA.",
        "trend_entry_conditions_not_met": "The trend entry conditions were unmet.",
        "trend_position_held": "The strategy kept the existing position open.",
        "trend_long_exit_macd_flip": "MACD momentum turned negative.",
        "trend_long_exit_reversal": "The strategy detected a reversal or an overbought signal.",
        "operator_state_blocked": "The operator gate prevented new entries.",
        "new_entries_disabled": "New entries were disabled.",
        "objective_block=preserve_capital": "The signal fell below the capital preservation confidence threshold.",
        "confidence_below_min_entry": "Signal confidence fell below the entry threshold.",
        "position_already_open": "The account already held a position.",
    }
    key, _, value = reason.partition("=")
    if key == "temporal_loss_streak_block" and value.isdecimal():
        return f"The strategy paused entries after {value} consecutive losses."
    if key in ("liquidity_blocked", "volatility_blocked") and value:
        return f"The governor flagged {value} {key.split('_')[0]}."
    return messages.get(reason, f"The engine recorded “{reason.replace('_', ' ')}”.")


def _blocking_reason(report, fallback):
    # Older audits can list supporting indicators as constraints. Prefer
    # evidence from the component that actually vetoed the entry.
    veto_reasons = {
        reason for factor in report["factors"] if factor["verdict"] == "block" for reason in factor["reasons"]
    }
    constraints = report["constraints"]
    return next((reason for reason in constraints if reason in veto_reasons), next(iter(constraints), fallback))


def _summary(report, decision, execution):
    outcome = report["outcome"]
    subject = report["symbol"] or "instrument"
    action = {"enter_long": "long entry", "enter_short": "short entry", "exit": "exit"}.get(report["signal"], "signal")
    risk, governance = report["risk"], report["governance"]
    reason = None
    if outcome == "incomplete":
        sentence = f"The audit for {subject} lacks a consistent decision and gate verdicts."
    elif outcome == "hold":
        sentence = f"The strategy chose to hold {subject}."
        reason = next(iter(_reasons(decision.get("reasons"))), None)
    elif outcome == "approved":
        sentence = f"The engine approved the {subject} {action}."
        reason = next(iter(_reasons(decision.get("reasons"))), None)
        if risk["size_pct"] is not None:
            sentence += f" Risk allowed {risk['size_pct']:.2%} of equity."
    elif risk["approved"] is False:
        sentence = f"Risk blocked the {subject} {action}."
        reason = risk["reason"]
        if reason == "drawdown_limit_reached" and risk["current_drawdown_pct"] is not None:
            sentence += f" Drawdown of {risk['current_drawdown_pct']:.2f}% met or exceeded the limit."
            reason = None
    elif governance["approved"] is False:
        sentence = f"Governance blocked the {subject} {action}."
        reason = _blocking_reason(report, governance["reason"])
    else:
        sentence = f"The engine blocked the {subject} {action}."
        reason = _blocking_reason(report, _text(decision.get("status")))
    if reason:
        sentence += " " + _explain(reason)

    status = report["execution_status"]
    if not execution:
        return sentence + " No execution receipt was recorded."
    if outcome in {"hold", "blocked"}:
        return sentence + " A receipt conflicts with this decision. Review the audit."
    if status == "paper_rejected" and (detail := _text(execution.get("detail"))):
        return sentence + f" The paper broker rejected the order ({detail})."
    if status:
        return sentence + f" Recorded order status is {status.removeprefix('paper_').replace('_', ' ')}."
    return sentence + " The receipt lacks an order status."


def build_decision_report(replay: PaperDecisionReplay) -> dict[str, object]:
    """Summarize an audit snapshot. Confidence, size and budget are fractions.

    Drawdown and exposure are in percentage points. A missing risk event has an unknown
    verdict, since holds and exits default to risk_approved=False on the record.
    """
    trusted = replay.integrity_ok and replay.found
    decision = (replay.decision or {}) if trusted else {}
    reasoning = decision.get("reasoned_decision")
    reasoning = reasoning if isinstance(reasoning, Mapping) else {}
    market = (replay.market_data or {}) if trusted else {}
    risk = (replay.risk or {}) if trusted else {}
    governance = (replay.governance or {}) if trusted else {}
    execution = (replay.execution or {}) if trusted else {}
    report: dict[str, object] = {
        "trace_id": replay.trace_id,
        "integrity_ok": replay.integrity_ok,
        "integrity_reason": replay.integrity_reason,
        "strategy_id": _text(decision.get("strategy_id")),
        "symbol": _text(decision.get("symbol")),
        "market_timestamp": _text(market.get("timestamp")),
        "signal": _text(decision.get("decision")),
        "confidence": _number(decision.get("confidence"), fraction=True),
        "final_confidence": _number(reasoning.get("confidence"), fraction=True),
        "regime": _text(reasoning.get("regime")),
        "trend": _text(market.get("trend")),
        "liquidity": _text(market.get("liquidity")),
        "volatility": _text(market.get("volatility")),
        "risk": {
            **_gate(risk),
            "size_pct": _number(risk.get("size_pct"), fraction=True),
            "risk_budget_pct": _number(risk.get("risk_budget_pct"), fraction=True),
            "current_drawdown_pct": _number(decision.get("current_drawdown_pct")),
            "exposure_pct": _number(market.get("exposure_pct")),
            "stop_loss": _number(risk.get("stop_loss")),
            "take_profit": _number(risk.get("take_profit")),
        },
        "governance": {**_gate(governance), "mode": _text(governance.get("mode"))},
        "constraints": _reasons(reasoning.get("constraints")),
        "reasons": _reasons(
            decision.get("reasons"),
            risk.get("reason"),
            risk.get("reasons"),
            governance.get("reason"),
            governance.get("reasons"),
            reasoning.get("reasons"),
        ),
        "factors": _factors(reasoning),
        "execution_id": _text(execution.get("execution_id")),
        "execution_status": _text(execution.get("status")),
    }
    if not replay.integrity_ok:
        report.update(outcome="unverified", summary="The audit failed its integrity check. Decision details withheld.")
    elif not replay.found:
        report.update(outcome="not_found", summary="No decision was recorded for this trace.")
    else:
        report["outcome"] = _outcome(report, decision, reasoning)
        report["summary"] = _summary(report, decision, execution)
    return report
