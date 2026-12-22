# DGS Governance Plugin · 2.0 候选版

先读[默认工作方式与联动规则](docs/framework-v2.md)，再看[产品与界面检查单](templates/experience-review.md)。从用户需求到入口、数据与交付一起判断，按任务影响选择要读的文档。

DGS 是一套面向 AI 项目的文档治理插件和模板。

它用于保持产品需求、技术架构、视觉设计、工程实现和并行 Agent 之间的一致性。

[看完整示例 · 从一句需求到交付](examples/从一句需求到交付.md) · [全局入口模板](templates/codex-global-AGENTS.md) · [项目入口模板](templates/project-AGENTS.md)

## 目标平台

- OpenAI Codex
- Claude Code
- Google Antigravity

三端共用同一份项目规则，接入说明只描述适配目标。

## 包含内容

- 00-DGS-总则.md
- phases/ 一期、二期和三期治理文档
- templates/ 通用治理模板
- skills/dgs-governance/ 治理 Skill
- docs/integration/ 三个平台的接入说明
- mcp/ MCP Server 实现约定
- cli/ CLI 实现约定
- adapters/ 平台适配约定

## 当前状态

已有治理模板、Skill、[离线声明检查器](cli/README.md)和[开源工具隔离验证记录](docs/research/isolated-trials.md)。plugin.json 是仓库自述。尚无可直接安装的跨平台插件、自动通知、生产 MCP 服务或宿主 Hook。
本仓库不会包含任何项目私有资料、用户数据、凭据或本机全局规则原文。

## 快速开始

1. 在仓库根运行 `python -B cli/check.py examples/current.json examples/missing-ui.json`，查看一个只做后台功能的反例。退出码 1 是预期结果。
2. 将最后一个文件换成 `examples/automatic-drafts.json` 重试，完整声明返回 0。样例完全合成。
3. 只读定位现有规则，主控按授权将所需模板**增量合入**实际权威路径。保留团队原有规则与工具，避免整份覆盖。
4. 将 docs/framework-v2.md 和 templates/experience-review.md 作为固定版本参考，登记引用路径。按[项目治理入口](templates/docs-governance-README.md)和三期计划逐步采用。

