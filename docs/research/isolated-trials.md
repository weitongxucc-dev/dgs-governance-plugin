# 开源工具隔离验证 · DGS 2.0 候选

环境为 Windows 临时 Git 仓库、Node 24.22.1、Python 3.12.10。只用合成案例，围绕“自动整理中断后保留草稿”测试。不把第三方工具设为运行 DGS 的前置条件。

| 候选 | 实测与缺口 | 对 DGS 的取舍 |
| --- | --- | --- |
| [OpenSpec](https://github.com/Fission-AI/OpenSpec) 2.4.1 | add-review 通过严格校验并归档。生成的规范仍有 TBD 目的，首次全量规范严格校验失败。写明取消时保留编辑内容后 1 项通过。 | 借用变更到现行规范的流程。仍要复核归档后的规范、旧入口和实际结果。 |
| [DocGuard](https://github.com/raccioly/docguard) 0.55.0 | 同一个上传开关变化，未提交时 diff --since HEAD 未列出文件。提交后以 HEAD~1 比较列出 src/import.ts，根目录的架构说明未命中。在样例 docs-canonical 中加入对应文档后识别到关联。 | 可辅助确定复查范围。还要独立判断用户是否知情、数据去向、撤回与页面联动。 |
| [Rulesync](https://github.com/dyoshikawa/rulesync) 52.0.0 | 同一规则源向 codexcli、claudecode、antigravity-ide 生成规则，得到 AGENTS.md、CLAUDE.md 两份同文文件。单独对第三个目标 dry-run 显示已是最新。 | 适合分发简短入口。生成文件不能证明宿主已读取，也不能覆盖现有个人规则。 |
| [Spec Kitty](https://github.com/open-kitty/spec-kitty/releases/tag/v3.2.7) 3.2.7 | 无章程的样例中 charter status 报缺失。dispatch 返回 review，进程退出 0，有上下文摘要值，但 governance_context_available 为 false。 | 判定版本时需分别看基线存在、适用领域和重读回执，不能只看进程成功。 |

### 复现实验的关键命令

在临时项目、各工具已安装且样例文件准备好时运行。归档会改变样例项目，不在工作仓库直接运行。

```sh
openspec validate add-review --strict
openspec archive add-review -y
openspec validate --specs --strict
docguard diff --since HEAD --format json
docguard diff --since HEAD~1 --format json
rulesync generate --targets codexcli,claudecode,antigravity-ide --features rules
spec-kitty charter status
spec-kitty dispatch "Review the impact of changing how imports are cancelled" --json
```

另参考 [Living Docs 的规则替代测试](https://github.com/ejklock/living-docs-skill/blob/main/cli/tests/supersede_canonical.rs)和 [Spec Kit 的章程同步预设](https://github.com/github/spec-kit/tree/main/presets/constitution-sync)，仅作源码与文档参考。未在 Windows 运行 Living Docs。未接入第三方消息服务、真实宿主、自动通知或生产审批，未复制上游实现。
