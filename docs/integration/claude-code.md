> 适配设计草案。以下命令、MCP 与事件映射尚未在宿主中验证，不要直接配置。当前可用手工入口和[离线声明检查](../../cli/README.md)。

# Claude Code 接入

## 规则入口

项目规则由项目文件和 Claude Code 配置共同提供。

## Hook 映射

SessionStart 调用 governance status。
PreToolUse 检查治理版本。
PostToolUse 收集修改文件。
Stop 调用 governance validate 和 governance brief。

## MCP

通过 Claude Code 的 MCP 配置接入 dgs-governance-mcp。

治理文件仍然保存在项目目录，MCP 只负责读取状态和执行治理操作。

