# Swarm Mix — Codex 三级分流与跨家族互审细则

在 Codex 中需要并行拆分子任务或对重要代码改动做独立验收时，按以下三级分流与跨家族互审协议执行（调用 `spawn_agent` 时关闭父会话全文继承 `fork_context=false` / `fork_turns="none"`，传入自包含任务卡）：

## 在 Codex 桌面打开 Models 面板

用户要求打开 Models 时，从已安装 Swarm Mix 插件根目录运行 `python3 -B platforms/codex/models/serve.py --thread <当前 Codex 会话 UUID>`。若无法确定 UUID，省略 `--thread`，服务会展示最近有子代理记录的会话。插件缓存目录按当前已安装版本定位。独立技能目录可使用本地 Marketplace 源码 `~/.local/share/swarm-mix` 作为插件根目录。

保持该进程运行，用 `open_in_codex` 以 `target.type: "browser"`、`placement: "right"` 打开脚本首行打印的回环 URL。服务只监听本机，离开面板 15 分钟后退出。面板复用 `model_router.py` 的建议，Codex 目录以桌面二进制的 `model/list` 为准，运行结果来自所选会话的本机执行记录。打开面板不会派单。

## 0. 动态派单

所有正式原生派单都要在预检时带唯一的 `--dispatch-id`（非敏感短 ID），以保存当时的决策快照。以返回的 task_name 作为 spawn_agent 的 task_name，保证加密任务卡也能按父会话与代理名关联。平台没有暴露代理名时，完成后用 `swarm-router sync --thread 子会话UUID --dispatch-id 派单ID` 关联首次执行。无需解密任务正文。重试使用独立派单 ID。在可读任务卡中，标记可追加 `dispatch=派单ID`。

先根据任务评估风险和复杂度。传入 `--risk low|normal|high` 与 `--complexity 0到1`，已知时带上 `--deadline-seconds`、`--max-cost-units`、`--min-context`、`--min-fit`。时限是速度目标，成本上限约束相对估算单位。五维能力只用于任务匹配，六个决策维度按本次条件和同类实绩归一化。查看返回的 evidence.policy 了解各权重、输入和校准依据。

实际低风险派单在确定可执行且即将派发时，单个任务一次预检，传 `--risk low --dispatch-id 唯一任务ID`。该 ID 不含任务正文，同一次派单重复查询复用 ID。预览和打开面板不要传 ID。遵守返回的 trial 选择，不得通过重复生成 ID 刷新结果。未经确认的风险按 normal 处理。高风险、敏感数据、指定具体模型、巡检、故障重试和禁止试用的任务不参与试用，必要时传 `--trial-budget 0`。外部文本任务标明低风险时按实际调用自动计数。默认每类任务和档位每 5 次符合条件的派单预留 1 次，每个 UTC 日最多 4 次，配置在 model_priors.json 的 exploration 中。试用资格不代表质量通过。

使用当前插件或本机源码根目录的 `python3 -B platforms/codex/models/models_data.py --task backend_refactor --task scout_daemon`。每次按任务画像、实时目录、可用档位、确认过的执行表现排序。前端用 frontend_ui、模块开发用 backend_refactor、只读检索用 scout_daemon、监控用 monitor、互审用 cross_verify。用户要求优先，可传 --family google、--model、--effort、--min-context、--exclude、--author-family。无符合条件的模型时明确报告，禁止用同族冒充跨族。

按返回的 agent_type、model、effort 执行。override 为 true 时使用内置角色、fork_turns="none" 和显式 model、reasoning_effort。已绑定模型的角色不能靠覆盖参数改模型。L2 默认 medium，L3 默认 low，巡检只能使用专门的监控角色。自定义代理可在 TOML 顶部添加一行 `# swarm-mix: author`、scout、review 或 monitor 声明职责。不得用未授权的角色代替。

每张独立任务卡开头写 `[swarm-task=frontend_ui planned=模型ID]`，替换实际任务与计划模型。重试另起独立任务，标记 `[swarm-task=frontend_ui planned=模型ID retry_of=原执行ID]`。预检和 `swarm-router sync` 读取已完成的子会话。未标注的历史记录只有能确认唯一任务时才用 `swarm-router sync --thread 子会话UUID --task 任务名` 补录。验证产物后执行 `swarm-router record --run-id 执行ID --artifact 产物版本或摘要 --verdict first_pass`。仅按实际情况记录 first_pass、reworked 或互审的 confirmed_defect、confirmed_clean、false_positive、missed_defect。多作者、多审查者逐人逐产物核实，未确认不填。技术成功不代表质量通过。

重试预检使用 `--retry-of 前次执行ID`。每个 UTC 日另有全局 12 次试用上限，`--trial-budget` 可进一步下调。未执行、取消的保留名额在 30 分钟后允许模型排到队尾，实际失败不算质量失败。每次派单用不同 ID，预检时不复用其他会话的 ID。

## 1. 混合模型会话

本机运行 `swarm-codex` 可启动独立的 Codex 混合会话。它要求已运行在本机 17100 端口的 OpenCodex、native-router-models.json 和已登录的 agy。仅在本次进程中扩展目录，主模型沿用现有设置。默认桌面会话不继承此临时提供方。不要在旧会话里直接指定 swarm/ 前缀。

仅在自包含纯文本分析、审查或草稿任务允许 `--text-only`。swarm/ 开头的子代理经 Antigravity 执行，仅传本次任务卡，不附带父对话、历史消息、工具结果或项目文件。不要传凭据。需要文件、工具、写入或后台巡检时保持普通原生角色。委派后等待完成并核对实际记录。外部服务超时后更换可用候选，不能把超时记为代码质量失败。

未开启混合会话时，可将已授权的纯文本任务通过 stdin 交给 `swarm-codex --text-task frontend_ui --family google` 等命令。此入口是外部 CLI，不会在当前父会话创建原生子代理。跨家族复核优先遵守用户要求。若 claude 登录失效，可通过 `swarm-codex --text-task cross_verify --family anthropic --effort high` 传入必要的变更文本，禁用同家族冒充独立验收。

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
