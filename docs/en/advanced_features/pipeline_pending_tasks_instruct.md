# pipeline_pending_tasks

## Overview

In Ascend Profiling analysis, the number of pending tasks in the first-level pipeline (Python CPU) and the second-level pipeline (CANN CPU) is a key metric for locating queue congestion and operator dispatch bottlenecks.

`pipeline_pending_tasks` computes the pending task count of both pipelines from `trace_view.json` and emits Chrome Trace Event Counter events (`ph="C"`) that can be viewed together with the original trace in MindStudio Insight.

## Preparations

**Environment Setup**

Install `msprof-analyze`. For details, see [MindStudio Profiler Analyze Installation Guide](../install_guide/msprof-analyze_install_guide.md).

**Data Preparation**

The input is `*_ascend_pt/ASCEND_PROFILER_OUTPUT/trace_view.json`. This recipe does not require a profiler DB and can analyze text-format data directly.

## Pipeline Pending Task Analysis

**Function**

Analyzes the collected trace data with the `pipeline_pending_tasks` recipe.

**Command**

```bash
msprof_analyze cluster -d <profiling_path> -m pipeline_pending_tasks [options]
```

**Parameters**

| Parameter | Required | Description |
| --------- | -------- | ----------- |
| -d | Yes | Profiling data directory. |
| -m | Yes | Set to `pipeline_pending_tasks`. |
| --merge_to_source | No | Append Counter events to a copy of the source trace for single-file correlation. |
| --max_points | No | Maximum number of downsampled points per pipeline. Default: 1000; 0 disables downsampling. |
| --sample_strategy | No | Downsampling strategy: `peak` (default, keeps the peak and a terminal zero), `last` (last value in a window), `avg` (duration-weighted average load). |
| --disable_python | No | Skip the first-level pipeline (Python CPU). |
| --disable_cann | No | Skip the second-level pipeline (CANN CPU). |
| --rank_list | No | Analyze only the specified rank(s), for example `1` or `0,1`; default `all`. |

**Outputs**

- Standalone JSON (default): `pipeline_pending_tasks_rank{rank_id}.json`.
- Merged JSON (`--merge_to_source`): `trace_view_with_pipeline_pending_rank{rank_id}.json`.

## Semantics and Limitations

- The first-level pipeline pairs enqueue/dequeue events by `args.correlation_id`. Unmatched dequeue events are ignored with a warning; unmatched enqueue events remain pending at the end of the trace. Legacy traces without `correlation_id` fall back to ±1 counting.
- The second-level pipeline counts the concurrency of `Node@launch` intervals `[ts, ts+dur)`.
- `peak` reserves one point for a terminal zero when `max_points>=2`; with `max_points=1` only the peak is kept.
- `avg` is weighted by the duration of each count and rounded half-up.
- All timestamps and durations must be finite; NaN/Infinity values are dropped with a warning.
