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

主控在授权范围内统一修改 PRD.md、DESIGN.md、AGENTS.md、docs/architecture/ 和 docs/governance/。

子线程修改自己的业务代码和测试，通过变更清单报告产品、架构、权限和设计影响。

## 版本同步

任务依赖的领域过期时，暂停相关工作，重读并说明失效规则、调整与验收。无关领域照常。

## 产品与体验

实现前从治理入口找到体验检查单。后台能力也要明确来源、用户入口、权限、关联页面、失败与取消、结果去向和原入口处理。项目特有的视觉决定留在设计权威中。

## 代码质量

模块保持单一职责，依赖方向明确，领域逻辑不依赖 UI，页面不直接操作数据库，外部服务通过适配层接入，错误、取消、权限和恢复必须有测试。

## 任务收口

提交前按项目可用工具检查，向主控交付变更清单。使用试验检查器时采用 docs/governance/manifests/<task-id>.json。

