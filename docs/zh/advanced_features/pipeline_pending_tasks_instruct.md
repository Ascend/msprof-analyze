# 流水待执行任务数分析

本文档介绍流水待执行任务数分析功能，说明如何基于trace_view.json计算一级流水（Python CPU）和二级流水（CANN CPU）在各时刻的待执行任务数，输出Chrome Trace Event的Counter事件柱状图，用于定位队列拥塞与算子下发瓶颈，适用于进行Ascend Profiling性能分析的用户。

## 简介

在Ascend Profiling性能分析中，一级流水（Python CPU）和二级流水（CANN CPU）的待执行任务数是定位队列拥塞与算子下发瓶颈的关键指标。

流水待执行任务数分析（`pipeline_pending_tasks`）基于 `trace_view.json` 计算两条流水在各时刻的待执行任务数，输出Chrome Trace Event的Counter事件（`ph="C"`）柱状图，可在MindStudio Insight中与原始trace联动查看。

## 使用前准备

**环境准备**

完成msprof-analyze工具安装，具体请参见《[msprof-analyze工具安装指南](../install_guide/msprof-analyze_install_guide.md)》。

**数据准备**

需要 `*_ascend_pt/ASCEND_PROFILER_OUTPUT/trace_view.json`。该recipe不依赖profiler Db，可直接分析Text格式数据。

## 功能介绍

**功能说明**

使用 `pipeline_pending_tasks` 对采集到的trace数据进行分析。

**命令格式**

```bash
msprof_analyze cluster -d <profiling_path> -m pipeline_pending_tasks [option]
```

[option]为pipeline_pending_tasks的可选参数，具体介绍请参见[参数说明](#option)。

**参数说明**<a name="option"></a>

| 参数 | 可选/必选 | 说明 |
| ---- | --------- | ---- |
| -d | 必选 | 性能数据文件路径。 |
| -m | 必选 | 设置为pipeline_pending_tasks，启动流水待执行任务数分析。 |
| --merge_to_source | 可选 | 将Counter事件追加到源trace副本，生成单文件便于同屏关联。 |
| --max_points | 可选 | 单条流水降采样后的点数上限，默认值为1000，配置为0表示禁用降采样。 |
| --sample_strategy | 可选 | 降采样策略，可取值：peak（默认，保留峰值与终态零）、last（窗口末值）、avg（按持续时间加权的平均负载）。 |
| --disable_python | 可选 | 跳过一级流水（Python CPU）计算。 |
| --disable_cann | 可选 | 跳过二级流水（CANN CPU）计算。 |
| --rank_list | 可选 | 仅分析指定rank，例如`1`或`0,1`，默认`all`。 |

**输出说明**

完成分析后，输出如下文件：

- 独立json（默认生成）：`pipeline_pending_tasks_rank{rank_id}.json`。
- 合并json（配置`--merge_to_source`生成）：`trace_view_with_pipeline_pending_rank{rank_id}.json`。

## 统计语义与限制

- 一级流水按`args.correlation_id`配对enqueue/dequeue；未配对dequeue会被忽略并告警，未配对enqueue视为trace结束时仍在排队。缺少`correlation_id`的旧trace退化为±1统计。
- 二级流水统计`Node@launch`的`[ts, ts+dur)`区间并发数。
- `peak`在`max_points>=2`时预留一个点保留终态零；`max_points=1`时只保留峰值。
- `avg`按各count的持续时间加权，再四舍五入。
- 所有时间戳和duration必须是有限值；NaN/Infinity会被丢弃并告警。
