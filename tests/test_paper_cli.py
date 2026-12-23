import json
import sys

from scripts import replay_paper_decision, run_paper_mvp


def test_cli_returns_latest_hold_and_replays_without_writes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    csv = tmp_path / "market.csv"
    csv.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2025-01-01T00:00:00Z,100,101,99,100,100\n"
        "2025-01-01T00:01:00Z,100,102,99,101,150\n"
    )
    monkeypatch.setattr(sys, "argv", ["run_paper_mvp.py", str(csv)])
    assert run_paper_mvp.main() == 0
    result = json.loads(capsys.readouterr().out)
    trace = result["latest_trace_id"]
    assert trace and result["orders_submitted"] == 0
    ledger = tmp_path / "runtime/replay_ledger.jsonl"
    account = tmp_path / "runtime/replay_account.json"
    before = ledger.read_bytes(), account.read_bytes()

    monkeypatch.setattr(sys, "argv", ["replay_paper_decision.py", trace, "--report"])
    assert replay_paper_decision.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["integrity_ok"] and report["trace_id"] == trace
    assert report["market_timestamp"] == "2025-01-01T00:01:00+00:00"
    assert report["outcome"] == "hold"
    assert (ledger.read_bytes(), account.read_bytes()) == before

    ledger.write_bytes(before[0] + b"{truncated")
    assert replay_paper_decision.main() == 2
    assert json.loads(capsys.readouterr().out)["outcome"] == "unverified"


def test_rejected_input_has_no_trace(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    csv = tmp_path / "bad.csv"
    csv.write_text("timestamp,open,high,low,close,volume\n2025-01-01T00:00:00,100,101,99,100,100\n")
    monkeypatch.setattr(sys, "argv", ["run_paper_mvp.py", str(csv)])
    assert run_paper_mvp.main() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["latest_trace_id"] is None
    assert result["status"] == "market_data_rejected"
