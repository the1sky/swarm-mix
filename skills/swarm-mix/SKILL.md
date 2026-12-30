---
name: swarm-mix
description: 跨平台多代理三级算力分流与跨模型家族互审，支持在 Codex 桌面打开 Swarm Mix Models 面板。每次调用多代理工具或执行跨模型代码验收前必须读取。
---

# Swarm Mix · 2.7.0

三端使用公共模型目录、能力画像、动态六维决策、限额试用与执行证据。先根据实际工具和宿主读取对应的细则。简单任务由主会话完成。用户指定模型、权限、材料范围和任务边界优先。

## 公共入口

- Codex 默认入口 `swarm-codex` 使用宿主原生配置。`--doctor` 检查通道，`--mixed` 显式启用旧网关，`--mac-studio` 使用单独的 oMLX 配置。安装和自动更新保留用户的提供方选择。旧会话与新会话可能使用不同通道。

- Models 中的评分模拟使用只读原生预检，调整目标耗时、复杂度、风险、成本和上下文不会创建派单。评分变化来自历史快照，按实际通道、模型和档位区分。
- 接入受信任 CI 时，先同步真实执行，再由验收方按插件根目录 docs/feedback.md 绑定唯一作者产物和检查清单。使用 swarm-router feedback run 执行已授权的验收套件或由独立验收方导入结构化结果。代理不得自行给自己的输出标记验收通过，未核实的普通工具退出码不得作为质量判断。

- `swarm-router --host agy|claude|codex -m` 查询建议。五维能力用于模型匹配，六项决策权重按风险、时限、相对成本上限、复杂度、容量与同类执行反馈计算。
- `swarm-dispatch --host 宿主 --task 任务` 查询原生派单，正式委派使用唯一 --dispatch-id 与真实父会话 --session-id。Codex 角色预检按 Codex 细则执行。加 --run 时只处理经授权的自包含标准输入，由独立 CLI 或配置的外部端执行，不额外创建转发代理。可选 --channel agy-cli、claude-cli、codex-bridge，或自动发现/配置于 `~/.config/swarm-mix/providers.json` 的外部通道（如 qwen-cli、opencode-cli、cursor-agent-cli、openai-compat；模板见 `data/providers.example.json`）。高风险场景不强制试用，明确指定模型时不可悄悄换型。
- `swarm-models --host 宿主` 以本机私有地址展示三端派单决策、试用和实绩，按实际宿主打开浏览器。不要转发本机访问地址。
- 只有已验证的具体产物才执行 `swarm-router record --run-id 执行ID --artifact 产物版本 --verdict 结论`。编码结论为 first_pass 或 reworked，互审结论为 confirmed_defect、confirmed_clean、false_positive 或 missed_defect。猜测、未登录、超时或多人混合结论不得记为质量失败。
- 互审显式传作者家族。回读实际模型、工具退出码和证据后作出最终判断。身份不符时，不把执行当作指定模型已通过。未经授权不得对外发送任务内容或扩大权限。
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
