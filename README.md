<h1>
  <img src="./assets/logo.svg" align="left" width="44" height="44" alt="Swarm Mix Logo" />
  Swarm Mix (<code>swarm-mix</code>)
</h1>

**English** | [简体中文](./README.zh-CN.md)

A unified multi-host plugin for **Google Antigravity**, **Claude Code**, and **OpenAI Codex** that enforces **3-tier model routing** and **mandatory cross-family code verification**.

## Why Swarm Mix?

- **Stop burning flagship quota on chores**: Routes complex architecture to flagship models (`L1`), module coding to balanced models (`L2`), and read-only search/docs/daemons to fast lightweight models (`L3`).
- **Eliminate single-family blind spots**: Forces independent code review (`verifier`) onto a **different model family** (Gemini ↔ Claude, Claude ↔ OpenAI Codex) at `Medium` effort by default, stepping up to `High` for concurrency, core architecture, or security changes.
- **Per-agent & per-model token ledger (`swarm-tokens`)**: Fills the missing token visibility gap in native Swarm UIs — inspect uncached input, cache hit rate, output tokens, model-tier shares, and runaway daemon hotspots across Antigravity, Claude Code, and Codex.

---

## Install

### 1. Natural Language Install (Copy & Paste to Your Agent)

Send directly in **Antigravity**, **Claude Code**, or **OpenAI Codex** (clones into `~/.local/share/swarm-mix` so your current workspace stays clean):

**Auto-install across all detected hosts (Recommended)**
```text
Install swarm-mix from https://github.com/the1sky/swarm-mix.git into ~/.local/share/swarm-mix (pull latest if it already exists), run ./install.sh, enable the plugin if needed, and run ~/.local/bin/swarm-router --host auto -m to verify.
```

**中文自然语言一键安装 / 更新（直接发给任意 Agent）**
```text
请帮我从 https://github.com/the1sky/swarm-mix.git 安装或更新 swarm-mix（克隆到 ~/.local/share/swarm-mix 避免污染当前工作区，若已存在则 git pull），执行 ./install.sh 完成配置，并运行 ~/.local/bin/swarm-router --host auto -m 验证生效。
```

**Install into current host only (Standalone)**
```text
Install swarm-mix from https://github.com/the1sky/swarm-mix.git into this agent client only (do not modify other agent tools on my machine), then verify with model_router.py --host auto -m.
```

### 2. One-Liner (Auto-Detects Antigravity, Claude Code & Codex)

```bash
git clone https://github.com/the1sky/swarm-mix.git && cd swarm-mix && ./install.sh
```

> Live-sync symlink mode for local customization: `./install.sh --link`

### 3. Host-Native Install

**Claude Code**
```bash
claude plugin marketplace add https://github.com/the1sky/swarm-mix.git
claude plugin install swarm-mix@swarm-mix-local
```

**Google Antigravity**
```bash
git clone https://github.com/the1sky/swarm-mix.git ~/.gemini/config/plugins/swarm-mix
# Or via CLI: agy plugin install ./swarm-mix
# Or per-repo team sharing: git submodule add https://github.com/the1sky/swarm-mix.git .agents/plugins/swarm-mix
```

**OpenAI Codex**
```bash
git clone https://github.com/the1sky/swarm-mix.git ~/.codex/plugins/swarm-mix
~/.codex/plugins/swarm-mix/install.sh
```

**Skills CLI Only (`npx skills`)**
```bash
npx skills add https://github.com/the1sky/swarm-mix --skill swarm-mix -g
```

---

## 2.7.0 · Native Codex and independent channels

`swarm-codex` launches the host CLI with its own provider and catalog. A fresh Codex uses OpenAI without OpenCodex. Installation checks provider settings before and after registration and leaves existing routes in place. The installer, migration and diagnostics require Python 3.11+.

| Command | Behavior |
|---|---|
| `swarm-codex --doctor` | Check CLI login and local dependencies without running a model |
| `swarm-codex --diagnose < error.txt` | Print only a failure category. HTTP 429 alone cannot establish quota exhaustion |
| `swarm-codex --mac-studio` | Use a preconfigured `mac-studio-deepseek` profile with a local `mac_studio_omlx` tunnel |
| `swarm-codex --mixed` | Start one compatibility session using OpenCodex, Antigravity and native-router-models.json |
| `swarm-codex --migrate-native` | Back up the legacy managed global switch, restore OpenAI and keep `codex -p swarm-compat` |

Models shows default dependencies and the recorded provider for each run separately. Existing sessions may retain their original routes. Compare later changes before restoring a backup. Legacy desktop activation requires `activate --allow-global-switch`.

## Unified dispatch

Run `swarm-models --host codex`, `swarm-models --host agy`, or `swarm-models --host claude` and open the private loopback URL. The same Models panel shows observed executions first, followed by the original decision and any verified feedback. Simulation uses native routing without starting an agent or consuming exploration slots. Directory and login probes may be cached for 15 seconds. The 7/30-day view compares saved scores by host, task, model, effort and channel. A change in task constraints can move the score even when model performance is unchanged.

