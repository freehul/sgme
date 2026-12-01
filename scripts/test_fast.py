# -*- coding: utf-8 -*-
"""test_fast.py：按关键词/改动文件快速跑相关模块测试（避免每次提交全量 pytest）。

用法（在项目根任意位置）：
    python scripts/test_fast.py <关键词...>   # 匹配 tests/ 下文件名（如 wiki、mcp、ideas）
    python scripts/test_fast.py               # 按 git diff HEAD 自动推导改动文件的测试
    python scripts/test_fast.py --all         # 全量 pytest（里程碑/发布/跨模块重构用）

设计（2026-08-13 用户定分档）：
- 常规改动：相关模块测试秒级验证，够绿即提交
- 全量：仅里程碑/发布/跨模块重构后跑（约 10 分钟，零 LLM/网络消耗）
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根
TESTS_DIR = os.path.join(BASE, "tests")
# 路径中无信息量的目录名，不作为关键词
_STOPWORDS = {"sgme", "server", "operations", "data", "engine", "adapters", "tests", "scripts", "wiki"}


def derive_keywords() -> tuple[set[str], list[str]]:
    """从 git diff HEAD 的改动文件推导关键词。"""
    out = subprocess.run(
        ["git", "diff", "HEAD", "--name-only"], capture_output=True, text=True, cwd=BASE
    ).stdout
    files = [l for l in out.splitlines() if l.strip()]
    kws: set[str] = set()
    for f in files:
        if f.startswith("docs/") or not f.endswith(".py"):
            continue
        base = os.path.basename(f)
        kws.add(re.sub(r"\.py$", "", base))
        parts = re.split(r"[/\\]", f)
        for p in parts[:-1]:
            if p and p not in _STOPWORDS:
                kws.add(p)
    return kws, files


def find_tests(kws: set[str]) -> list[str]:
    """在 tests/ 下按文件名子串匹配（关键词长度 ≥2 防误匹配）。"""
    kws = {k.lower() for k in kws if len(k) >= 2}
    if not kws:
        return []
    matched: set[str] = set()
    for tf in sorted(os.listdir(TESTS_DIR)):
        if not (tf.startswith("test_") and tf.endswith(".py")):
            continue
        low = tf.lower()
        if any(k in low for k in kws):
            matched.add(os.path.join(TESTS_DIR, tf))
    return sorted(matched)


def _parse_junit_counts(path: str) -> tuple[int, int] | None:
    """解析 pytest junitxml：返回 (passed, failed)；文件缺失/损坏 → None。

    passed 排除 skipped；failed = failures + errors（与「跑了几个失败」同口径）。
    """
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
    if not suites:
        return None

    def _sum(attr: str) -> int:
        total = 0
        for suite in suites:
            try:
                total += int(suite.get(attr, "0"))
            except ValueError:
                pass
        return total

    failed = _sum("failures") + _sum("errors")
    passed = max(_sum("tests") - failed - _sum("skipped"), 0)
    return passed, failed


def _parse_summary_counts(out: str) -> tuple[int, int] | None:
    """兜底解析 pytest summary 行（如 ``4 passed, 1 warning in 1.88s``）。"""
    for line in reversed(out.splitlines()):
        text = line.strip().strip("=").strip()
        if " in " not in text:
            continue
        m_passed = re.search(r"(\d+) passed\b", text)
        m_failed = re.search(r"(\d+) failed\b", text)
        m_errors = re.search(r"(\d+) errors?\b", text)
        if not (m_passed or m_failed or m_errors):
            continue
        passed = int(m_passed.group(1)) if m_passed else 0
        failed = (int(m_failed.group(1)) if m_failed else 0) + (
            int(m_errors.group(1)) if m_errors else 0
        )
        return passed, failed
    return None


def main() -> None:
    args = sys.argv[1:]
    os.chdir(BASE)

    if "--all" in args:
        print("全量 pytest（约 10 分钟，零 LLM/网络）...")
        sys.exit(subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=BASE).returncode)

    if args:
        kws = set(args)
    else:
        kws, files = derive_keywords()
        if not files:
            print("工作区无 git diff HEAD 改动，跳过 pytest")
            return
        print("改动文件:", ", ".join(files))

    matched = find_tests(kws)
    if not matched:
        print(f"关键词 {sorted(kws)} 未匹配到测试文件（纯文档/配置改动？），跳过 pytest")
        return
    print(f"关键词: {sorted(kws)}")
    print("匹配测试:", ", ".join(os.path.relpath(m, BASE) for m in matched))
    # 计数口径（T-467）：junitxml 精确计数优先，summary 行兜底——原
    # out.count(".") 会把警告文本/路径里的句点也算成 passed。
    with tempfile.TemporaryDirectory(prefix="sgme-test-fast-") as tmpdir:
        junit_path = os.path.join(tmpdir, "pytest.xml")
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", f"--junitxml={junit_path}"] + matched,
            cwd=BASE,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        counts = _parse_junit_counts(junit_path)
    out = proc.stdout + proc.stderr
    if counts is None:
        counts = _parse_summary_counts(out)
    if counts is None:
        print("结果: 计数解析失败（junitxml 与 summary 均不可用）")
        print(out)
        sys.exit(proc.returncode)
    passed, fails = counts
    print(f"结果: {passed} passed / {fails} failed / exit={proc.returncode}")
    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()
