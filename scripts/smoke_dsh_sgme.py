#!/usr/bin/env python
"""T-526：dsh-sgme 真宿主冒烟（隔离 DSH_HOME + 官方 CLI 安装/启动，不改用户 profile）。

流程：
1. 在临时目录 `npm pack --ignore-scripts` 打包适配器（或 --tarball 复用）；
2. 建临时 DSH_HOME + 临时 HOME，先用官方 CLI 初始化 shipped web profile；
3. `dsh plugin --profile web add file:<tgz>` 走官方安装（不手改 node_modules）；
4. 写入临时规则文件与关闭回环 SGME 端口（http://127.0.0.1:1），启动 `dsh --profile web --no-open --port 0`；
5. 等待固定机读契约标记 state=ok（tools/commands/systemPrompt/context/session-sync 全绿、pending=none）；
6. 校验无 host-contract 降级标记且进程仍存活；清理阶段 kill 的退出码不作为成功判据。

输出脱敏：采集日志时即对 URL token/key/code/password 查询参数、Bearer、Authorization/X-API-Key 做 `<REDACTED>` 替换；
终端失败输出与 --dump-log 都只用脱敏后的行。子进程环境使用最小白名单，不继承 SGME_*/DSH_*/API key/NPM_KEY。

边界：只验证真宿主装载、激活、注册期契约（规则文件强制真实调用 systemPrompt.section）；不调用真实 LLM、不写真实 SGME、不验证首步注入/turn 落盘写链路。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "adapters" / "dsh" / "sgme-bridge"
DSH_CLI_ENV = "SGME_DSH_CLI"
DEFAULT_CLI_TAIL = Path("Programs") / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
REQUIRED_OK_FRAGMENTS = (
    "[dsh-sgme][host-contract] state=ok",
    "ok=tools,commands,systemPrompt,context,session-sync",
    "degraded=none",
    "pending=none",
)
DEGRADED_FRAGMENTS = ("[dsh-sgme][host-contract] state=degraded", "status=degraded")

_URL_SECRET_RE = re.compile(r"(?i)([?&](?:token|key|api_key|apikey|auth|code|password)=)([^&#\s\"']+)")
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9._~+/=-]+)")
_HEADER_SECRET_RE = re.compile(r"(?i)(\b(?:Authorization|X-API-Key|X-Api-Key)\s*[:=]\s*)(?:(Bearer)\s+)?([^\s,;]+)")

_ENV_KEEP = {
    "path", "pathext", "systemroot", "comspec", "windir", "temp", "tmp", "tmpdir",
    "localappdata", "appdata", "programdata", "programfiles", "programfiles(x86)",
    "number_of_processors", "processor_architecture", "os",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "node_extra_ca_certs", "ssl_cert_file", "lang", "lc_all", "term",
}


def redact_line(line: str) -> str:
    """对一行日志做凭据脱敏（由调用方保证所有落盘/打印路径使用）。"""
    line = _URL_SECRET_RE.sub(lambda m: m.group(1) + "<REDACTED>", line)
    # Header first so `Authorization: Bearer x` is consumed as one value; then standalone Bearer tokens.
    line = _HEADER_SECRET_RE.sub(lambda m: m.group(1) + ((m.group(2) + " ") if m.group(2) else "") + "<REDACTED>", line)
    line = _BEARER_RE.sub(lambda m: m.group(1) + "<REDACTED>", line)
    return line


def locate_cli(explicit: str | None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get(DSH_CLI_ENV)
    if env:
        candidates.append(Path(env))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / DEFAULT_CLI_TAIL)
    found = shutil.which("dsh")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def make_env(dsh_home: Path, home_dir: Path) -> dict[str, str]:
    """最小环境白名单；HOME/USERPROFILE 指向临时目录，避免事件队列写真实 ~/.sgme。"""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.lower() in _ENV_KEEP:
            env[k] = v
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["DSH_HOME"] = str(dsh_home)
    # 关闭回环端口：所有 SGME 数据面请求快速失败，绝不触达真实 Gateway
    env["SGME_BASE_URL"] = "http://127.0.0.1:1"
    env["SGME_AGENT_KEY"] = ""
    env["SGME_ADMIN_KEY"] = ""
    env["SGME_DSH_AGENT_KEY"] = ""
    env["SGME_PROJECT_HINT"] = ""
    env["DSH_TELEMETRY_DISABLED"] = "1"
    env["NO_COLOR"] = "1"
    env["CI"] = "true"
    env["npm_config_yes"] = "true"
    return env


def pack_bridge(pack_dir: Path) -> Path:
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("找不到 npm，无法打包（可改用 --tarball）")
    pack_dir.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [npm, "pack", "--ignore-scripts", "--pack-destination", str(pack_dir)],
        cwd=str(BRIDGE), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError("npm pack 失败 exit=%s\n%s\n%s" % (res.returncode, (res.stdout or "")[-1200:], (res.stderr or "")[-1200:]))
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("npm pack 无输出")
    tgz = pack_dir / lines[-1]
    if not tgz.is_file():
        raise RuntimeError(f"npm pack 产物不存在: {tgz}")
    return tgz


def tail(lines: list[str], n: int = 50) -> str:
    return "\n".join(redact_line(x) for x in lines[-n:])


def _reader(stream, lines: list[str]) -> None:
    try:
        for line in iter(stream.readline, ""):
            lines.append(redact_line(line.rstrip("\r\n")))
    finally:
        try:
            stream.close()
        except Exception:
            pass


def stop_process(proc: subprocess.Popen) -> str | None:
    """终止子进程树并等待；返回清理错误描述（None=已确认退出）。"""
    if proc.poll() is not None:
        return None
    errors: list[str] = []
    if os.name == "nt":
        try:
            res = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)
            if res.returncode != 0 and proc.poll() is None:
                errors.append(f"taskkill exit={res.returncode}")
        except Exception as e:
            errors.append(f"taskkill error: {e}")
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception as e:
                errors.append(f"kill error: {e}")
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception as e:
            errors.append(f"killpg SIGTERM error: {e}")
            try:
                proc.terminate()
            except Exception as e2:
                errors.append(f"terminate error: {e2}")
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception as e:
            errors.append(f"wait/kill failed: {e}")
    if proc.poll() is None:
        errors.append("进程仍在运行")
    return "; ".join(errors) if errors else None


def has_required(lines: list[str]) -> bool:
    return any(all(frag in line for frag in REQUIRED_OK_FRAGMENTS) for line in lines)


def run_smoke(cli: Path, tgz: Path, timeout: float, dump_log: Path | None) -> int:
    with tempfile.TemporaryDirectory(prefix="dsh-sgme-smoke-") as tmp:
        tmp_path = Path(tmp)
        dsh_home = tmp_path / ".dsh"
        home_dir = tmp_path / "home"
        work_dir = tmp_path / "work"
        for d in (dsh_home, home_dir, work_dir):
            d.mkdir(parents=True, exist_ok=True)
        env = make_env(dsh_home, home_dir)
        logs: list[str] = []
        dump_path = dump_log.resolve() if dump_log else None
        def flush_log() -> None:
            if dump_path:
                dump_path.parent.mkdir(parents=True, exist_ok=True)
                dump_path.write_text("\n".join(redact_line(x) for x in logs) + "\n", encoding="utf-8")

        # 0) 先用官方 CLI 初始化 shipped web profile（只写临时 DSH_HOME）
        init = subprocess.run(
            [str(cli), "--profile", "web", "--dump-config"], cwd=str(work_dir), env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if init.returncode != 0:
            print("[smoke] FAIL: 初始化 web profile 失败 exit=%s" % init.returncode)
            print(tail((init.stderr or init.stdout or "").splitlines(), 40)); return 1
        profile_dir = dsh_home / "profiles" / "web"
        workspace = profile_dir / "pnpm-workspace.yaml"
        # pnpm 11 供应链门禁要求显式构建决策；隔离档明确不构建 inotify（与桥接工作区一致）
        if workspace.is_file():
            ws_text = workspace.read_text(encoding="utf-8")
            if "allowBuilds:" not in ws_text:
                workspace.write_text(ws_text.rstrip() + "\n\nallowBuilds:\n  inotify: false\n", encoding="utf-8")

        # 1) 官方 CLI 安装到 shipped web profile（只写临时 DSH_HOME）
        install_cmd = [str(cli), "plugin", "--profile", "web", "add", "file:" + tgz.resolve().as_posix()]
        print("[smoke] 安装到隔离 web profile:", " ".join(install_cmd))
        inst = subprocess.run(
            install_cmd, cwd=str(work_dir), env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        logs.extend(redact_line(x) for x in (inst.stdout or "").splitlines())
        logs.extend(redact_line(x) for x in (inst.stderr or "").splitlines())
        if inst.returncode != 0:
            print("[smoke] FAIL: 官方 CLI 安装失败 exit=%s" % inst.returncode)
            print(tail(logs, 60))
            flush_log()
            return 1
        installed_pkg = profile_dir / "node_modules" / "dsh-sgme" / "package.json"
        if not installed_pkg.is_file():
            print(f"[smoke] FAIL: 安装后未找到 {installed_pkg}")
            print(tail(logs, 60)); flush_log(); return 1
        print("[smoke] 已安装:", installed_pkg)

        # 临时规则文件：强制插件真实调用 systemPrompt.section（而不是仅探测方法存在）
        rules_dir = dsh_home / "dsg-rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        (rules_dir / "rules.md").write_text("# dsh-sgme smoke rules\n- 仅用于隔离冒烟\n", encoding="utf-8")

        # 2) 启动真实 DSH 进程，捕获 stdout/stderr（采集即脱敏）
        boot_cmd = [str(cli), "--profile", "web", "--no-open", "--port", "0"]
        print("[smoke] 启动:", " ".join(boot_cmd))
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            boot_cmd, cwd=str(work_dir), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", bufsize=1, **kwargs,
        )
        t = threading.Thread(target=_reader, args=(proc.stdout, logs), daemon=True)
        t.start()
        ok = False
        reason = ""
        cleanup_error: str | None = None
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if has_required(logs):
                    time.sleep(0.4)
                    if proc.poll() is not None:
                        reason = f"进程在出现 state=ok 后立即退出 exit={proc.returncode}"
                    elif any(any(frag in line for frag in DEGRADED_FRAGMENTS) for line in logs):
                        reason = "出现 host-contract 降级标记"
                    else:
                        ok = True; reason = "成功"
                    break
                rc = proc.poll()
                if rc is not None:
                    reason = f"进程提前退出 exit={rc}（未等到 state=ok）"
                    break
                time.sleep(0.15)
            else:
                reason = f"等待 state=ok 超时（{timeout:.0f}s）"
        finally:
            cleanup_error = stop_process(proc)
            t.join(timeout=3)
            flush_log()

        if ok and cleanup_error:
            ok = False
            reason = f"清理失败: {cleanup_error}"
        print("[smoke] 结果:", "PASS" if ok else "FAIL", "-", reason)
        if ok:
            for ln in logs:
                if "[dsh-sgme][host-contract]" in ln:
                    print("  " + redact_line(ln))
            return 0
        print(tail(logs, 80))
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dsh-sgme 真宿主冒烟（隔离 DSH_HOME，不发布/不部署）")
    ap.add_argument("--dsh-cli", default=None, help="dsh CLI 路径（默认内置桌面 CLI 或 SGME_DSH_CLI）")
    ap.add_argument("--tarball", default=None, help="复用已打包的 dsh-sgme-*.tgz（缺省现场 npm pack）")
    ap.add_argument("--timeout", type=float, default=90.0, help="等待启动标记秒数（默认 90）")
    ap.add_argument("--dump-log", default=None, help="把脱敏后的安装+启动合并日志写入该路径")
    args = ap.parse_args(argv)
    cli = locate_cli(args.dsh_cli)
    if cli is None:
        print("找不到 dsh CLI；用 --dsh-cli 或 SGME_DSH_CLI 指定", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="dsh-sgme-pack-") as pack_tmp:
            tgz = Path(args.tarball).resolve() if args.tarball else pack_bridge(Path(pack_tmp))
            if not tgz.is_file():
                print(f"tarball 不存在: {tgz}", file=sys.stderr); return 2
            print(f"[smoke] 使用包: {tgz}")
            return run_smoke(cli, tgz, args.timeout, Path(args.dump_log) if args.dump_log else None)
    except Exception as e:
        print(f"[smoke] ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())