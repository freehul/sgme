"""tests/test_test_fast_tool.py：scripts/test_fast.py 计数口径回归（T-467）。

原实现用 ``out.count(".")`` 当 passed，警告/路径里的句点会被计入；
现改为解析 pytest junitxml（主）＋ summary 行（兜底）。
"""
from __future__ import annotations

from scripts.test_fast import _parse_junit_counts, _parse_summary_counts


def _write_junit(path, *, tests: int, failures: int, errors: int, skipped: int) -> None:
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<testsuites>"
        f'<testsuite tests="{tests}" failures="{failures}" errors="{errors}" skipped="{skipped}">'
        "</testsuite>"
        "</testsuites>",
        encoding="utf-8",
    )


def test_junit_counts_exclude_skipped(tmp_path):
    """passed = tests - failures - errors - skipped；failed = failures + errors。"""
    p = tmp_path / "junit.xml"
    _write_junit(p, tests=5, failures=1, errors=1, skipped=1)
    assert _parse_junit_counts(str(p)) == (2, 2)


def test_junit_missing_returns_none(tmp_path):
    assert _parse_junit_counts(str(tmp_path / "nope.xml")) is None


def test_summary_counts_all_passed():
    out = "....                                                                     [100%]\n4 passed, 1 warning in 1.88s\n"
    assert _parse_summary_counts(out) == (4, 0)


def test_summary_counts_mixed():
    out = "1 failed, 2 passed, 1 skipped in 0.50s\n"
    assert _parse_summary_counts(out) == (2, 1)


def test_summary_counts_errors_count_as_failed():
    out = "2 passed, 1 error in 0.20s\n"
    assert _parse_summary_counts(out) == (2, 1)
