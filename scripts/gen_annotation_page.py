# -*- coding: utf-8 -*-
"""scripts/gen_annotation_page.py：生成 state 类金标准的单人重标页（2026-12-10）。

为什么需要
----------
428 条 type/scope 金标准里，state 类 142 条的标注口径与 §10.2 判据不一致：
- §10.2 定义：`state` = **一次性中间态，只对本次有效**（判据是「有效性范围」）
- 原标注实际用的：**「发生过一次」**（一次性上线记录 / 同步结果 / 配置动作 / 体检结论）
- 且 142 条里 **73 条（51%）note 为空**，无标注理由可追溯

用户决定：142 条全标。

产物
----
单文件 HTML（数据内嵌，无需服务、无需 fetch，file:// 直接打开）：
- 键盘操作：1-5 选 type、Q/W/E/R 选 scope、Enter 下一条、Backspace 上一条
- 每条必须填理由（note）才能进入下一条——这是本次重标的核心：**让口径可追溯**
- localStorage 自动保存，防误关丢失
- 「导出 JSON」下载标注结果，交给 `scripts/merge_state_relabel.py` 合并

用法
----
    python scripts/gen_annotation_page.py --out tmp/annotate_state/annotate.html
    # 浏览器打开 tmp/annotate_state/annotate.html
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOLD_PATH = ROOT / "tmp" / "gold" / "gold_all.jsonl"

#: 单文件模板（数据经 __DATA__ 注入；样式用系统字号，长文可滚动）
_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>state 金标准重标（142 条）</title>
<style>
  :root { --bg:#1a1a1a; --fg:#e8e8e8; --dim:#8b8b8b; --accent:#ff7a45; --border:#333; }
  * { box-sizing: border-box; }
  body { margin:0; padding:24px; background:var(--bg); color:var(--fg);
         font: 15px/1.6 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }
  .wrap { max-width: 900px; margin:0 auto; }
  .bar { display:flex; gap:16px; align-items:center; margin-bottom:16px; font-size:13px; color:var(--dim); }
  .bar b { color:var(--accent); font-size:16px; }
  .progress { flex:1; height:6px; background:var(--border); border-radius:3px; overflow:hidden; }
  .progress i { display:block; height:100%; background:var(--accent); width:0; transition:width .2s; }
  .card { border:1px solid var(--border); border-radius:8px; padding:18px; margin-bottom:14px; }
  .content { font-size:17px; line-height:1.7; margin-bottom:14px; user-select:text; }
  .orig { font-size:13px; color:var(--dim); border-left:2px solid var(--border); padding-left:10px; }
  .orig b { color:#c9c9c9; }
  .row { margin-top:14px; }
  .label { font-size:12px; color:var(--dim); text-transform:uppercase; letter-spacing:.05em; margin-bottom:6px; }
  .opts { display:flex; flex-wrap:wrap; gap:8px; }
  .opt { padding:7px 13px; border:1px solid var(--border); border-radius:6px; cursor:pointer;
         font-size:14px; background:transparent; color:var(--fg); transition:.12s; }
  .opt:hover { border-color:var(--accent); }
  .opt.on { background:var(--accent); border-color:var(--accent); color:#111; font-weight:600; }
  .opt kbd { font-size:11px; opacity:.6; margin-left:5px; }
  .opt .en { font-size:11px; opacity:.45; margin-left:6px; font-family:ui-monospace,Consolas,monospace; }
  textarea { width:100%; min-height:52px; background:#111; color:var(--fg);
             border:1px solid var(--border); border-radius:6px; padding:9px;
             font:14px/1.5 inherit; resize:vertical; }
  .actions { display:flex; gap:10px; align-items:center; margin-top:16px; flex-wrap:wrap; }
  button.primary { background:var(--accent); border:0; color:#111; font-weight:700;
                   padding:9px 20px; border-radius:6px; cursor:pointer; font-size:14px; }
  button.primary:disabled { opacity:.35; cursor:not-allowed; }
  button.ghost { background:transparent; border:1px solid var(--border); color:var(--fg);
                 padding:9px 16px; border-radius:6px; cursor:pointer; font-size:14px; }
  .hint { font-size:12px; color:var(--dim); }
  .done { text-align:center; padding:60px 20px; }
  .done h2 { color:var(--accent); }
  .warn { color:#ffa940; }
</style>
</head>
<body>
<div class="wrap">
  <div class="bar">
    <b id="pos">1 / 142</b>
    <div class="progress"><i id="pbar"></i></div>
    <span id="stat">已标 0</span>
    <button class="ghost" id="export">导出 JSON</button>
  </div>

  <div id="app"></div>

  <div class="hint" style="margin-top:18px">
    判据（§10.2）：<b>state = 一次性中间态，只对本次有效</b>；已完成的经历 → episodic；
    会变的环境事实（如驱动版本）→ 不是 state，该走环境卡（2.1 已删）。<br>
    快捷键：1-5 选 type，Q W E R 选 scope，Enter 下一条，Backspace 上一条，↑↓ 也不冲突。
  </div>
</div>

<script>
const DATA = __DATA__;
const TYPE = ["semantic","episodic","procedural","convention","state"];
const SCOPE = ["user","agent","project","none"];
const TYPE_CN = {semantic:"事实／语义", episodic:"一次经历", procedural:"可复用做法",
                 convention:"对 agent 的强制要求", state:"一次性中间态"};
const SCOPE_CN = {user:"本人或他的世界", agent:"角色第一人称", project:"项目语境", none:"脱离情境"};
const TKEY = ["1","2","3","4","5"], SKEY = ["q","w","e","r"];
const STORE = "sgme_state_relabel_v1";

let idx = 0;
let marks = JSON.parse(localStorage.getItem(STORE) || "{}");

function save() { localStorage.setItem(STORE, JSON.stringify(marks)); }
function cur() { return DATA[idx]; }
function mark() { return marks[cur().id] || { type:"", scope:"", note:"" }; }
function setMark(patch) {
  const m = { ...mark(), ...patch };
  marks[cur().id] = m; save(); render();
}
function answered(id) { const m = marks[id]; return !!(m && m.type && m.scope && (m.note||"").trim()); }
function doneCount() { return DATA.filter(d => answered(d.id)).length; }

function render() {
  const d = cur(), m = mark();
  document.getElementById("pos").textContent = `${idx+1} / ${DATA.length}`;
  document.getElementById("pbar").style.width = `${(idx+1)/DATA.length*100}%`;
  document.getElementById("stat").textContent = `已标 ${doneCount()}`;

  const app = document.getElementById("app");
  app.innerHTML = `
    <div class="card">
      <div class="content">${esc(d.content)}</div>
      <div class="orig">
        原标注：<b>${TYPE_CN[d.gold_type]||d.gold_type} / ${SCOPE_CN[d.gold_scope]||d.gold_scope}</b>
        <span class="en">${d.gold_type} / ${d.gold_scope}</span>
        ${d.note ? `　理由：${esc(d.note)}` : '　<span class="warn">（原标注无理由）</span>'}
      </div>
      <div class="row">
        <div class="label">type</div>
        <div class="opts">${TYPE.map((t,i)=>
          `<button class="opt ${m.type===t?'on':''}" data-t="${t}" title="${t}">${TYPE_CN[t]}<span class="en">${t}</span><kbd>${TKEY[i]}</kbd></button>`).join("")}</div>
      </div>
      <div class="row">
        <div class="label">scope</div>
        <div class="opts">${SCOPE.map((s,i)=>
          `<button class="opt ${m.scope===s?'on':''}" data-s="${s}" title="${s}">${SCOPE_CN[s]}<span class="en">${s}</span><kbd>${SKEY[i].toUpperCase()}</kbd></button>`).join("")}</div>
      </div>
      <div class="row">
        <div class="label">判定理由（必填，口径要可追溯）</div>
        <textarea id="note" placeholder="例：一次已完成的上线动作，不是只对本次有效的中间态 → episodic">${esc(m.note||"")}</textarea>
      </div>
      <div class="actions">
        <button class="primary" id="next" ${(m.type&&m.scope&&(m.note||"").trim())?"":"disabled"}>下一条 (Enter)</button>
        <button class="ghost" id="prev">上一条 (Backspace)</button>
        <span class="hint">${idx+1 === DATA.length ? "这是最后一条" : ""}</span>
      </div>
    </div>`;

  app.querySelectorAll("[data-t]").forEach(b => b.onclick = () => setMark({type: b.dataset.t}));
  app.querySelectorAll("[data-s]").forEach(b => b.onclick = () => setMark({scope: b.dataset.s}));
  const ta = document.getElementById("note");
  ta.oninput = () => { marks[cur().id] = {...mark(), note: ta.value}; save();
                       document.getElementById("next").disabled = !(mark().type && mark().scope && ta.value.trim());
                       document.getElementById("stat").textContent = `已标 ${doneCount()}`; };
  document.getElementById("next").onclick = next;
  document.getElementById("prev").onclick = prev;
}

function esc(s) { return String(s||"").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function next() { if (!answered(cur().id)) return; if (idx < DATA.length-1) { idx++; render(); } else finish(); }
function prev() { if (idx > 0) { idx--; render(); } }

function finish() {
  document.getElementById("app").innerHTML = `
    <div class="card done">
      <h2>全部 ${DATA.length} 条已标完</h2>
      <p class="hint">点右上「导出 JSON」，把文件交给合并脚本。</p>
      <p class="hint">已标 ${doneCount()} / ${DATA.length}</p>
    </div>`;
}

document.addEventListener("keydown", e => {
  const inText = e.target.tagName === "TEXTAREA";
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); next(); return; }
  if (e.key === "Backspace" && !inText) { e.preventDefault(); prev(); return; }
  if (inText) return;
  const ti = TKEY.indexOf(e.key); if (ti >= 0) { setMark({type: TYPE[ti]}); return; }
  const si = SKEY.indexOf(e.key.toLowerCase()); if (si >= 0) { setMark({scope: SCOPE[si]}); return; }
});

document.getElementById("export").onclick = () => {
  const rows = DATA.map(d => {
    const m = marks[d.id] || {};
    return { id: d.id, content: d.content, old_type: d.gold_type, old_scope: d.gold_scope,
             old_note: d.note || "", new_type: m.type || "", new_scope: m.scope || "",
             new_note: m.note || "" };
  });
  const blob = new Blob([JSON.stringify(rows, null, 1)], {type:"application/json"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "state_relabel.json";
  a.click();
};

render();
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 state 重标页")
    ap.add_argument("--gold", default=str(GOLD_PATH))
    ap.add_argument("--out", required=True)
    ap.add_argument("--only-type", default="state", help="只导出该 gold type 的条目（默认 state）")
    args = ap.parse_args(argv)

    rows = []
    with open(args.gold, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            g = r.get("gold") or {}
            if str(g.get("type") or "").lower() != args.only_type.lower():
                continue
            rows.append({
                "id": f'{r.get("pool")}-{r.get("i")}-{r.get("chunk")}',
                "content": r.get("content") or "",
                "gold_type": str(g.get("type") or ""),
                "gold_scope": str(g.get("scope") or ""),
                "note": r.get("note") or "",
            })

    if not rows:
        sys.exit(f"没有 gold.type=={args.only_type} 的条目：{args.gold}")

    html = _TEMPLATE.replace("__DATA__", json.dumps(rows, ensure_ascii=False))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"生成 {len(rows)} 条 → {out}")
    print(f"浏览器打开：{out.resolve().as_uri()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
