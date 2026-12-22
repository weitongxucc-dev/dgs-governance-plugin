# DGS CLI

## 可执行的本地检查

在仓库根目录使用 Python 3.10+，无第三方依赖。仅解析两个本地 JSON 文件，不扫描个人资料、不联网、不写文件。

```sh
python -B cli/check.py examples/current.json examples/missing-ui.json
python -B cli/check.py examples/current.json examples/automatic-drafts.json
python -B -m unittest discover -s tests
```

第一条预期退出 1，第二条 0，第三条运行回归。0 仅表示声明已填写且相关版本对齐。1 表示漏项或相关领域需要重读。2 表示输入无效。required 可作为实现前的检查计划。主控提供独立版本基线，不能让执行者同时提供两份相互印证的旧文件。

- changes 可多选。fix 局部修复、internal 等价内部重构必须填 scope，后者还要说明外部行为如何保持。feature 新能力、automation 后台自动处理、permission 权限、data 用户数据变化、external 外部服务、interaction 交互变化、core_ui 核心设计、architecture 架构、engineering 工程规范、global_rule 全体规则。
- scope 只增补受影响领域。版本使用字符串，read 只填写已读领域。global 总是参与核对。没有对应项的退役记录应具体说明本次为何没有替代项。
- 主控仍需判断分类是否真实，验看回执、设计调研、授权与实际体验。只填字符串不会获得实施权限。该原型未接入 Git、宿主或 CI，不会自动通知、阻止编辑或检测语义错误。

## 后续规划

以下命令尚未提供。

- governance status
- governance sync
- governance impact
- governance validate
- governance publish
- governance notify
- governance brief
- governance init

CLI 负责跨 Agent 工具执行同一套治理逻辑。

