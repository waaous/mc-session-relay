from __future__ import annotations

from pathlib import Path

from mc_relay.self_test import run_self_test


def test_self_test_passes_and_writes_report(tmp_path: Path) -> None:
    report = tmp_path / "self-test.txt"
    assert run_self_test(report) == 0
    text = report.read_text(encoding="utf-8")
    assert "RESULT: OK" in text
    assert "FAIL" not in text
    assert text.count("PASS") == 5
