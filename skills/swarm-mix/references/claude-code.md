# Swarm Mix — Claude Code 三级分流与跨家族互审细则

在 Claude Code 中委派子代理时，禁止一刀切继承高成本主模型；按职责匹配本插件注册的子代理角色（插件模式下标识带命名空间前缀 `swarm-mix:`，软链模式下为裸名，按当前会话可用 `subagent_type` 列表选取）：

## 0. 动态能力路由预检（支持纯 Claude 独立运行）
派发多代理任务前，可执行一次零依赖能力探测：
```bash
python3 "<本SKILL所在目录>/scripts/model_router.py" --host claude -m
```
- **纯 Claude Code 独立环境**：未安装 Codex / Antigravity CLI 时静默跳过外部桥接（退出码 `0`），100% 在原生 `opus` / `sonnet` / `haiku` 三档间分流。
- **多厂共存专长分流**：检测到本机已登录 `codex` 时，除由 `cross-verifier` 执行跨家族审查外，针对高密算法/复杂状态机子任务（`algorithm_state`）亦可按推荐表调用 `scripts/codex_bridge.py --mode exec --sandbox workspace-write` 协同攻坚；验收闭环后可选执行 `model_router.py record` 沉淀通过率以驱动 L3 贝叶斯自校准。

## 1. 角色三级算力分流

| 层级 | 子代理标识 (`subagent_type`) | 底层模型与推理档位 | 适用职责与边界 |
| :--- | :--- | :--- | :--- |
| **L1 核心攻坚** | 主会话（或显式 `opus`） | 当前主模型 / `Claude Opus (High)` | 跨模块架构设计、核心算法实现、疑难并发/根因排障、最终合入决策 |
| **L2 常规编码** | `swarm-mix:std-author`（或 `std-author`） | `Claude Sonnet (Medium)` | 边界清晰的独立模块开发、接口适配、单元测试补齐、常规缺陷修复（默认 `Medium` 防长思考空转；并行派发时声明互不重叠的文件所有权） |
| **Cross-Verify** | `swarm-mix:cross-verifier`（或 `cross-verifier`） | `Haiku` 薄壳 → **OpenAI Codex 主模型 (`Medium` / `High`)** | 强制跨模型家族 Diff 审查、边界找茬与验收（只报缺陷不改代码，消除同源盲区） |
| **L3 轻量检索** | `swarm-mix:fast-scout`（或 `fast-scout`） | `Claude Haiku (Medium)` | 代码/日志高频只读检索、符号定位、获明确授权时的文档与注释同步 |

## 2. 跨家族互审分级与兜底
- **单模型快审免子代理直调（`N=1`）**：若用户仅要求用单个 GPT/Codex 模型验证一份设计方案或当前改动，主会话直接运行 `codex_bridge.py --mode review --model <slug> [--file <仓外文档路径>]`，无需再套一层 `Haiku` 子代理壳。
- **默认日常审查（`Medium`）**：多代理流中派发 `cross-verifier` 时默认采用 `model_reasoning_effort="medium"`，兼顾跨底座找茬召回率与多轮修复收敛速度。
- **高危场景升 `High`**：任务涉及**并发/异步竞态与状态机、跨模块核心架构契约变更、安全鉴权与边界审计**（或常规修复两轮仍未定位根因）时，在任务卡首行注明 `[高危: high]`。
- **跨池故障兜底**：
  - Codex 主模型限流 → `cross-verifier` 自动降级尝试 `gpt-6-luna (medium)`；
  - 本机未装 `codex` 或离线/认证过期 → 主会话改派独立上下文的 `opus` 只读审查子代理兜底，并在交付时注明“Codex 不可用，本次为同系独立上下文审查”。

## 3. 派单纪律
1. **文件所有权隔离**：并行启动多个 `std-author` 前，必须在各自任务卡中写明独占修改的文件列表，禁止两个编码节点同时编辑同一文件。
2. **审查与修改分离**：`cross-verifier` 只输出带 `文件:行号` 与触发条件的缺陷清单，修复动作交回对应 `std-author` 或主会话执行。
