# Swarm Mix — Codex 三级分流与跨家族互审细则

在 Codex 中需要并行拆分子任务或对重要代码改动做独立验收时，按以下三级分流与跨家族互审协议执行（调用 `spawn_agent` 时关闭父会话全文继承 `fork_context=false` / `fork_turns="none"`，传入自包含任务卡）：

## 在 Codex 桌面打开 Models 面板

用户要求打开 Models 时，从已安装 Swarm Mix 插件根目录运行 `python3 -B platforms/codex/models/serve.py --thread <当前 Codex 会话 UUID>`。若无法确定 UUID，省略 `--thread`，服务会展示最近有子代理记录的会话。插件缓存目录按当前已安装版本定位。独立技能目录可使用本地 Marketplace 源码 `~/.local/share/swarm-mix` 作为插件根目录。

保持该进程运行，用 `open_in_codex` 以 `target.type: "browser"`、`placement: "right"` 打开脚本首行打印的回环 URL。服务只监听本机，离开面板 15 分钟后退出。面板复用 `model_router.py` 的建议，Codex 目录以桌面二进制的 `model/list` 为准，运行结果来自所选会话的本机执行记录。打开面板不会派单。

## 0. 派单前读取 Models 路由预检

Codex 原生 L2/L3 派单前，从当前插件根目录执行与 Models 面板共用的预检，一批任务可一次传入多个 `--task`：
```bash
python3 -B platforms/codex/models/models_data.py --task backend_refactor --task scout_daemon
```

`backend_refactor` 用于 L2 常规模块，`frontend_ui` 用于 L2 前端，`scout_daemon` 用于 L3 只读检索，`monitor` 用于 L3 后台巡检。用户明确点名模型或档位时，优先按用户要求选择可用载体。

预检按路由主选、备选、任务角色配置的顺序选择模型，并以本机角色 TOML 固定的档位为准。L2 使用 `medium`，L3 使用 `low`。通用 `scout_daemon` 推荐可能标为 `medium`，例如 Luna；预检仍按该推荐匹配 Luna 模型，由 `fast-scout` 或 `monitor` 落到 `low`。实时目录可用时同时校验模型和档位。

预检退出码为 `0` 时，把返回的 `agent_type` 用于 `spawn_agent`。命名角色会应用自身的 `model` 和 `effort`，用结果中的两项核对预期运行值。预检无角色时先说明阻塞。目录未知时保留告警，实际模型与档位以执行记录为准。

## 1. 角色三级算力分流

| 层级 | 执行载体 (`agent_type`) | 模型与思考档位 | 适用职责与边界 |
| :--- | :--- | :--- | :--- |
| **L1 核心攻坚** | 当前主会话 | `~/.codex/config.toml` 主模型（如 `high`） | 跨模块架构重构、核心算法、复杂根因定位与最终统筹 |
| **L2 常规编码** | 本插件 `std-author`（或 `luna-worker`） | L2 均衡模型（如 `gpt-6.1-sol` / `gpt-6-sol`）+ `medium` | 边界清晰的模块开发、接口适配、定向单测编写与局部修复（并行时严格划分互不重叠的文件所有权） |
| **Cross-Verify** | 本机 `claude -p` 只读审查（见第 2 节） | `Claude Opus`（默认 `medium`，高危 `high`；自动回退 `sonnet`） | 强制跨模型家族 Diff 审查与边界找茬，消除 GPT 同源思维盲区（只报问题不改代码） |
| **L3 轻量与巡检** | 本插件 `fast-scout` / `monitor` | L3 轻量模型（如 `gpt-6-luna`）+ `low` 思考档位 | 日志提取、只读符号梳理、文档同步及后台进度巡检（**严禁省略 `agent_type`/`model` 致使 `monitor` 继承 `config.toml` 的 `gpt-6-astra` 旗舰**） |

## 2. 跨家族独立互审协议（GPT 编码 → Claude 审查）

完成非琐碎代码改动（多文件修改、复杂逻辑或高回归风险）后，执行只读非交互调用让 **Claude Opus** 独立审阅改动：

- **默认日常审查（`--effort medium`）**：
  ```bash
  git diff HEAD | env -u CLAUDECODE claude -p \
    --model opus --effort medium --fallback-model sonnet \
    --tools Read,Grep,Glob --permission-prompts none \
    "审查 stdin 中的 git diff（必要时只读查看关联源码核对上下文），仅输出可证实的逻辑缺陷、边界遗漏或回归风险（附文件:行号与触发条件）；若无实质缺陷直说 LGTM。"
  ```
  *(注：若存在未追踪新文件，先将其与 `git diff HEAD` 一并传入 stdin 或在提示词中列出新文件路径供 `Read` 读取。)*

- **高危场景升 `high`**：
  涉及**并发/异步竞态与状态机、跨模块核心架构契约变更、安全鉴权与边界审计**（或常规修复两轮仍未收敛）时，将 `--effort medium` 改为 `--effort high`。

- **配额 / 认证兜底**：
  - `--fallback-model sonnet` 已原生兜底 Opus 过载或限流；
  - 若本机未装 `claude` 或返回 `OAuth session expired` 等认证错误，不反复重试、不自行提取凭据：若 `gemini` CLI 可用可回退只读审查，否则由独立上下文 L2 子代理执行只读复核，并在交付末尾用一行提示用户执行 `claude` 刷新登录态。

## 3. 验收闭环纪律
- 跨家族审查返回的意见视为**待核验证据**：主模型核对真实代码与单测结果后采纳有效项修复，剔除脱离上下文的误报，不盲从也不自评全对。
