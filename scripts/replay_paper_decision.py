from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trading_core.coordination.event_ledger import EventLedger
from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.intelligence.decision_report import build_decision_report
from utils.fast_json import dumps_text


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay an Elara MVP paper decision from its audit trace ID.")
    parser.add_argument("trace_id")
    parser.add_argument("--ledger", default="runtime/replay_ledger.jsonl")
    parser.add_argument("--report", action="store_true", help="Explain the recorded decision without executing it")
    args = parser.parse_args()
    replay = PaperAuditRepository(EventLedger(args.ledger, read_only=True)).replay(args.trace_id)
    print(dumps_text(build_decision_report(replay) if args.report else replay.to_dict()))
    return 0 if replay.found and replay.integrity_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
