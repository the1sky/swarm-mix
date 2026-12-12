# 三端执行质量反馈

Codex、Claude Code 和 Antigravity 共用 `swarm-router feedback`。父会话或 CI 先同步实际执行，取得真实的派单 ID 和执行 ID。提交者生成一份只包含该执行产物的不可变快照。多人修改同一分支时，对每份作者产物分别生成摘要，再分别验收。

## 绑定产物

由负责验收的本地操作方运行 `swarm-router feedback bind < binding.json`。以下 ID 和摘要为示例，应替换为实际值。CI checkout 可以用 `git:<完整提交哈希>`。离线产物或报告可以用 `sha256:<完整摘要>`。

```json
{
  "decision_id": "example-dispatch",
  "run_id": "example-run",
  "artifact": "git:0123456789abcdef0123456789abcdef01234567",
  "required_checks": ["test", "build"]
}
```

绑定时会核对派单、执行、宿主、父会话和通道。只有已观察到实际模型的成功执行可以绑定。对同一个执行重复提交相同绑定是幂等操作。

## CI 自动验收

在独立验收使用的干净 Git checkout 中执行。让 CI 预先定义需要通过的完整验收检查、准备与绑定一致的 checkout，并把检查命令作为自己的参数传入。`identity.json` 只保留上述绑定的 `decision_id`、`run_id`、`artifact`。

```bash
swarm-router feedback run --kind test --timeout 120 -- python3 -B -m unittest discover -s tests < identity.json
swarm-router feedback run --kind build --timeout 300 -- make build < identity.json
```

CI 包装器在检验前后核对 Git HEAD 和工作区。命令退出码为 0 且已登记的检查全部通过时，记录 `first_pass`。正数非零退出记为检查失败，超时、信号终止或无法启动记为未知，以上情况都返回退出码 1，质量保持未确认。检查失败后重跑不能自动改判首过。验收方核查后，可通过 `independent` 一次提交全部已注册检查和明确结论，裁定尚无质量结论的 CI 记录。工作区、绑定或结果冲突时返回退出码 2。拒绝从 JSON 读取命令。构建须把中间文件放在 checkout 之外，或通过项目已有的忽略规则排除中间文件。

## 导入独立验收结果

跨机器 CI 或独立验收方可调用 `swarm-router feedback < result.json`。CI 负责校验实际被测试的产物和输出来源。以下示例要求先完成作者产物绑定。

```json
{
  "decision_id": "example-dispatch",
  "run_id": "example-run",
  "artifact": "git:0123456789abcdef0123456789abcdef01234567",
  "source": "independent",
  "checks": [
    {"kind": "test", "status": "failed"},
    {"kind": "build", "status": "passed"}
  ],
  "verdict": "reworked"
}
```

明确确认原产物存在需要返工的缺陷后才提交 `reworked`。如果目前只知道测试失败或检查结果仍在核实，可以省略 `verdict`。这个检查记录会显示在面板，质量评分仍保留为未知。确认首次提交通过全套验收检查后可提交 `first_pass`。可用的检查类型是 `test`、`build`、`review`，状态是 `passed`、`failed`、`unknown`。通过 `unknown` 标记无从判断的结果。

互审时，将审查报告的不可变摘要放入 `artifact`，将已绑定的作者执行和产物分别放入 `reviewed_run_id` 和 `reviewed_artifact`，并在绑定中登记 `required_checks: ["review"]`。独立验收方逐项复核审查结果后，以同一身份字段和 `source: "independent"` 提交验收。`confirmed_defect` 与 `confirmed_clean` 对应 review 检查通过，`false_positive` 与 `missed_defect` 对应检查失败。作者质量若也有明确结论，需要对作者产物独立提交结果。

这些接口信任有本地写权限的验收操作方及其 CI 配置。由受信任的发布或验收流程调用，并限制模型执行进程对验收配置和本地反馈库的访问。工具退出记录可用于诊断，授权验收流程负责判定质量。持久化内容限于关联 ID、产物摘要、检查状态及最终结论。
