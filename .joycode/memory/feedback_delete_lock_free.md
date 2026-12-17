---
name: 删除操作不使用排他维护锁
description: delete_many 改为普通连接+import_lock 串行化，不再因并发读 409；reclaim_space 保留排他锁
type: feedback
---

delete_many 应使用普通连接（WAL 模式 + API 层 import_lock 串行化），不使用 `_storage_maintenance` 排他锁。

**Why:** 用户报告删除会话频繁 409（"有活动数据库连接，请稍后重试"）。根因是 `_storage_maintenance` 要求 `gate.active == 0`，而任何并发读请求（列表查询、报告生成）都通过 `_connection_slot` 增加 `gate.active`，导致排他锁几乎无法获取。`trim_records` 已采用相同模式并注释了原因。

**How to apply:** 存储写操作（delete/trim/reimport）优先用普通连接 + import_lock；只有需要 VACUUM 或全库排他的操作（reclaim_space、retry_pending_cleanup）才用 `_storage_maintenance`。新增存储写操作时参考 `trim_records` 的注释模式。批量删除改为每会话独立事务（WAL 有界），失败会话回滚但已提交会话保留。