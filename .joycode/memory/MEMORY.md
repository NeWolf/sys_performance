- [sysmonitor 性能工具的项目目标与实施决策](project_direction.md) — 用户确认跨平台 PC 分析 Android sysmonitor 日志，先离线分析再 ADB 和实时，上传与 AI 后置。

- [离线报告整机与进程CPU均采用单核口径](feedback_report_cpu_basis.md) — 最新要求覆盖旧概览100%口径：离线报告整机CPU改单核，CPU与内存图表逐行展示；超标仍整机100%

- [系统与进程内存应保留跨来源数值对比](feedback_memory_comparison.md) — 用户要求补算系统剩余内存，系统及进程内存跨来源均展示差值，进程保留排行

- [离线报告表格优先均衡比例并允许名称换行](feedback_report_table_balance.md) — 用户纠正进程名称与PID过宽的布局，要求美观且允许进程名称换行

- [准入报告允许重复生成与重复发布](feedback_admission_repeat.md) — 同一份性能数据不限制生成/发布次数，只保留同草稿并发与幂等保护

- [报告悬浮卡片随进程内容自适应高度](feedback_tooltip_content_height.md) — 用户要求悬浮信息完整展示，卡片随内容增高，避免固定高度截断进程信息

- [离线报告仅按实测有效值统一统计](feedback_measured_statistics.md) — 用户要求关注进程与全进程等视图同口径，缺失不补零，实测零值保留

- [峰值悬浮显示变化和无前值进程](feedback_peak_positive_delta.md) — 用户确认峰值悬浮显示上升、下降及无可比前值进程，仅隐藏零增量，并移除两段悬浮提示

- [悬浮卡片跟随鼠标并允许移入](feedback_tooltip_follow_pointer.md) — 用户否定固定右上角，要求卡片出现在鼠标附近且便于移入查看

- [峰值突降需独立阈值与上涨同口径](feedback_peak_drop_threshold.md) — 突降事件需峰顶到谷底降幅达 drop_threshold(默认20)才计，fall_tolerance 仅确认分界，不再单独触发突降

- [删除操作不使用排他维护锁](feedback_delete_lock_free.md) — delete_many 改为普通连接+import_lock 串行化，不再因并发读 409；reclaim_space 保留排他锁
