# Google Antigravity 接入

## 规则入口

可以使用项目根目录 AGENTS.md、GEMINI.md 或 .agents/rules/。

建议让规则文件只保存入口和硬约束，将完整流程放在 docs/governance/README.md。

## 组件映射

- Rules 对应项目硬约束
- Skills 对应治理工作流
- MCP 对应动态治理状态和操作
- Hooks 对应自动检查
- Custom Agents 对应主控和专项线程

## 工作流程

启动时读取治理版本和会话摘要。
编辑前检查上下文是否过期。
任务结束生成变更清单并刷新摘要。