Trusted CI can bind an immutable artifact and mandatory checks with `swarm-router feedback bind` and submit them via `swarm-router feedback run`. See [feedback integration](docs/feedback.md).

Run `./install.sh` from this checkout to sync the detected hosts, then `./install.sh --check` to compare their active installations. The installer backs up replaced files, keeps existing role files, and leaves provider selection unchanged. Use `--desktop-runtime` only to refresh a previously installed user gateway, and restart it when idle. Local CLI links depend on the checkout remaining present.

| Host | Native carrier | Execution evidence |
| --- | --- | --- |
| Antigravity | Swarm worker or CLI subagent | Session, named worker and actual transcript |
| Claude Code | Agent with explicit model and effort | Parent session and tagged subagent JSONL |
| Codex | Bound role or explicit worker model | Rollout, turn ID and tool outcomes |

```bash
swarm-dispatch --host agy --task frontend_ui
swarm-dispatch --host claude --task backend_refactor
swarm-dispatch --host codex --task scout_daemon
swarm-models --host agy
```

A preview never consumes a trial. Bind native dispatches with `--dispatch-id` and `--session-id`. Use the returned task name and follow the host guide under `skills/swarm-mix/references`. Use `--run` only for approved text over authorized CLI or configured external channels. The `--host` argument selects the caller policy. It cannot prove that an interactive host launched a CLI. The panel distinguishes native carriers from CLI executions. Actual model and effort are tracked independently from the request. Unknown values stay unknown. Quality requires a confirmed verdict and artifact ID.

## External Providers & Auto-Discovered CLIs (`providers.json`)

Swarm Mix 2.6.0 extends routing, cross-family verification, and token tracking beyond the three built-in hosts:

- **Zero-config CLI auto-discovery**: Automatically detects installed and authenticated `qwen-cli` (`qwen`), `opencode-cli` (`opencode`), and `cursor-agent-cli` (`cursor-agent` / `agent`) binaries and exposes them in `swarm-router` and `swarm-dispatch --run`.
- **Custom CLI & OpenAI-compatible endpoints**: Place an optional config at `~/.config/swarm-mix/providers.json` (or set `$SWARM_MIX_PROVIDERS`) starting from [`skills/swarm-mix/data/providers.example.json`](skills/swarm-mix/data/providers.example.json) to override/disable presets, register `generic-cli` adapters, or connect `openai-compat` endpoints (such as DeepSeek, DashScope Qwen, or local Ollama). HTTP providers reference `api_key_env` variable names only and never store raw secrets in JSON.
- **Capability gating & health cooldown**: `text_only` providers (such as `openai-compat`) are restricted to bounded text runs (`--run`) and `cross_verify`, while agentic coding tasks require `agent_tools`. Transport failures automatically trigger a 5-minute cooldown so routing falls back cleanly. Set `SWARM_MIX_EXTERNAL_PROVIDERS=0` to disable external discovery.
- **Unified token billing**: External executions emit `[SWARM_BRIDGE_USAGE]` telemetry and roll up automatically in `swarm-tokens` and the Antigravity `Swarm Mix` sidecar panel.

```bash
mkdir -p ~/.config/swarm-mix
cp skills/swarm-mix/data/providers.example.json ~/.config/swarm-mix/providers.json
swarm-router --host auto -m
echo "Review this diff" | swarm-dispatch --host agy --task cross_verify --channel qwen-cli --run
```

## Token Observability (`Swarm Mix` Sidecar UI & `swarm-tokens`)

- **Adaptive routing** combines available catalogs, capability priors and task-specific execution evidence. Quality requires a confirmed verdict tied to an execution and artifact. See [Codex setup and limits](skills/swarm-mix/references/codex.md).
- **Native Antigravity Sidecar Panel**: Open **Swarm Mix** from the conversation `+` header menu (or `[Swarm Mix](sidecar://swarm-mix/swarm_board/)`) for live per-tier allocation bars, inline member & external-bridge token burn, per-run Swarm drill-down, compact board summaries, and the **Models** capability/routing tab.
- **Cross-Host CLIs (`swarm-tokens` & `swarm-router`)**: Ask your agent *"Show token usage for my latest Swarm"*, or run in your terminal:

```bash
swarm-router --host auto -m    # 3-layer capability discovery & optimal task routing table
swarm-tokens                   # Per-agent & per-model token ledger for the latest Swarm
swarm-tokens --watch 3         # Live auto-refreshing dashboard while a Swarm runs
swarm-tokens --list -n 10      # List recent multi-agent sessions across AGY / Claude / Codex
swarm-tokens --host agy -m     # Export Markdown tables (or --json for automation)
```

## Notes

- **Prompt overrides win**: Explicitly naming a model in chat always overrides this plugin.
- **Antigravity prerequisite**: Ensure the built-in **Swarm** plugin is enabled in *Settings → Customizations*.
- **Independent review** requires a different model family. When no eligible channel exists, report that the independent review is incomplete.
## License

[MIT](./LICENSE)
