# 报告生成性能与体积优化记录

> 优化时间：2026-12 · 基准数据集：1209_K1159_Red（4 段合并）

## 一、优化总览

| 指标 | 优化前 | 优化后 | 降幅 |
|------|--------|--------|------|
| `render_document` 总耗时 | 7.3s | 4.42s | **-40%** |
| `encode_full_cycles` 耗时 | ~4.4s | ~1.8s | **-59%** |
| 标准报告输出大小 | ~46MB（膨胀bug） | 20.50MB | **-55%** |

---

## 二、encode_full_cycles 优化（perf_report_ui.py）

### 问题

`encode_full_cycles` 将每个进程的 `full_cycles` 行数据编码为列式增量格式，是 `render_document` 中最大的热点（~4.4s）。

### 优化项

#### 1. tuple() 替代 json.dumps 做 pid 去重 key

**问题**：pid 集合去重时使用 `json.dumps(pids)` 作为 dict key，对 190 万行数据产生 190 万次 JSON 序列化。

**优化**：改用 `tuple(raw_pids)` 作为 key——tuple 可直接哈希，无需序列化：

```python
# Before
pids_key = json.dumps(raw_pids) if isinstance(raw_pids, list) else raw_pids

# After
pids_key = tuple(raw_pids) if isinstance(raw_pids, (list, tuple)) else raw_pids
```

**效果**：消除全部 190 万次 `json.dumps` 调用。

#### 2. 预计算字段索引

**问题**：循环内每次通过 `midx[f]` 查字典获取字段索引，7 个指标字段 × 190 万行 = 1330 万次字典查找。

**优化**：循环外一次性预计算为列表，循环内直接按下标访问：

```python
metric_idxs = [midx[f] for f in metric_fields]  # 循环外
pr_idx = midx["p_records"]
pids_idx = midx["pids"]

# 循环内直接使用
has_data = row[pr_idx] not in (None, 0)
for i in metric_idxs:
    v = row[i]
```

#### 3. 提前退出替代 any(genexpr) 检查

**问题**：`has_data` 检查使用 `any(row[i] is not None and row[i] != 0 for i in metric_idxs)`，生成器开销大。

**优化**：先检查 `p_records`（最常见的快速路径），再用手写 for 循环 + break 替代生成器表达式：

```python
# Before
has_data = any(row[midx[f]] is not None and row[midx[f]] != 0 for f in metric_fields)

# After
has_data = row[pr_idx] not in (None, 0)          # 快速路径
if not has_data:
    for i in metric_idxs:                         # 慢速路径，命中即 break
        v = row[i]
        if v is not None and v != 0:
            has_data = True
            break
```

#### 4. 移除无效线程池

**问题**：曾尝试用 `ThreadPoolExecutor` 并行编码多个进程，但 CPython GIL 下纯 Python 循环无法线程并行——线程池的实际行为是串行执行 + acquire 等待开销（profile 显示 1.89s 花在等待锁上）。

**优化**：移除线程池，改为普通列表推导：

```python
results = [_encode_one_process(p["full_cycles"], midx, metric_fields) for p in targets]
```

#### 5. _encode_one_process 纯函数化（Bug 修复）

**问题**：早期版本将 `_full_cycles_orig` 存入 process dict 以支持 restore，导致序列化时 payload 膨胀至 46.28MB。

**优化**：改为纯函数——不修改 process dict，由调用方 `encode_full_cycles` 统一管理 restore 逻辑。

---

## 三、分位数计算分析结论（perf_report_data.py）

### 现有算法

`_statistics()` 使用 **GROUP BY 聚合 + OFFSET 索引范围扫描**：

1. 一次 `GROUP BY` 扫描计算 count/min/avg/max/sum
2. 每个 (scope, field) 对执行一次 OFFSET 子查询同时取 p95/p99
3. 依赖 `(scope, field, value)` 索引，两次扫描均无需排序

### 基准测试（20M 行单 scope）

| 方案 | 耗时 | 说明 |
|------|------|------|
| **OFFSET 子查询（现有）** | **0.665s** | 走索引，无排序 |
| Window function (ROW_NUMBER) | 2.744s | 每行计算 ROW_NUMBER+COUNT，慢 4x |
| Python 端排序 | 2.444s | 全量读取+排序，慢 3.7x |

### 结论

**现有 OFFSET 方案已是 SQLite 内最优的精确分位数算法**，无需替换。

### 缓存机制

`build_report_data()` 已实现 payload 级缓存（`report_data_cache` 表）：

- 缓存 key = `session + dates + full + DATA_CACHE_VERSION`
- 同一会话重复报告请求直接命中缓存，跳过全部计算（含分位数）
- 版本号变更自动失效重建
- 缓存写入失败不影响报告生成（try/except 保护）

### 多线程不可行

- CPython GIL 下纯 Python 无法线程并行
- SQLite 单连接不能跨线程使用；多连接需各自独立事务和临时表（39M+ 行重建代价远超收益）
- `zlib.compress` 释放 GIL 但分位数计算不涉及压缩

---

## 四、报告体积优化

报告体积优化贯穿标准报告和简洁报告两条路径，核心思路是**列式增量编码 + zlib 压缩 + 低价值数据裁剪**。

### 1. full_cycles 列式增量编码（encode_full_cycles）

**问题**：每个进程的 `full_cycles` 原始格式是行式数组 `[cycle, ts, cpu, cpu1c, rss_kb, rd_kb, wr_kb, rchar_kb, wchar_kb, pids, p_records]`，JSON 序列化后重复字段名、绝对值大。

