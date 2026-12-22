# DGS Governance Plugin · 2.0 候选版

> **核心定位**：一套项目决策，三个 AI 宿主（Claude Code、OpenAI Codex、Google Antigravity），自动感知、按需同步、统一执行。

先读[默认工作方式与联动规则](docs/framework-v2.md)，再看[产品与界面检查单](templates/experience-review.md)。从用户需求到入口、数据与交付一起判断，按任务影响选择要读的文档。

[看完整示例 · 从一句需求到交付](examples/从一句需求到交付.md) · [全局入口模板](templates/codex-global-AGENTS.md) · [项目入口模板](templates/project-AGENTS.md) · [CLI 与安装指南](cli/README.md)

## 目标平台与实测基线

- **Claude Code**（`[本机实测]` 2.1.307）：见 [docs/integration/claude-code.md](docs/integration/claude-code.md)
- **OpenAI Codex**（`[本机实测]` 0.179.0）：见 [docs/integration/codex.md](docs/integration/codex.md)
- **Google Antigravity**（`[本机实测]` 1.6.1）：见 [docs/integration/antigravity.md](docs/integration/antigravity.md)

三端共用同一份零依赖 Python 3.10+ 治理内核（`dgs/`）与项目唯一运行时生效源（`<git-common-dir>/dgs/effective-ledger.json`），接入过程**绝不修改本机全局配置**，也**绝不覆盖用户既有项目规则**。

## 仓库结构与清单说明

- `dgs/`：统一零依赖 Python 3.10+ 核心内核（单源账本、快照校验、审批存证、暂停态、回执状态机、故障注入、无损安装/升级/卸载与三端薄适配器）
- `cli/dgs.py`：v2.0 统一 CLI 入口；`cli/check.py`：离线声明 + v2 结构化证据与防伪修复检查器
- `plugin.json`：遵循 Antigravity 严格规范（通过 `agy plugin validate --strict --json` 零警告）的插件清单；原扩展元数据（`targets`、`components`、`privacy`）已迁入 [dgs-meta.json](dgs-meta.json)
- `hooks.json` & `rules/AGENTS.md`：Antigravity 原生插件根 Hook 与通用规则入口
- `skills/dgs-governance/SKILL.md`：三端通用治理 Skill
- `templates/`、`docs/framework-v2.md`、`00-DGS-总则.md`：方法论与模板资产
- `tests/` & `tests/e2e/`：全套自动化回归测试与三端/九组跨宿主隔离验收工具链

> **隐私声明**：本仓库不包含任何项目私有资料、用户数据、凭据或本机全局规则原文。

## 快速开始

```sh
# 1. 运行全套离线单元测试（含原 9 项回归 + RC1 漏检封堵 + 14 项防错单测）
python3 -B -m unittest discover -s tests -p "test_*.py" -v

# 2. 校验 Antigravity 插件清单（严格零警告）
agy plugin validate . --strict --json

# 3. 兼容旧版离线声明检查器（反例退出 1，完整声明退出 0）
python3 -B cli/check.py examples/current.json examples/missing-ui.json
python3 -B cli/check.py examples/current.json examples/automatic-drafts.json

# 4. 在独立测试项目无损接入三端（需显式 --confirm；--decline 零改动返回非零）
python3 -B cli/dgs.py install --project-dir /path/to/repo --hosts claude-code,codex,antigravity --confirm

# 5. 运行九组跨宿主隔离验收（确定性协议矩阵 / Antigravity 真会话）
python3 -B tests/e2e/run_three_host_matrix.py --mode deterministic
python3 -B tests/e2e/run_three_host_matrix.py --mode live-antigravity
```
