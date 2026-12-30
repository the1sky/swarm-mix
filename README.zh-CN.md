<h1>
  <img src="./assets/logo.svg" align="left" width="44" height="44" alt="Swarm Mix Logo" />
  Swarm Mix (<code>swarm-mix</code>)
</h1>

[English](./README.md) | **简体中文**

一套同时兼容 **Google Antigravity**、**Claude Code** 与 **OpenAI Codex** 的多宿主插件，为多代理协作注入默认的**三级算力分流**与**跨模型家族强制交叉审查**。

## 核心作用

- **三级算力分流**：核心攻坚用旗舰（`L1`）、常规模块编码用均衡档（`L2`）、只读检索/文档/守护用高速轻量档（`L3`），避免杂务空耗旗舰配额。
- **跨家族强制互审**：独立验收节点（`verifier`）强制切换至异构模型家族（Gemini ↔ Claude、Claude ↔ OpenAI Codex），日常用 `Medium`，并发/核心架构/安全变更自动升 `High`。
- **多端 Token 透明账单 (`swarm-tokens`)**：补齐官方 Swarm 面板无 Token 统计的空白，支持按 Worker / 模型梯队查看新增输入、缓存命中率、输出消耗及空转守护进程告警。

---

## 安装方式

### 1. 自然语言安装（直接复制发给 Agent）

在 **Antigravity**、**Claude Code** 或 **Codex** 对话框中直接发送（统一克隆至 `~/.local/share/swarm-mix`，不污染当前项目目录）：

**自动识别本机客户端一键安装 / 更新（推荐）**
```text
请帮我从 https://github.com/the1sky/swarm-mix.git 安装或更新 swarm-mix（克隆到 ~/.local/share/swarm-mix，若已存在则先 git pull），执行 ./install.sh 完成本机客户端配置，并运行 ~/.local/bin/swarm-router --host auto -m 验证路由表生效。
```

**仅在当前客户端独立安装（不改动其它工具目录）**
```text
请从 https://github.com/the1sky/swarm-mix.git 仅为我当前正在使用的这个客户端安装 swarm-mix 插件与技能（不要修改本机其它 Agent 客户端配置），装好后运行 model_router.py --host auto -m 验证。
```

### 2. 一行命令全平台安装（自动识别 Antigravity / Claude Code / Codex）

```bash
git clone https://github.com/the1sky/swarm-mix.git && cd swarm-mix && ./install.sh
```

> 本地维护软链同步模式：`./install.sh --link`

### 3. 各客户端原生命令安装

**Claude Code**
```bash
claude plugin marketplace add https://github.com/the1sky/swarm-mix.git
claude plugin install swarm-mix@swarm-mix-local
```

**Google Antigravity**
```bash
git clone https://github.com/the1sky/swarm-mix.git ~/.gemini/config/plugins/swarm-mix
# 或使用 CLI：agy plugin install ./swarm-mix
# 或项目仓库级共享：git submodule add https://github.com/the1sky/swarm-mix.git .agents/plugins/swarm-mix
```

**OpenAI Codex**
```bash
git clone https://github.com/the1sky/swarm-mix.git ~/.codex/plugins/swarm-mix
~/.codex/plugins/swarm-mix/install.sh
```

**仅安装技能层（`npx skills`）**
```bash
npx skills add https://github.com/the1sky/swarm-mix --skill swarm-mix -g
```

---

## 2.7.0 原生 Codex 与独立模型通道

`swarm-codex` 直接运行 Codex，沿用已有提供方。全新默认配置使用 OpenAI，无需 OpenCodex。安装前后会比对提供方和模型目录。升级不会自动修改已有的全局混合配置。

| 入口 | 行为 |
|---|---|
| `swarm-codex --doctor` | 检查配置、CLI 登录状态和本机端口，无模型调用 |
| `swarm-codex --diagnose < error.txt` | 只输出错误类别。单独的 429 无法证明额度耗尽 |
| `swarm-codex --mac-studio` | 使用已有的 `mac-studio-deepseek` 配置，依赖 `mac_studio_omlx` 和本机隧道 |
| `swarm-codex --mixed` | 单次兼容会话，需要 OpenCodex、Antigravity 和 native-router-models.json |
| `swarm-codex --migrate-native` | 仅迁移旧版托管的全局配置，保留私有备份与 `codex -p swarm-compat` |

Models 面板的「模型与通道」展示新会话默认配置和本机依赖，「会话执行」按记录展示实际提供方。安装、迁移与通道检查使用 Python 3.11+。恢复旧默认时先核对备份后的配置变动，避免覆盖后续编辑。桌面全局切换还需要明确传入 `activate --allow-global-switch`。

## 三端统一派单

运行 `swarm-models --host codex`、`swarm-models --host agy` 或 `swarm-models --host claude` 打开同一套本机 Models 面板。复制命令输出的私有地址到本机浏览器，空闲 15 分钟后服务退出。

- **派单回放**优先展示真实执行、计划偏差、验收状态与重试关系。页面重载会在当前标签页恢复筛选和选中记录。历史筛选独立于实时宿主。
- **评分模拟**调用原生预检逻辑，不执行模型任务，不预留探索机会。候选受当前宿主、已登录通道、任务、能力与成本约束。目标耗时仅影响评分。更改输入会重新计算，部分目录与登录探测缓存 15 秒。
- **评分变化**按任务、宿主、模型、档位、通道回看近 7 或 30 天，比较已保存的候选快照。首尾分差拆分为权重和归一分变化。任务条件不同时不能从分差推断模型能力变化。历史数据不会用今天的值补算。
- **自动验收**由可信 CI 显式绑定不可变产物和必需检查。所有登记检查通过才会写入首过，调用成功和普通工具退出码不用于推断质量。见 [三端执行质量反馈](docs/feedback.md)。