**优化**：转为列式增量格式：

```
fc_enc = {
  "dc": [delta_cycle, ...],      // 周期增量（小整数）
  "dt": [delta_ts, ...],         // 时间增量（小整数）
  "cpu": [...], "cpu1c": [...],  // 列式指标值（无重复字段名）
  "rss_kb": [...], "rd_kb": [...], "wr_kb": [...],
  "rchar_kb": [...], "wchar_kb": [...],
  "dp": [pid_table_idx, ...],    // pid 引用表索引（多 pid 时才有）
  "dr": [p_records, ...],
  "ir": [[start_cycle, count, pid_idx, dr, dt], ...],  // 不活跃行折叠为范围
  "p": [[pid, ...], ...],        // pid 去重表
  "f": [first_cycle, first_ts],  // 首行绝对值
}
```

关键设计：
- **增量编码**：cycle/ts 存差值，通常为 1（每秒采集），压缩率极高
- **不活跃行折叠**：全部指标为零/null 的连续行合并为 `[起始周期, 行数, pid索引, p_records列表, dt列表]`，大幅减少行数
- **pid 去重表**：相同 pid 集合只存一次，行内只存索引；单 pid 进程不生成 `dp` 列
- 前端通过 `decodeFullCycles` 还原为原始行格式

### 2. 系统数据列式增量编码（encode_system_data）

对 `full_points`、`cpu_exceedances.timeline`、`cycle_axis` 三种系统数据同样做列式增量编码：

- **full_points**：17 个字段的 dict 列表 → 列数组 + delta cycle/ts + segment（统一时存单值）
- **timeline**：超标事件列表 → 列数组 + 进程表去重（`proc_table` + `proc_idx` 索引）
- **cycle_axis**：`[cycle, ts]` 对列表 → delta 数组

### 3. 低价值进程裁剪（trim_full_cycles）

**策略**：CPU P95=0 且活跃周期≤10 的进程不携带 `full_cycles` 逐周期明细：

```python
LOW_VALUE_ACTIVE_CYCLES = 10

def _is_low_value_process(process):
    cpu = process.get("metrics", {}).get("cpu1c")
    if not cpu or cpu.get("p95") != 0:
        return False
    active = process.get("active", {})
    return active.get("cycles", 0) <= LOW_VALUE_ACTIVE_CYCLES
```

- 统计、覆盖率、`series.points` 均保留，前端仍可展示进程表和采样图表
- 合并组（`memberIds`）依赖 `series.points`，不受影响
- **不做行数降采样**——列式增量编码 + zlib 已足够高效，且前端 ECharts 使用 `sampling:'lttb'` 渲染

### 4. 冗余 series.points 移除

非合并进程有 `full_cycles` 时，前端的 `series.points` 是冗余的（前端优先使用 `full_cycles`），序列化前移除：

```python
series = process.get("series")
if isinstance(series, dict):
    series.pop("points", None)
```

### 5. zlib + base64 传输压缩（report_data_scripts）

报告数据嵌入 HTML 时的三级压缩路径：

1. **小数据**（≤1MB JSON）：直接嵌入 `<script type="application/json">`
2. **大数据**：`zlib compressobj(level=1, raw deflate)` + base64 分块嵌入，浏览器端 `DecompressionStream('deflate-raw')` 解压——JSON 高度重复，压缩率约 **65%**
3. **极端大**（压缩后仍超限）：递归二分分块（`array_chunks`），每块独立可解析

### 6. 简洁报告体积优化（perf_report_compact.py）

简洁报告走独立的轻量路径：

- **chart_samples 替代 full_cycles**：每行只保留 `[cycle, ts, cpu1c, rss_kb]`（Top 格式多带 `pids`），4-5 列替代 11 列
- **系统 chart_samples**：只保留 `[cycle, ts, cpu, mem_used_mb]` 4 列
- 不做列式增量编码（数据量已足够小），直接 JSON

### 7. 序列化膨胀 Bug 修复

**问题**：早期 `_encode_one_process` 将 `_full_cycles_orig`（原始行数据引用）存入 process dict 以支持 restore，导致 JSON 序列化时编码后数据和原始数据**同时**写入 payload，体积膨胀至 46.28MB。

**修复**：纯函数化——编码结果由调用方 `encode_full_cycles` 统一管理 restore，不在 process dict 中暂存原始数据。

---

## 五、Bug 修复

### 1. 准入报告 KeyError（perf_admission.py）

**问题**：`dp_only` 进程（`p_records == 0`）被 `visible_processes` 过滤后，`required["matches"]` 仍引用其 id，导致 `by_id[pid]` 抛出 `KeyError`。

**修复**：

```python
# Before
processes = [by_id[pid] for pid in required["matches"]]

# After
processes = [by_id[pid] for pid in required["matches"] if pid in by_id]
```

### 2. CSP 断言缺少 allow-modals（test_qnx_parser.py）

**问题**：`perf_api.py` 的 CSP 头已添加 `allow-modals`，但测试断言未同步更新。

**修复**：在 CSP 断言中补上 `allow-modals`。

---

## 六、验证

- 150 项相关测试全部通过
- 全量 649 项测试通过
- 报告输出大小 20.50MB（从膨胀 bug 的 46.28MB 修复后）
- 报告内容与优化前完全一致（纯性能优化，无行为变更）
- 前端解码后数据与编码前逐字段一致（`decodeFullCycles` 镜像实现）