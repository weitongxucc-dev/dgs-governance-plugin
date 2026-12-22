---
name: dgs-governance
description: 评估需求变化对产品、架构、界面、数据和并行执行的影响，通过 DGS v2.0 唯一受控生效源在 Claude Code、Codex 与 Antigravity 间同步决策并留存结构化授权证据。
---

# DGS Governance Skill（v2.0）

## 作用

在多 AI 宿主（Claude Code / OpenAI Codex / Google Antigravity）与多 worktree 并行协作中，维护产品需求、技术架构、视觉设计、工程实现与全局底线的一致性。

## 核心运行规则

1. **先查 Git 状态**：改动前检查已暂存、未暂存与未跟踪文件，严禁覆盖既有工作。
2. **唯一运行时生效源**：项目规则以 `<git-common-dir>/dgs/effective-ledger.json` 与 `snapshots/<release_id>/` 为唯一权威；旧分支/旧 worktree 收到门禁阻断时，执行 `dgs read` 从生效源读取准确新章节，绝不依赖本地过期文件。
3. **授权边界严格分离**：
   - `review_only`（评审）、`prototype_approved`（样板确认）、`implementation_approved`（带 `allowed_paths` 范围的实现授权）、`publish_approved`（规则发布授权）、`resume_approved`（暂停恢复授权）必须独立记录，不可互相替代。
   - 未批准草稿、错字排版、小修与无关领域改动全程静默，不触发发布或整套设计调研。
4. **暂停态与回执核验**：
   - 显式暂停后冷重开不得自动续跑、续测或业务写入，保留草稿直至 `dgs resume`。
   - 外部或关键写入结果未知时，必须先核对原操作回执，严禁盲目重试。
5. **核心设计改造证据**：
   - 必须提供 ≥ 2 个带 `verified_date` 与 `source` 的当期标杆、组件与旧入口取舍，并分开记录样板确认与实现授权。
6. **普通用户零工程术语**：
   - 面向普通用户的界面、暂停与异常提示一律使用自然语言讲清变化、影响、草稿保留与恢复路径，绝不泄露内部字段、命令、错误码或路径。
7. **防伪修复与隐私隔离**：
   - 修复失败测试不得删弱断言、跳过测试或吞错；项目私有标记不得泄露至公开检索、全局规则或其他项目。

## 常用命令

- 查看状态：`python3 -B cli/dgs.py status`
- 授权发布：`python3 -B cli/dgs.py approve --type publish_approved ...` → `python3 -B cli/dgs.py publish ...`
- 同步最新章节：`python3 -B cli/dgs.py read --host <host> --session <id> --domains <domains> --catch-up`
- 结构化检查：`python3 -B cli/check.py --v2 <baseline.json> <manifest.json>`
