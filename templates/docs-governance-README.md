# 项目文档治理

本目录维护文档版本、权威范围、变化记录和线程同步。

## 必须文件

document-registry.yaml
current-revision.yaml
change-policy.yaml
session-brief.md
change-log.md

## 开始任务

读取治理版本、会话摘要、文档登记表和当前任务相关文档，然后确认上下文版本。

## 结束任务

生成变更清单，检查文档影响，更新权威文档，记录废弃规则，刷新会话摘要，运行一致性检查，通知受影响线程。

## 权威规则

Issue 负责当前任务。
PRD 负责产品需求。
架构文档负责技术架构。
DESIGN.md 负责视觉和交互。
开发规范负责工程实现。
任何文档不能越权取代其他领域的权威来源。

