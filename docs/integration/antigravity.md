# Google Antigravity 接入指南

> **验证口径**：`[本机实测]` Antigravity CLI `agy 1.6.1`（`agy plugin validate --strict --json` 零警告、项目插件自动发现、根 `AGENTS.md` 共存、合法写入对照、旧分支拦截→`dgs read`→新规落地与故障注入实跑全部通过）。

## 1. 原生插件包结构（零修改用户根规则与 `~/.gemini`）

`dgs install --hosts antigravity --confirm` 在项目内创建独立插件目录 `.agents/plugins/dgs-governance/`，**绝不修改**项目根 `AGENTS.md`/`GEMINI.md` 或用户 `~/.gemini/config/*`：

```text
.agents/plugins/dgs-governance/
├── plugin.json              # 严格通过 agy plugin validate --strict --json
├── hooks.json               # 必须位于插件根目录，顶层按命名 hook 键组织
├── rules/AGENTS.md          # 与项目根 AGENTS.md 自动共存、按路径去重
└── skills/dgs-governance/SKILL.md
```

## 2. 实测严格 camelCase protojson 协议

| 事件 | 结构 / Matcher | stdin 关键字段（`camelCase`） | stdout 严格 protojson |
|---|---|---|---|
| `SessionStart` | flat list | `conversationId`, `cwd`, `workspacePaths`, `hookEventName`, `modelName` | `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` 或 `{}` |
| `PreToolUse` | grouped `write_file\|edit_file\|run_command` | 同上 + `stepIdx`, `toolCall`（`name`, `args`: `Path` / `CommandLine`） | **`exit 0` + `{"decision": "deny", "reason": "..."}`** 或 `{"decision": "allow"}` |
| `PostToolUse` | grouped `write_file\|edit_file\|run_command` | 同上 + `error`, `result`（被阻断时不触发） | `{}` |
| `Stop` | flat list | 同上 + `continuationActive`, `executionNum`, `terminationReason` | `{"decision": "allow"}` |

> **关键安全防线**：Antigravity 的 user/workspace `PreToolUse` hook 在遇到非零退出码或非法 JSON 时默认 **fail-open**。`dgs/adapters/antigravity.py` 外层全程 `try/except` 兜底，确保任何阻断或异常暂停**一律 `exit 0` 输出合法 `{"decision": "deny", "reason": "..."}`**。

## 3. 一键校验与隔离真会话验证

```sh
agy plugin validate . --strict --json
python3 -B tests/e2e/run_three_host_matrix.py --mode live-antigravity
```

> 实测 headless `agy` 验收须使用 `--dangerously-skip-permissions`（或 `permissions.allow`）并先通过「合法写入成功落盘」对照，避免把 headless 权限自动拒绝误判为插件拦截。
