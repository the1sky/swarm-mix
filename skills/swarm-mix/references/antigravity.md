# Swarm Mix · Antigravity

## 原生 Swarm

简单问答直接处理。需要并行工作时先读取 `swarm(action="models")`，用实际型号、档位和配额运行统一预检。候选模型必须来自当前宿主清单。保留用户点名的模型、档位与权限约束。单个子任务一个稳定的派单 ID。命令中的 session ID 是实际父会话 UUID。

```bash
swarm-dispatch --host agy --task frontend_ui --risk low --effort medium \
  --session-id "$SESSION_ID" --dispatch-id "$DISPATCH_ID" --agy-models-json "$MODELS_JSON"
```

未安装全局命令时，可直接调用技能目录里的 `python3 -B scripts/swarm_dispatch.py`。省略派单 ID 只预览。正式派单时，用返回的 task_name 和 model 创建 Worker。将 `[swarm-task=frontend_ui planned=模型ID dispatch=派单ID]` 放在任务第一行。只读检索、编码、互审按实际职责分配，明确文件所有权。长任务按需巡检。不得启动额外模型消耗试用名额。

Worker 执行完毕，在本人最后一条看板消息首行写 `[swarm-complete=派单ID]`。结束后执行 `swarm-dispatch sync --dispatch-id "$DISPATCH_ID"`。核心证据是当前 Worker 的 applied_model、实际推理记录和完成标记。仅有停止状态、留言关键词或验收建议不得计为成功或返工。中途换模型时拆分派单并保存原始失败证据。

## CLI 宿主

只有 define_subagent / invoke_subagent 时，以预检给出的 task_name 定义单次角色，使用同样的首行标记，完成后执行 sync。CLI 的模型别名可能映射到不同型号，必须回读实际模型和档位。若用户锁定型号而原生工具无法保证，改用明确指定的可用 CLI 通道，或报告限制。调用成功与指定模型命中分别报告。

## 跨厂商

独立审查必须显式传入实际作者家族，例如 `--author-family google`。使用统一入口的 `--run` 处理允许交给外部模型的自包含文本。通道按六项得分选择或由用户指定。CLI 不假装成原生 Worker。

```bash
swarm-dispatch --host agy --task cross_verify --author-family google --run < approved-review.txt
```

需要在其他工作区执行文件操作时，先确认授权范围及对应宿主工具能力。外部只读文本不能胜任需要实际访问仓库的审查。遇到通道故障，分别记录失败和重试；不要把故障归因成编码质量。默认不改变配额或支付设置。

## 观察与验收

Antigravity 侧边栏 Models 可查看动态推荐、六项权重和样本。选择「派单回放、评分模拟与变化」或运行 `swarm-models --host agy` 打开完整三端面板。真实验收由验收方通过 `swarm-router feedback` 绑定产物或使用 `swarm-router record` 提供精确执行及产物 ID。用 `swarm-tokens --host agy --markdown` 查看消耗。
