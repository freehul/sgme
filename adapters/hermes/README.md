# SGME × Hermes — long-term memory for your agent

[SGME](https://github.com/freehul/sgme) (拾光记忆) is a self-hosted memory engine:
tagged long-term memory, sourced recall, a skills library, a wiki knowledge base,
care signals, communication roles, and a three-pool task system — all behind one
HTTP service.

This is the official **Hermes bridge**. It plugs SGME into Hermes as a native
`memory.provider`, so your agent recalls what happened in past sessions — and what
happens today is distilled into memory for tomorrow.

```
Hermes ──(memory.provider)── sgme plugin ──HTTP──▶ SGME server :9910 ──▶ storage
              thin bridge                            (refine / search / roles / …)
```

Tiny by design: the plugin contains **no LLM and no database**. Everything heavy
(L1/L1.5/L2 refinement, vectors, TTL, provenance) lives in your SGME server.

## What you get

- **Persistent memory** — turns are appended to the raw layer and refined into tagged, sourced memories.
- **Sourced recall** — search results carry provenance, so the agent can say *where* a fact came from.
- **Skills library** — progressive disclosure: search → digest → full text. Nothing is preloaded.
- **Wiki knowledge base** — agent-facing pages with search / list / read / write.
- **Care signals** — pull-based signals (due items, mood, overwork) with atomic claim / ack semantics.
- **Communication roles** — one memory core, many skins. A role changes *how* the agent talks, never *what it remembers*. Ships with 4 cards (butler / companion / friend / mentor); write your own in seconds.
- **Three-pool task tracking** — ideas pool, cross-project demands, project registry.

## Requirements

- A running **SGME server** — HTTP `9910` (memory API), optionally MCP `9913`.
  Quick self-host (Docker): see the [main repo](https://github.com/freehul/sgme) → Quick Start.
- **Hermes Agent** with plugin support and `httpx` available.
- **Keys** issued by your SGME deployment:
  - `SGME_AGENT_KEY` — per-agent key; used by all read/write tools.
  - `SGME_ADMIN_KEY` — optional; unlocks admin tools (stats, refine, config, wiki/skill writes, pool writes).

  > Onboarding a new agent? Give each agent its **own** key (`POST /v1/admin/agents/register`
  > returns a one-time `agt_…` key). See `AI-INSTALL/` in the main repo for the full guide.

## Install

### From the Plugin Catalog (recommended)

Hermes desktop → **Settings → Plugins → Catalog** → *SGME* → Install.

CLI equivalent:

```bash
hermes plugins install sgme    # fetches from the curated catalog
hermes plugins enable sgme
```

### From source

`install.py` is for **source installs only**. If you installed from the Plugin
Catalog, never re-run it — it would overwrite the catalog install outside the
reviewed pin. Catalog installs update with:

```bash
hermes plugins update sgme
```

Source install (you cloned the repo and want a live copy in your Hermes home):

```bash
python adapters/hermes/install.py            # deploys to <HERMES_HOME>/plugins/sgme/
python adapters/hermes/install.py --home <HERMES_HOME> --install-json <path>
```

### Point Hermes at it

```yaml
# config.yaml
memory:
  provider: sgme
```

Keys go in the environment only (Hermes `.env`, shell profile, or service env):

```bash
SGME_AGENT_KEY=<your agent key>
SGME_ADMIN_KEY=<your admin key>            # optional
SGME_BASE_URL=http://<SGME_HOST>:9910      # optional; default http://127.0.0.1:9910
```

Restart Hermes. Verify with `hermes plugins list` (the sgme row should read
`enabled`) and by asking a question about a past session — you should see
`sgme_memory_search` fire.

> **⚠️ 升级插件后必须重启的是 gateway 进程，不是 dashboard / 桌面壳**（2026-10-30 实测踩坑）：
> 会话实际由 `python -m hermes_cli.main gateway run` 常驻进程处理（`gateway.run: inbound message`
> 日志即出自它）。只重启 dashboard 或桌面窗口时，gateway 仍持有旧插件字节码，日志会一直写
> `Memory provider 'sgme' registered (63 tools)`——即使磁盘上的 `__init__.py` 已是新版（64 定义，含默认隐藏的 credential_get）
> 且 md5 与仓库一致。判定方法：`Get-CimInstance Win32_Process -Filter "Name='python.exe'"` 找
> `gateway run` 的 PID 与启动时间；重启该进程后再看日志里的工具数是否变化。

## Configuration

Desktop → **Settings → Memory & Context → Persistent memory** shows every option (the SGME
panel renders under the *Memory provider* row); `hermes memory setup` offers the
same form in the CLI.

- **Secrets** are stored by Hermes in `.env` (never echoed back — the panel only shows *set / not set*).
- **Non-secret values** are stored in `$HERMES_HOME/sgme/config.json` (legacy `sgme.json` is still read) and take effect on the **next session**.

| Field | Default | Notes |
|---|---|---|
| `base_url` | `http://127.0.0.1:9910` | SGME server address; use a full URL for remote servers |
| `agent_key` | — | secret; required for remote servers (the dev fallback only ever works on loopback) |
| `admin_key` | — | secret; optional, unlocks admin tools |
| `inject_profile` | `i1i2i3` | profile injection layers: `i1` / `i2` / `i3` and combinations |
| `inject_max_tokens` | `800` | token budget for the injected profile block |
| `capture_enabled` | `true` | write turns to SGME (off = read-only) |
| `refine_on_end` | `true` | trigger refinement when a session ends |
| `agent_id` | `hermes` | provenance tag attached to appended turns |
| `role_id` | *(none)* | communication role for this Hermes (local override; falls back to the server-wide active role when unset); “（不使用角色）” = explicit off |
| `custom_role_name` | — | optional name for a quick custom role |
| `custom_role_prompt` | — | role system prompt; from the next session on the card is created/updated and used |

Precedence for non-secret values: `sgme/config.json` (panel) > `sgme.json` (legacy) > `plugin.yaml` > environment > built-in default.

## Communication roles (skin swap, same core)

The server keeps one active role shared by every client — set it once and every new
session opens with that persona. A client may also pin a local role override in its
settings panel. Memory, facts and decisions are never role-scoped: the role is a
communication skin, not a separate brain.

Three ways to manage roles:

1. **Settings panel** — pick a built-in `role_id`, or fill `custom_role_name` + `custom_role_prompt` (used from the next session on).
2. **Ask your agent** — `sgme_role_save` / `sgme_role_delete` / `sgme_role_active_set` let the agent write or switch roles for you.
3. **SGME WebUI → Roles** — full visual card editor (best for long prompts; desktop text fields are brief by nature).

## Tools (63)

63 = 67 MCP-baseline tools − 6 exemptions（append / agent_onboarding / 4 个 skill_candidate_* 管理面）− 1 hidden credential_get + 3 adapter-specific；开启 credential_get 后 64。
Key column: **agent** = `SGME_AGENT_KEY`; **admin** = `SGME_ADMIN_KEY`.
Admin tools state their requirement in their description.

### Retrieval & injection

| Tool | What it does | Key |
|---|---|---|
| `sgme_memory_search` | Unified search across memory + skills (scopes overridable) | agent |
| `sgme_conversation_search` | Search the raw session layer (“what exactly was said”) — adapter-specific | agent |
| `sgme_inject` | Pull the profile by I1/I2/I3 layers (`i1` / `i2` / `i3`, default `i1i2i3`) | agent |
| `sgme_answer` | Aggregated questions (count / list / temporal) via server-side LLM | agent |
| `sgme_health` | Health self-check: version, LLM, refinement & vector watermarks | — |

### Memory governance

| Tool | What it does | Key |
|---|---|---|
| `sgme_memory_get` | One memory in full (dimensions, status, provenance, archive chain) | agent |
| `sgme_memory_reject` | Mark “not adopted” (reversible, idempotent — never deletes) | admin |
| `sgme_memory_unreject` | Undo a rejection | admin |

### Wiki knowledge base

| Tool | What it does | Key |
|---|---|---|
| `sgme_wiki_search` | Search wiki pages (includes skill manuals) | agent |
| `sgme_wiki_pages` | List pages by category (progressive disclosure) | agent |
| `sgme_wiki_page` | Fetch a page by id | agent |
| `sgme_wiki_page_add` | Create / idempotent upsert (raw write, no LLM); 2.1 origin required (session_ids / source_url / source_file) | admin |
| `sgme_wiki_page_update` | Append (default) or replace a page body + metadata; optional origin → provenance append (2.1 §4.3) | admin |
| `sgme_wiki_evolve_trigger` | Manually trigger session→wiki evolution | agent |

### Skills (progressive disclosure — nothing preloaded)

| Tool | What it does | Key |
|---|---|---|
| `sgme_skill_search` | Search skills (name / description / category only) | agent |
| `sgme_skill_digest` | L1 digest: fields + section skeleton + dependencies | agent |
| `sgme_skill_get` | L2 full text (optionally a single section to save tokens) | agent |
| `sgme_skill_list` | L0 index (paginated) | agent |
| `sgme_skill_coldstart` | Cold-start pack (retrieval protocol + operations manual) | agent |
| `sgme_skill_materialize` | L3: write the skill package to `$HERMES_HOME/plugin-data/sgme/skills/` — **on the SGME host** (fixed root, catalog security review; `dest_dir` no longer accepted) | agent |
| `sgme_skill_put` | Write a skill (lint gate + 3-layer dedup) | admin |
| `sgme_skill_delete` | Soft-delete (deprecated) or hard-delete | admin |
| `sgme_skill_rename` | Rename with a tombstone at the old location | admin |

### Care signals

| Tool | What it does | Key |
|---|---|---|
| `sgme_signal_pull` | Pull unconsumed signals (pull only, no side effects) | agent |
| `sgme_signal_claim` | Atomic claim (409 = someone else got it — skip) | agent |
| `sgme_signal_ack` | Write a consumption receipt | agent |
| `sgme_signal_clear` | Bulk-clear signals (destructive; explicit request only) | admin |

### Roles

| Tool | What it does | Key |
|---|---|---|
| `sgme_role_list` | List role cards (+ current one) | agent |
| `sgme_role_assemble` | Assemble the role prompt (+ optional profile) | agent |
| `sgme_role_active_get` | Read the current role | agent |
| `sgme_role_active_set` | Set the current role | agent |
| `sgme_persona_fill` | Lazy persona backfill (D-76): hit the archive / generate a type-level fact and write it back to the role card | agent |
| `sgme_guard_reply` | Boundary guard (D-77): check a reply before sending — record the violation, rewrite once, escalate on repeats | agent |
| `sgme_role_save` | Create / update a role card — adapter-specific | agent |
| `sgme_role_delete` | Archive a role card (moved to `.archive/`, never erased) — adapter-specific | agent |

### Three-pool tracking

| Tool | What it does | Key |
|---|---|---|
| `sgme_idea_add` | Ideas pool (recorded only when the user raises one) | admin |
| `sgme_demand_create` | Demands pool (cross-project todos) | admin |
| `sgme_project_register` | Project registry (upsert) | admin |

### Operations & refinement

| Tool | What it does | Key |
|---|---|---|
| `sgme_refine_trigger` | Synchronous refinement (blocks; spends LLM — prefer batch) | admin |
| `sgme_refine_batch` | Async batch refinement (queued) | admin |
| `sgme_refine_status` | Refinement batch records | admin |
| `sgme_stats` | Overview: memory counts, dimensions, watermarks | admin |
| `sgme_config_get` | Read server runtime config | admin |
| `sgme_config_update` | Update a config section (hot-applied; biggest blast radius) | admin |

### Credentials (EP-11 — values must never reach the conversation)

| Tool | What it does | Key |
|---|---|---|
| `sgme_credential_list` | List key names + metadata (never values); requires `credentials.enabled` | agent |
| `sgme_credential_get` | Fetch one value — ⚠️ explicit-view scenarios only; the standard path is `sgme-cred run` injection (value never enters the conversation) | agent |

### Not implemented, on purpose

| Baseline tool | Why |
|---|---|
| `agent_onboarding` | Hermes plugs in via the `memory.provider` slot — there is no MCP handshake, so no “connect and discover” step to guide. Tools are registered at plugin load. |
| `append` | Turns are appended automatically by `sync_turn()` (with tool-message dedup and an incremental cursor). Hand-written raw-layer appends would break the engine's dedup/idempotency semantics. |

## Service discovery (install.json)

`install.py` also writes `<HOME>/.sgme/install.json` so other agents/tools can find
“where SGME lives and which env var holds which key” (path overridable via
`--install-json` / `SGME_INSTALL_JSON`):

```json
{
  "schema_version": 1,
  "adapter": "hermes",
  "adapter_version": "1.10.6",
  "base_url": "http://127.0.0.1:9910",
  "http": { "host": "127.0.0.1", "port": 9910 },
  "mcp": { "port": 9913 },
  "keys": { "admin": "SGME_ADMIN_KEY", "agent": "SGME_AGENT_KEY", "bearer": "SGME_BEARER_TOKEN" },
  "agent_id": "hermes"
}
```

`keys` only ever holds **variable names** — never plaintext secrets.

## Verify it works

- `hermes plugins list` → the sgme row says `enabled`
- `config.yaml` → `memory.provider: sgme`
- Ask about a past session → `sgme_memory_search` fires; ask “do we have a skill for X” → `sgme_skill_search` → `sgme_skill_get`
- Adapter self-test (offline, zero network): `python -m pytest adapters/hermes/tests -q` — 42 tests

## Troubleshooting

1. **`plugins.enabled` stored as a string** — `hermes config set` can write it as a string instead of a YAML list; the loader then treats it as “no plugins”. Edit `config.yaml` so it is a list (`- sgme`).
2. **Wrong plugin directory** — a user-level provider lives at `<HERMES_HOME>/plugins/sgme/` (no `memory/` subdirectory). `install.py` puts it in the right place; don't hand-move it.
3. **Edited the bridge but nothing changed** — that section applies to **source installs** only: after editing `adapters/hermes/`, re-run `install.py` to sync `<HERMES_HOME>/plugins/sgme/`; Hermes loads the deployed copy. For a catalog install, updates come from the reviewed pin via `hermes plugins update sgme` instead.
4. **Skills / wiki endpoints return 404** — those server modules may be disabled (`skills.enabled`, wiki extension). Memory features are unaffected.
5. **Admin tools return 403** — `SGME_ADMIN_KEY` is not set (or lacks rights). Read tools keep working; this is “can read, can't write”, by design.
6. **`sgme_skill_materialize` “writes the file but I can't find it”** — `path` is now on the **local** machine (`$HERMES_HOME/plugin-data/sgme/skills/`). It goes through the package channel with D-59 two-level caching (catalog-version short-circuit + `package_sha256` compare; zero download on hit) and falls back to server-side materialize on older servers — in that fallback case `path` is on the **SGME host**, so use the package channel instead: `GET /v1/skills/{name}/package` (or `skill_fetch.py --name <name> --dest <dir>`).
7. **`sgme_refine_trigger` hangs and costs money** — that's synchronous refinement; use `sgme_refine_batch` (async) and watch `sgme_refine_status`.
8. **Panel says “not configured” although a key is set** — for remote servers the built-in dev fallback key never counts as configured; set a real key (`settings → agent_key`), and check `base_url` isn't a loopback address.

## Uninstall

```bash
hermes plugins disable sgme     # or: hermes plugins remove sgme
```

Then set `memory.provider` back (or remove it) and restart Hermes. Manual installs:
delete `<HERMES_HOME>/plugins/sgme/`. Keys can be removed from the environment.
Your memories stay on the SGME server, untouched.

## Version & compatibility

- The plugin version tracks the SGME engine version (currently `1.10.6`) — keep bridge and engine on the same minor line.
- Capability baseline = SGME's MCP tool surface (67 tools); this adapter implements the non-exempt subset, declares 6 exemptions, hides `credential_get` by default, and adds 3 of its own → **63 tools**（开启后 64）。 Drift is checked by `python scripts/adapter_parity.py`.

## Links

- Main project: <https://github.com/freehul/sgme>
- Agent onboarding & install guide: `AI-INSTALL/` in the main repo
- License: MIT · Author: freehul
