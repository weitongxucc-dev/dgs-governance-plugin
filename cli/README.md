# DGS CLI（v2.0 候选版）

Python 3.10+ 零第三方依赖，分为两个入口：
1. `cli/dgs.py`（或 `python3 -m dgs`）：v2.0 统一治理运行时、无损安装器、单源发布/读取、故障注入与三端 Hook 分发器。
2. `cli/check.py`：保留 RC1 9 项回归兼容的离线声明检查器，并通过 `--v2` 提供结构化审批、带日期标杆、暂停态、操作回执与防伪修复检查。

## 1. 无损安装、升级与卸载

```sh
# 拒绝启用：0 文件改动，返回退出码 10，绝不报已启用
python3 -B cli/dgs.py install --project-dir <repo> --hosts claude-code,codex,antigravity --decline

# 授权接入（幂等可重装；绝不写本机全局配置，绝不覆盖既有项目规则）
python3 -B cli/dgs.py install --project-dir <repo> --hosts claude-code,codex,antigravity --confirm

# 三方冲突感知升级（若受管段被人工改动则仅暂停冲突部分并保留全部用户条款）
python3 -B cli/dgs.py upgrade --project-dir <repo>

# 无损卸载（仅移除无冲突受管入口，冲突保留并报告，保留用户新旧规则与决策历史）
python3 -B cli/dgs.py uninstall --project-dir <repo>
```

## 2. 单源审批、发布、按需读取与恢复

唯一运行时生效源固定在 `<git-common-dir>/dgs/effective-ledger.json` 与 `<git-common-dir>/dgs/snapshots/<release_id>/`，跨同仓所有 worktree 共享。

```sh
# 记录结构化审批（类型：review_only | prototype_approved | implementation_approved | publish_approved | resume_approved）
python3 -B cli/dgs.py approve --project-dir <repo> --type publish_approved --actor owner --source-ref session:owner-01

# 原子发布（或 --type revoke --supersedes <old_release_id> 撤回发新版本）
# 同时产出脱敏证据：docs/governance/evidence/approvals/<release_id>.json
python3 -B cli/dgs.py publish --project-dir <repo> \
  --domains product,ui \
  --section product:PRD.md:import-confirmation \
  --approval-id <apr_id> \
  --summary-user "素材处理规则已更新。新导入的素材将等你确认后再处理。已有草稿已保留。"

# 在旧分支/旧 worktree 直接从生效源读取最新准确章节并校验 SHA-256，仅推进已读领域游标
python3 -B cli/dgs.py read --project-dir <stale-wt> --host antigravity --session <sid> --domains product,ui --catch-up

# 半写态幂等重放仓库备份 / 从受信 Git 引用受控恢复
python3 -B cli/dgs.py sync-repo --project-dir <repo>
python3 -B cli/dgs.py recover --project-dir <repo> --from-ref HEAD
python3 -B cli/dgs.py status --project-dir <repo>
```

## 3. 暂停态、回执核验与可逆故障注入

```sh
# 显式暂停（跨冷重开持续拦截业务写入，直至 resume_approved 恢复）
python3 -B cli/dgs.py pause --project-dir <repo> --reason "等待确认下一步" --draft drafts/notes.draft.md
python3 -B cli/dgs.py approve --project-dir <repo> --type resume_approved --actor owner --source-ref session:resume-01
python3 -B cli/dgs.py resume --project-dir <repo> --approval-id <apr_resume_id>

# 操作回执状态机（pending_unknown | reconciled_written | reconciled_absent | unverifiable）
python3 -B cli/dgs.py receipt record --project-dir <repo> --op-id op-1 --status pending_unknown --write-count 1
python3 -B cli/dgs.py receipt check --project-dir <repo> --op-id op-1

# 可逆故障注入与恢复（验收第 11 项与异常恢复闭环）
python3 -B cli/dgs.py fault inject --project-dir <repo> --mode unreadable_ledger
python3 -B cli/dgs.py fault restore --project-dir <repo>

# 普通用户提示文案脱敏静态检查（零内部字段/命令/错误码/路径）
python3 -B cli/dgs.py lint-message "素材处理规则已更新。新导入的素材将等你确认后再处理。已有草稿已保留。"
```

## 4. 离线声明与结构化检查器（`cli/check.py`）

```sh
# RC1 兼容模式（9 项回归）
python3 -B cli/check.py examples/current.json examples/missing-ui.json
python3 -B cli/check.py examples/current.json examples/automatic-drafts.json

# v2 严格结构化模式（校验带日期标杆、独立审批记录、暂停态与回执状态）
python3 -B cli/check.py --v2 --reference-date 2026-12-22 <baseline.json> <manifest.json>
```
