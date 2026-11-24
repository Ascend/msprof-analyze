# 流水待执行任务数分析

## 简介

在 Ascend Profiling 性能分析中，一级流水（Python CPU）和二级流水（CANN CPU）的待执行任务数是定位队列拥塞与算子下发瓶颈的关键指标。

流水待执行任务数分析（`pipeline_pending_tasks`）基于 `trace_view.json` 计算两条流水在各时刻的待执行任务数，输出 Chrome Trace Event 的 Counter 事件（`ph="C"`）柱状图，可在 MindStudio Insight 中与原始 trace 联动查看。

## 使用前准备

**环境准备**

完成 msprof-analyze 工具安装，具体请参见《[msprof-analyze工具安装指南](../getting_started/install_guide.md)》。

**数据准备**

需要 `*_ascend_pt/ASCEND_PROFILER_OUTPUT/trace_view.json`。该 recipe 不依赖 profiler DB，可直接分析 text 格式数据。

## 流水待执行任务数分析

**功能说明**

使用 `pipeline_pending_tasks` 对采集到的 trace 数据进行分析。

**命令格式**

```bash
msprof_analyze cluster -d <profiling_path> -m pipeline_pending_tasks [参数]
```

**参数说明**

| 参数 | 可选/必选 | 说明 |
| ---- | --------- | ---- |
| -d | 必选 | Profiling 数据目录。 |
| -m | 必选 | 设置为 `pipeline_pending_tasks`。 |
| --merge_to_source | 可选 | 将 Counter 事件追加到源 trace 副本，生成单文件便于同屏关联。 |
| --max_points | 可选 | 单条流水降采样后的点数上限，默认 1000；0 表示禁用降采样。 |
| --sample_strategy | 可选 | 降采样策略：`peak`（默认，保留峰值与终态零）、`last`（窗口末值）、`avg`（按持续时间加权的平均负载）。 |
| --disable_python | 可选 | 跳过一级流水（Python CPU）计算。 |
| --disable_cann | 可选 | 跳过二级流水（CANN CPU）计算。 |
| --rank_list | 可选 | 仅分析指定 rank，例如 `1` 或 `0,1`；默认 `all`。 |

**输出产物**

- 独立 JSON（默认）：`pipeline_pending_tasks_rank{rank_id}.json`。
- 合并 JSON（`--merge_to_source`）：`trace_view_with_pipeline_pending_rank{rank_id}.json`。

## 统计语义与限制

- 一级流水按 `args.correlation_id` 配对 enqueue/dequeue；未配对 dequeue 会被忽略并告警，未配对 enqueue 视为 trace 结束时仍在排队。缺少 `correlation_id` 的旧 trace 退化为 ±1 统计。
- 二级流水统计 `Node@launch` 的 `[ts, ts+dur)` 区间并发数。
- `peak` 在 `max_points>=2` 时预留一个点保留终态零；`max_points=1` 时只保留峰值。
- `avg` 按各 count 的持续时间加权，再四舍五入。
- 所有时间戳和 duration 必须是有限值；NaN/Infinity 会被丢弃并告警。
