# 项目文档治理

本目录维护文档版本、权威范围、变化记录和线程同步。

## 必须文件

document-registry.yaml
current-revision.yaml
change-policy.yaml
session-brief.md
change-log.md

## 模板使用

保留现有路径。主控在授权范围将本文件合入治理目录 README.md。登记已采用的 DGS 版本及 framework-v2.md、experience-review.md 的实际位置。未采用的示例路径不得标为生效。data 对应数据和访问边界，ui 同时覆盖设计规范与具体流程。不同职责按章节区分。

current-revision.yaml 采用 JSON 兼容的 YAML 写法，便于标准库直接读取。采用前填写字符串版本、发布来源和状态。提交号另记发布回执。使用 change-manifest.json 时按变更类别删去不适用字段，主控提供独立的当前基线。子线程不编辑基线。

## 开始任务

读取治理版本、会话摘要、文档登记表和当前任务相关文档，然后确认上下文版本。

## 结束任务

执行者交变更清单。主控核实版本及授权，处理受影响文档和旧规则，刷新摘要，记录未回执线程与未验证事项。

## 权威规则

Issue 负责当前任务。
PRD 负责产品需求。
架构文档负责技术架构。
DESIGN.md 负责视觉和交互。
开发规范负责工程实现。
任何文档不能越权取代其他领域的权威来源。

