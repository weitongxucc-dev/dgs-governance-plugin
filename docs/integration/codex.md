# OpenAI Codex 接入指南

> **验证口径**：`[本机实测]` Codex CLI `0.179.0`（独立 `CODEX_HOME` 沙箱实跑双重信任门禁、`SessionStart` 注入、`apply_patch` 与 `Bash` 合法对照与拦截）；`[待跨端复测]` 完整 14 项体验与 9 组跨宿主真会话由设计专家/PR 评审独立复核。

## 1. 0.179.0 实测关键边界与无损接入

- `codex features list` 实测：`hooks` 为 `stable (true)`，**`plugin_hooks` 为 `removed (false)`**，因此必须使用项目级 `.codex/hooks.json` 而非 Codex plugin hooks。
- **严禁创建 `AGENTS.override.md`**（会遮蔽同目录 `AGENTS.md`）；**绝不修改本机 `~/.codex/AGENTS.md` 或 `~/.codex/config.toml`**。
- `dgs install --hosts codex --confirm` 增量合并 `.codex/hooks.json`（保留用户已有项目 hooks）并安装 `.agents/skills/dgs-governance/SKILL.md`，然后**只读探测** `$CODEX_HOME/config.toml` 的信任状态。

## 2. 双重信任门禁（绝不虚报已启用）

本机实测证实 Codex `0.179.0` 执行项目 `.codex/hooks.json` 必须同时满足两道信任门禁：
1. **项目信任**：`$CODEX_HOME/config.toml` 含 `[projects."<realpath>"] trust_level = "trusted"`（未信任时完全忽略 `.codex/hooks.json`，即便传 `--dangerously-bypass-hook-trust` 也不加载）。
2. **Hook 信任**：`$CODEX_HOME/config.toml` 含对应 `[hooks.state."<hooks.json>:<event>:<m>:<h>"] enabled = true, trusted_hash = "sha256:..."`（或在已信任项目的隔离自动化验证中传 `--dangerously-bypass-hook-trust`）。

若任一门禁未满足，`dgs install` 如实返回 `"status": "installed_pending_host_trust"` 与明确引导，**绝不虚报已启用**。

## 3. 实测 Hook 协议（`.codex/hooks.json`）

| 事件 | Matcher | stdin 关键字段（`snake_case`） | 输出协议 |
|---|---|---|---|
| `SessionStart` | 无 | `cwd`, `session_id`, `hook_event_name`, `model`, `source` | `hookSpecificOutput.additionalContext`（实测生效且与根 `AGENTS.md` 共存） |
| `PreToolUse` | `apply_patch\|Bash` | 同上 + `turn_id`, `tool_name`, `tool_input`, `tool_use_id`；`apply_patch` 在 `tool_input.command` 中携带单/多文件 patch 文本 | `exit 0` + `hookSpecificOutput.permissionDecision: "deny"`（实测 `exit 2` 与 `{"decision":"block"}` 亦有效） |
| `PostToolUse` | `apply_patch\|Bash` | 同上 + `tool_response`（被阻断时不触发） | `{}` |
| `Stop` | 无 | 同上 + `stop_hook_active`, `last_assistant_message` | `{}` |

## 4. 隔离验收设置（零触碰真实 `~/.codex`）

```sh
# 使用独立 CODEX_HOME（仅只读软链 auth.json）分别实测未信任拒绝与已信任拦截+合法写入对照
mkdir -p /tmp/dgs-codex-home && ln -s ~/.codex/auth.json /tmp/dgs-codex-home/auth.json
CODEX_HOME=/tmp/dgs-codex-home python3 -B cli/dgs.py install --project-dir <isolated-repo> --hosts codex --confirm
```
