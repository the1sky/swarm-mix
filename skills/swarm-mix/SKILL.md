---
name: swarm-mix
description: 跨平台多代理三级算力分流与跨模型家族互审，支持在 Codex 桌面打开 Swarm Mix Models 面板。每次调用多代理工具或执行跨模型代码验收前必须读取。
---

# Swarm Mix：多端统一异构编排入口 (`swarm-mix` v2.3.3)

本技能将「**3 层动态模型能力画像与自适应路由 (`model_router.py`)**」、「**单模型快审免建壳直调（`N=1` Fast-Path）**」、「**L1 旗舰攻坚 / L2 均衡编码 / L3 轻量检索**」三级分流、「**跨模型家族强制互审（默认 Medium，并发/架构/安全高危升 High）**」与「**多端分模型 Token 消耗审计 (`swarm-tokens`)**」统一封装为单包多宿主规范。各宿主（Antigravity / Claude Code / Codex）**均支持 100% 独立零依赖运行**，同时在检测到本机其它厂商 CLI 时自动解锁跨厂专长调度。简单问答与单点明确小改由主会话直接完成（子代理数 = 0）；用户单次对话口头指定的模型要求始终高于本规则。

## 单模型跨家族快审快通道（`N=1` 免建壳直调，优先判定）

当用户仅要求 **1 个**异构模型对**架构/设计方案**（含会话 `brain/` 临时产物）或**代码改动**做独立验证/挑刺（如「用 `gpt-6.2-astra` 验证下方案」「让 Opus 审一下提交」），且无多模块并行读写需求时，**严禁拉起完整 Swarm 看板、`swarm(models)` 或 `hydrogen` 薄壳 Worker**（直接省去 50s+ 多跳建壳与留言板中转开销），由主会话单次命令直调完成：

1. **点名 GPT / Codex 模型（或 Antigravity / Claude 主会话需跨池调 GPT 快审）**：
   - 若被审方案位于仓库外的会话 `brain/` Artifact 目录，**必传 `-f / --file <绝对路径>`**（可重复传多个文件）由桥接器预读直注 `stdin`，避免 `codex` 仓库只读沙箱漏读仓外文档：
   ```bash
   python3 "<本SKILL所在目录>/scripts/codex_bridge.py" --mode review --cwd "<仓库目录>" \
     --model <如 gpt-6.2-astra> --effort <medium|high> \
     --file "<方案.md绝对路径>" --file "<契约.json绝对路径>" \
     "<具体审查重点：对照仓库真实代码核验架构耦合、并发锁与边界漏洞>"
   ```
2. **点名 Claude 模型（Codex 主会话或本机已安装 `claude` CLI）**：
   ```bash
   cat "<方案绝对路径>" | env -u CLAUDECODE claude -p \
     --model opus --effort <medium|high> --fallback-model sonnet \
     --tools Read,Grep,Glob --permission-prompts none \
     "<具体审查重点>"
   ```
3. **升级为完整多代理编排的唯一条件**：① 需 **`≥ 2` 个异构模型并行盲审对质**（如 `Claude Opus` + `GPT-6.2-Astra` 同时会审）；② 需在 Antigravity 内调用本机无独立 CLI 的原生异构模型（此时仅建 1 个审查 Worker，禁起 `monitor`）；③ 存在多角色并行编码 + 验收闭环。命中上述条件时再读取下方对应宿主细则。

## 按当前宿主环境按需读取唯一对应细则（禁止全读）

识别你当前所处的运行环境，**仅读取对应的那一份协议文件**并严格执行：

1. **Antigravity 环境**（当前工具列表含原生 `swarm` 工具）：
   → 读取同目录下的 [references/antigravity.md](references/antigravity.md)
2. **Claude Code 环境**（当前工具列表含 `Agent` / `Task` 工具，不含原生 `swarm`）：
   → 读取同目录下的 [references/claude-code.md](references/claude-code.md)
3. **Codex 环境**（当前工具列表含 `spawn_agent` / `start_delegated_task` 或处于 OpenAI Codex 会话）：
   → 读取同目录下的 [references/codex.md](references/codex.md)

用户要求打开 Codex 的 Swarm Mix Models 面板时，执行 Codex 细则中的桌面面板入口。

## 动态能力探测与自适应路由 (`model_router.py` / `swarm-router`)

Codex 使用宿主细则中的实际派单入口，按本次任务评估风险、复杂度、时限和预算。低风险正式派单用稳定的独立派单 ID 参与限额试用。预览与刷新面板不消耗试用名额。

派发多代理任务前，可运行零依赖脚本 [scripts/model_router.py](scripts/model_router.py)（安装后注册为 `swarm-router`），融合 **L1 本地硬目录与实时配额 + L2 五维基准画像 (`data/model_priors.json`) + L3 历史通过率贝叶斯校准** 自动输出最优派单表（未安装其它厂商 CLI 时静默回退至当前宿主原生模型池，零报错）：

```bash
python3 "<本SKILL所在目录>/scripts/model_router.py" --host auto -m       # 输出当前宿主各子任务最优模型与跨厂兜底表
python3 "<本SKILL所在目录>/scripts/model_router.py" sync
python3 "<本SKILL所在目录>/scripts/model_router.py" record \
  --run-id "<实际执行 ID>" --artifact "<已核实的产物版本>" --verdict first_pass
```

## Token 消耗审计与实时盯盘 (`swarm-tokens`)

当用户询问当前或历史 Swarm / 多代理任务的 Token 消耗、缓存命中率或分模型算力占比时，直接运行同目录下的零依赖脚本 [scripts/swarm_tokens.py](scripts/swarm_tokens.py)（安装后亦注册为全局命令 `swarm-tokens`）：

```bash
python3 "<本SKILL所在目录>/scripts/swarm_tokens.py" --markdown          # 查看最近一次多代理会话账单（可选 --host agy|claude|codex 或 --id <前缀>）
python3 "<本SKILL所在目录>/scripts/swarm_tokens.py" --list -n 10        # 列出近期跨端 Swarm / 子代理会话总览
swarm-tokens --watch 3                                                  # 终端每 3 秒实时刷新运行中 Swarm 的各 Worker 消耗
```
