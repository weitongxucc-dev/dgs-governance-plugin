> 适配设计草案。以下命令、MCP 与事件映射尚未在宿主中验证，不要直接配置。当前可用手工入口和[离线声明检查](../../cli/README.md)。

# Codex 接入

## 规则入口

Codex 项目使用项目根目录 AGENTS.md。

项目规则中加入：

进入项目后读取 docs/governance/current-revision.yaml、docs/governance/session-brief.md 和 docs/governance/document-registry.yaml。

## MCP

Codex 可以在用户级或项目级配置中登记 DGS MCP Server。

建议配置：

server name: dgs_governance
command: dgs-governance-mcp
args: serve

## 工作流程

session start 运行 governance status。
编辑前检查治理版本。
提交前运行 governance validate。
任务结束刷新 session brief。