从源码目录运行 `./install.sh` 同步已检测的宿主，再用 `./install.sh --check` 检查版本与脚本一致性。安装器先备份被替换的内容，保留已有角色文件。全局命令链接到源码目录，保留该目录。已安装本机网关时可加 `--desktop-runtime` 同步网关副本，空闲时重启服务。安装器不切换默认提供方。

| 宿主 | 原生载体 | 执行证据 |
| --- | --- | --- |
| Antigravity | Swarm Worker 或 CLI 子智能体 | 父会话、指定名称和实际子会话记录 |
| Claude Code | 显式型号和档位的 Agent | 父会话与带派单标记的子代理 JSONL |
| Codex | 命名角色或动态指定模型 | 子会话、执行轮次和工具结果 |

```bash
swarm-dispatch --host agy --task frontend_ui
swarm-dispatch --host claude --task backend_refactor
swarm-dispatch --host codex --task scout_daemon
swarm-models --host claude
```

上面三个查询仅预览。正式派单传 `--dispatch-id` 和 `--session-id`，并按技能中的宿主细则使用 `task_name` 和任务标记。低风险探索在满足权限、档位和预算后运行。自包含文本可通过 `--run` 从标准输入执行，只允许选择已授权的 CLI 或外部通道。`--host` 代表发起方策略，不能单独证明该宿主已登录或创建了原生代理。实际执行通道和最终模型以回读为准。未知档位不猜测，未验收不记质量。

## 外部通道与 CLI 自动发现（`providers.json`）

Swarm Mix 2.6.0 支持在三端内置宿主之外自动发现与桥接外部 CLI 及 OpenAI 兼容模型端：

- **零配置自动发现**：自动检测本机已安装且可用的 `qwen-cli`（`qwen`）、`opencode-cli`（`opencode`）与 `cursor-agent-cli`（`cursor-agent` / `agent`），并直接纳入 `swarm-router` 能力画像与 `swarm-dispatch --run` 路由候选。
- **自定义 CLI 与 OpenAI 兼容端**：可在 `~/.config/swarm-mix/providers.json`（或通过 `$SWARM_MIX_PROVIDERS` 指定路径）按模板 [`skills/swarm-mix/data/providers.example.json`](skills/swarm-mix/data/providers.example.json) 覆写/关闭预设、接入自定义 `generic-cli`，或注册 `openai-compat` HTTP 端（如 DeepSeek、DashScope Qwen、本地 Ollama）。HTTP 配置仅保存 `api_key_env` 环境变量名，不落盘明文密钥。
- **能力门槛与失败冷却**：纯文本端（`text_only`，如 `openai-compat`）仅用于受控文本执行（`--run`）与 `cross_verify` 互审，完整编码任务要求具备 `agent_tools` 能力；传输失败后自动进入 5 分钟健康冷却并回退其它通道。设置 `SWARM_MIX_EXTERNAL_PROVIDERS=0` 可一键关闭全部外部发现。
- **统一 Token 账单归集**：外部通道执行会输出 `[SWARM_BRIDGE_USAGE]` 遥测，自动汇总进 `swarm-tokens` 与 Antigravity `Swarm Mix` 侧边栏面板。

```bash
mkdir -p ~/.config/swarm-mix
cp skills/swarm-mix/data/providers.example.json ~/.config/swarm-mix/providers.json
swarm-router --host auto -m
echo "Review this diff" | swarm-dispatch --host agy --task cross_verify --channel qwen-cli --run
```

## Token 消耗审计（`Swarm Mix` 侧边栏面板 & `swarm-tokens`）

- **动态路由**结合模型目录、能力先验和按任务归集的执行记录。只有与具体执行、产物关联的确认结论才影响质量分。参见 [Codex 混合会话与归因说明](skills/swarm-mix/references/codex.md)。
- **Antigravity 原生侧边栏**：点击对话右上角 `+` 菜单选择 **Swarm Mix**（或对话内按钮 `sidecar://swarm-mix/swarm_board/`），实时查看四档模型算力色带、各成员与外部桥接通道消耗、多轮 Swarm 单次下钻、紧凑看板摘要与 **Models** 能力路由面板。
- **跨端命令行（`swarm-tokens` & `swarm-router`）**：直接对 Agent 说「查看最近一次 Swarm 的 token 消耗」，或在终端运行：

```bash
swarm-router --host auto -m    # 查看当前宿主 3 层能力画像与各子任务最优派单表
swarm-tokens                   # 查看最近一次 Swarm / 多代理会话的分成员与分模型账单
swarm-tokens --watch 3         # 每 3 秒实时刷新运行中 Swarm 的消耗与缓存命中率
swarm-tokens --list -n 10      # 列出跨 Antigravity / Claude Code / Codex 的近期会话
swarm-tokens --host agy -m     # 输出 Markdown 表格（支持 --json 导出结构化数据）
```

## 使用说明

- **口头指令优先**：对话中显式点名模型时，优先级始终高于本规则。
- **Antigravity 前置项**：新装客户端需确认已在插件面板开启官方内置 **Swarm** 插件。
- **跨家族复核**要求与实际作者不同家族。无可用通道时明确报告独立复核未完成。
## License

[MIT](./LICENSE)
