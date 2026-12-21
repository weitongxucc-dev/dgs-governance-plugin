# 项目 Agent 工作规则

## 权威文档

- 产品需求：PRD.md
- 技术架构：docs/architecture/
- 视觉设计：DESIGN.md
- 页面流程：docs/design/
- 工程规范：docs/development.md
- 文档治理：docs/governance/

## 开始工作

开始代码修改前读取 current-revision.yaml、session-brief.md 和 document-registry.yaml，再读取任务相关文档。

## 文件权限

主控统一修改 PRD.md、DESIGN.md、AGENTS.md、docs/architecture/ 和 docs/governance/。

子线程修改自己的业务代码和测试，通过变更清单报告产品、架构、权限和设计影响。

## 版本同步

治理版本落后时进入 context_stale。重新读取最新文档并确认后才能继续修改代码。

## 代码质量

模块保持单一职责，依赖方向明确，领域逻辑不依赖 UI，页面不直接操作数据库，外部服务通过适配层接入，错误、取消、权限和恢复必须有测试。

## 任务收口

提交代码前运行治理检查，并提交 docs/governance/manifests/<task-id>.yaml。

