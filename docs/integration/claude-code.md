# Claude Code 接入指南

> **验证口径**：`[本机实测]` Claude Code `2.1.307`（协议探测、4 种项目形态实测读回、`PreToolUse` 合法对照与阻断实跑）；`[待跨端复测]` 完整 9 组跨宿主真会话由 Bug 调查/PR 评审独立复核。

## 1. 既有规则保护与 4 种项目形态（核心红线）

实测证实：在仅有 `AGENTS.md` 的项目中，Claude Code `2.1.307` 会自动回退加载 `AGENTS.md`；**一旦新建不含 `@AGENTS.md` 的 `CLAUDE.md`，该回退链立即断开，原 `AGENTS.md` 完全失效**。

因此 `dgs install --hosts claude-code --confirm` 严格遵守：
- **绝不创建或修改**项目根 `CLAUDE.md` 与 `AGENTS.md`，也**绝不触碰** `~/.claude/CLAUDE.md` 或 `~/.claude/settings.json`；
- 规则入口一律写入插件独占文件 **`.claude/rules/dgs-governance.md`**（含 `<!-- dgs-managed:start ... -->` 边界）；
- 4 种项目形态（仅 `AGENTS.md` / 仅 `CLAUDE.md` / `CLAUDE.md` 含 `@AGENTS.md` / 空项目）实测均为既有规则 + DGS 规则**各加载 1 次、零失效、零重复**。

## 2. 实测 Hook 协议（`.claude/settings.json`）

`dgs install` 将以下 4 个事件增量合入项目 `.claude/settings.json`（保留用户已有全部 hooks，按 `dgs-hook-id` 去重与无损卸载）：

| 事件 | Matcher | stdin 关键字段（`snake_case`） | 输出阻断协议 |
|---|---|---|---|
| `SessionStart` | 无 | `cwd`, `session_id`, `hook_event_name`, `source`, `transcript_path` | `hookSpecificOutput.additionalContext` |
| `PreToolUse` | `Write\|Edit\|MultiEdit\|NotebookEdit\|Bash` | 同上 + `tool_name`, `tool_input`, `tool_use_id` | `exit 0` + `hookSpecificOutput.permissionDecision: "deny"`（同时兼容 `exit 2`） |
| `PostToolUse` | `Write\|Edit\|MultiEdit\|NotebookEdit\|Bash` | 同上 + `tool_response`, `duration_ms`（被阻断时不触发） | `{}` |
| `Stop` | 无 | 同上 + `stop_hook_active`, `last_assistant_message` | `{}` |

## 3. 隔离验证命令

```sh
python3 -B cli/dgs.py install --project-dir <isolated-repo> --hosts claude-code --confirm
python3 -B -m unittest tests/test_installer_protection.py tests/test_host_adapters.py -v
```

> 注意：实测单独使用 `--setting-sources project` 会跳过用户登录态，真会话验证请保留默认 `user,project` 并结合「合法写入成功落盘」对照组验证。
