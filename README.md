# DGS Governance Plugin

DGS 是一套面向 AI 项目的文档治理插件和模板。

它用于保持产品需求、技术架构、视觉设计、工程实现和并行 Agent 之间的一致性。

## 目标平台

- OpenAI Codex
- Claude Code
- Google Antigravity

Aider 不属于本项目的目标适配范围。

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

当前版本提供治理规范、原型模板和平台接入约定。
MCP Server、CLI 和 Hook 的生产实现仍需按三期计划开发。
本仓库不会包含任何项目私有资料、用户数据、凭据或本机全局规则原文。

## 快速开始

1. 复制 templates 到目标项目
2. 创建 docs/governance/
3. 填写 document-registry.yaml 和 current-revision.yaml
4. 将项目级治理入口加入项目 AGENTS.md 或 GEMINI.md
5. 按 phases/ 文档逐步启用闭环

