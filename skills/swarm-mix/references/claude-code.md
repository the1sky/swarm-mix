# Swarm Mix · Claude Code

## 原生 Agent

简单任务在主会话中完成。授权委派时，从当前会话可调用的模型中选择，并限制子任务的权限和文件所有权。不要因为角色名预设执行模型。

```bash
swarm-dispatch --host claude --task backend_refactor --risk normal --effort medium \
  --session-id "$SESSION_ID" --dispatch-id "$DISPATCH_ID" --claude-models "$AVAILABLE_MODELS"
```

SESSION_ID 为实际父会话 ID。AVAILABLE_MODELS 为本次档位可用的模型 ID 或别名，逗号分隔；没有可靠清单时省略该参数，检查登录与宿主支持。未安装全局入口时用技能目录的 `python3 -B scripts/swarm_dispatch.py`。省略派单 ID 只预览。未登录不能报告原生派单成功。

按预检的 model 与 effort 指定 Agent。使用已注册角色时，确认其模型设置与预检一致。插件角色带 swarm-mix: 前缀，独立安装使用裸名。角色不能满足要求时选用可指定该模型的等权限角色。L2 常规编码、L3 检索和跨家族复核分别限定职责。第一条任务消息必须以 `[swarm-task=backend_refactor planned=模型ID dispatch=派单ID]` 开头，替换实际字段。不要继承不必要的父会话上下文。

完成后执行 `swarm-dispatch sync --dispatch-id "$DISPATCH_ID" --agent-id "$AGENT_ID"`，AGENT_ID 为真实子代理 ID。用原生记录核对最终模型、档位、完成状态和用量。无法识别的档位标成未知。未获独立验收结论不记录质量。

## 跨家族调用

单模型文本审查可直接调用下方入口。只向已授权的模型传入必要内容。作者家族取实际执行模型，审核时排除同家族。能力不足或没有异构可用通道时明确说明。

```bash
swarm-dispatch --host claude --task cross_verify --author-family anthropic --run < approved-review.txt
```

用户指定厂商、模型或执行渠道时用 --family、--model、--channel。外部命令回传实际身份及结果，失败后新派单传 --retry-of。跨宿主只读文本与原生开发任务分开统计。用 `swarm-models --host claude` 查看三端回放和当次决策。账单使用 `swarm-tokens --host claude --markdown`。
