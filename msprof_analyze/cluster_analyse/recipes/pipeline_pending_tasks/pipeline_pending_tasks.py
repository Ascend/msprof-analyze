# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------
"""Pipeline pending tasks recipe.

Compute the number of pending tasks at each point in time for the first-level
pipeline (Python CPU) and the second-level pipeline (CANN CPU) from trace_view.json,
and emit Chrome Trace Event counter events (ph="C") using the same bar-chart layout
as AI Core Freq in the source file.

Counting semantics (only real enqueue/dequeue events are counted, not all duration events):
- First-level pipeline (Python CPU): count cat=enqueue / cat=dequeue events and pair
  task lifetimes by args.correlation_id; only paired tasks produce (enqueue_ts, +1)
  and (dequeue_ts, -1). Unmatched dequeue events are ignored with a warning so they
  cannot corrupt later tasks; unmatched enqueue events are treated as still queued at
  the end of the trace. Legacy traces without correlation_id fall back to +/-1 with a
  warning. cpu_op (PyTorch operator execution is not a queue operation) and
  python_function (call-stack frames) are not counted.
- Second-level pipeline (CANN CPU): count the concurrency of [ts, ts+dur) intervals for
  name=Node@launch events. Node@launch is the core CANN runtime operation that submits
  a task to the device queue (args.level=node, args.Mode=launch). Helper calls such as
  aclrtGetWorkspaceSize/aclrtGetRes are not counted. All ts/dur values must be finite;
  otherwise they are dropped with a warning so the sweep line cannot stall on NaN.

The core algorithm is a sweep line: each count change yields (ts, delta); deltas are
sorted by time, merged when timestamps are equal, and emitted as count change points.
A point whose net delta is zero carries no step-function change and is skipped, except
the first point (anchor for an all-zero series) and the last timestamp (trace end, needed
by avg integration and the terminal-zero logic). The raw number of change points can
still be large (tens of thousands in vLLM scenarios), and dumping them directly can
freeze MindStudio Insight (the AI Core Freq counter in the source trace usually has only
a few sampling points).

Adjacent points with the same value are therefore merged losslessly before the size
check: only the first point of an equal-value run is kept (the last timestamp is always
preserved). If the merged result still exceeds --max_points (default 1000), it is
downsampled into adaptive time buckets, and the bucketed result is merged again so the
JSON only carries real value changes. max_points caps the number of output events, so
the actual point count can be far below the cap when values repeat:
- peak: take the bucket maximum and, when budget allows, keep the final zero so the
  last counter is not non-zero after the queue has drained;
- last: take the last value in the bucket;
- avg: time-weighted average load of the bucket, rounded half up.

Outputs:
1. Merged JSON: trace_view_with_pipeline_pending_rank{rank_id}.json, which appends the
   counter events to a copy of the source trace_view.json so the original trace can be
   inspected in the same Insight view (counters and duration events are shown together).

PID assignment: each pipeline gets a dedicated process (similar to AI Core Freq), and
the counter event name equals the process_name:
- First-level pipeline (Python CPU): PID = max_pid + 1, process_name = PYTHON_PROCESS_NAME
- Second-level pipeline (CANN CPU): PID = max_pid + 2, process_name = CANN_PROCESS_NAME
The ts field is a string with 3 decimal places, matching the ts type of all events in
the source trace_view.json so MindStudio Insight renders the counter bar chart correctly.

Integration: automatically registered as a cluster subcommand recipe, for example:
    msprof_analyze cluster -d <profiling_path> -m pipeline_pending_tasks
"""

import argparse
import json
import math
import os
from typing import Dict
from typing import List
from typing import Tuple

from msprof_analyze.cluster_analyse.recipes.base_recipe_analysis import BaseRecipeAnalysis
from msprof_analyze.prof_common.constant import Constant
from msprof_analyze.prof_common.file_manager import FileManager
from msprof_analyze.prof_common.logger import get_logger

logger = get_logger()


class PipelinePendingTasks(BaseRecipeAnalysis):
    """Compute pending task counts for both pipelines and emit Chrome Trace Event counter events."""

    # This recipe only depends on trace_view.json; declare TEXT input support for the public entry check.
    supports_text_input = True

    # Fixed Chrome Trace Event fields
    PH_COUNTER = "C"
    PH_METADATA = "M"
    NAME_PROCESS = "process_name"
    NAME_PROCESS_LABELS = "process_labels"
    NAME_PROCESS_SORT_INDEX = "process_sort_index"

    # Process names in the process_name metadata of the source trace_view.json
    PYTHON_PROCESS = "Python"
    CANN_PROCESS = "CANN"

    # First-level pipeline (Python CPU): enqueue/dequeue event categories, paired by args.correlation_id
    CAT_ENQUEUE = "enqueue"
    CAT_DEQUEUE = "dequeue"
    # Second-level pipeline (CANN CPU): event name used by the CANN runtime to submit tasks to the device queue
    CANN_LAUNCH_NAME = "Node@launch"

    # Output process names (also counter event names; aligned with AI Core Freq, where name equals process_name)
    PYTHON_PROCESS_NAME = "一级流水(Python CPU)"
    CANN_PROCESS_NAME = "二级流水(CANN CPU)"
    OUTPUT_PROCESS_LABELS = "NPU 0"
    PYTHON_SORT_INDEX = 15
    CANN_SORT_INDEX = 16
    # Key of the counter event args
    ARGS_COUNT_KEY = "Pending Task Count"

    # Downsampling target point cap. AI Core Freq usually has only a few sampling points
    # in the source trace, while the sweep line produces a point for every op start/end and
    # can reach hundreds of thousands of points in high-frequency scenarios such as vLLM.
    # Dumping them directly can freeze MindStudio Insight. Downsample to <= DEFAULT_MAX_POINTS
    # points, taking the peak count in each time window to preserve queue build-up peaks.
    DEFAULT_MAX_POINTS = 1000

    # Downsampling aggregation strategies
    #   peak: maximum count in the window (default; preserves build-up peaks and never
    #         under-reports); keeps an extra final zero when max_points >= 2
    #   last: last count in the window (sampling semantics; keeps the drain information
    #         and reflects the instantaneous state at the end of the window)
    #   avg:  time-weighted average load of the window, rounded half up
    STRATEGY_PEAK = "peak"
    STRATEGY_LAST = "last"
    STRATEGY_AVG = "avg"
    SAMPLE_STRATEGIES = (STRATEGY_PEAK, STRATEGY_LAST, STRATEGY_AVG)
    DEFAULT_SAMPLE_STRATEGY = STRATEGY_PEAK

    OUTPUT_FILE_TEMPLATE = "pipeline_pending_tasks_rank{rank_id}.json"
    MERGED_FILE_TEMPLATE = "trace_view_with_pipeline_pending_rank{rank_id}.json"
    TRACE_VIEW_FILE = "trace_view.json"

    @property
    def base_dir(self):
        return os.path.basename(os.path.dirname(__file__))

    @property
    def required_db_keys(self):
        # Main input is trace_view.json; the profiler DB is optional
        return []

    @staticmethod
    def _non_negative_int(value):
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError(f"invalid int value: {value!r}")
        if ivalue < 0:
            raise argparse.ArgumentTypeError("--max_points must be >= 0 (0 disables window downsampling)")
        return ivalue

    @classmethod
    def add_parser_argument(cls, parser):
        parser.add_argument("--disable_python", action="store_true", help="跳过一级流水(Python CPU)计算")
        parser.add_argument("--disable_cann", action="store_true", help="跳过二级流水(CANN CPU)计算")
        parser.add_argument(
            "--merge_to_source",
            dest="merge_to_source",
            action="store_true",
            default=True,
            help="将 Counter 事件追加到源 trace_view.json 副本，生成合并文件"
            "（默认开启；Insight 打开单文件即可同屏关联原始 trace 定位问题，"
            "柱状图与原始 Duration 事件同屏显示）",
        )
        parser.add_argument(
            "--max_points",
            type=cls._non_negative_int,
            default=cls.DEFAULT_MAX_POINTS,
            help="单条流水 Counter 事件的输出点数上限（默认 %d）。"
            "扫描线原始变化点可达几十万，直接输出会导致 Insight 渲染卡死。"
            "输出前先做无损同值合并（相邻同值点只保留首点），合并后仍超上限时再按窗口降采样。"
            "设为 0 禁用窗口降采样（仍做同值合并，输出为去掉冗余后的变化点）；"
            "1 只保留峰值；>=2 时 peak 会额外保留终态零。" % cls.DEFAULT_MAX_POINTS,
        )
        parser.add_argument(
            "--sample_strategy",
            choices=list(cls.SAMPLE_STRATEGIES),
            default=cls.DEFAULT_SAMPLE_STRATEGY,
            help="降采样聚合策略（默认 %s）：peak=取窗口峰值（保留堆积最坏情况，"
            "不漏报异常）；last=取窗口末值（符合采样语义，保留归零信息，"
            "反映窗口结束瞬时状态）；avg=按持续时间加权求窗口平均负载并四舍五入。"
            "窗口聚合后还会再做一次同值合并，实际输出点数可能远小于 --max_points" % cls.DEFAULT_SAMPLE_STRATEGY,
        )

    def _selected_ranks(self) -> List[int]:
        """Select ranks to analyze according to --rank_list; 'all' means every rank."""
        if self._rank_list == "all":
            return list(self._data_map)
        selected = []
        for rank_id in self._rank_list:
            if rank_id in self._data_map:
                selected.append(rank_id)
            else:
                logger.warning("Rank %s in --rank_list not found in profiling data.", rank_id)
        return selected

    def run(self, context):
        if not self._data_map:
            logger.error("No rank data found, skip pipeline pending tasks analysis.")
            return
        failed_ranks = []
        for rank_id in self._selected_ranks():
            try:
                self._analyze_rank(rank_id, self._data_map[rank_id])
            except Exception:
                logger.exception("Rank %s pipeline pending tasks analysis failed.", rank_id)
                failed_ranks.append(rank_id)
        if failed_ranks:
            raise RuntimeError(f"pipeline_pending_tasks failed for rank(s): {failed_ranks}")

    def _analyze_rank(self, rank_id, rank_path):
        trace_view_path = os.path.join(rank_path, Constant.SINGLE_OUTPUT, self.TRACE_VIEW_FILE)
        if not os.path.isfile(trace_view_path):
            logger.error(
                "Rank %s: trace_view.json is not a regular file: %s, skip.",
                rank_id,
                trace_view_path,
            )
            return
        logger.info("Rank %s: loading trace_view.json from %s", rank_id, trace_view_path)
        try:
            raw_data = FileManager.read_json_file(trace_view_path)
        except (OSError, ValueError, RuntimeError):
            logger.exception(
                "Rank %s: failed to read trace_view.json: %s",
                rank_id,
                trace_view_path,
            )
            return
        if not raw_data or not isinstance(raw_data, list):
            logger.error("Rank %s: trace_view.json is empty or invalid, skip.", rank_id)
            return

        pid_map = self._resolve_process_pids(raw_data)
        if not pid_map:
            logger.error("Rank %s: no process_name metadata found in trace_view.json, skip.", rank_id)
            return

        disable_python = self._extra_args.get("disable_python", False)
        disable_cann = self._extra_args.get("disable_cann", False)
        merge_to_source = self._extra_args.get("merge_to_source", True)
        max_points = self._extra_args.get("max_points", self.DEFAULT_MAX_POINTS)
        sample_strategy = self._extra_args.get("sample_strategy", self.DEFAULT_SAMPLE_STRATEGY)

        # Create a dedicated process for each pipeline: PID = max source PID + incremental offset
        base_pid = self._resolve_output_pid(raw_data)
        events: List[dict] = []
        python_count = 0
        cann_count = 0

        if not disable_python and self.PYTHON_PROCESS in pid_map:
            python_pid = pid_map[self.PYTHON_PROCESS]
            output_pid = base_pid
            # Count only enqueue/dequeue events, not cpu_op/python_function
            raw_counts = self._compute_enqueue_dequeue_counts(raw_data, python_pid)
            python_counts = self._downsample_counts(raw_counts, max_points, sample_strategy)
            events.extend(self._build_process_metadata(output_pid, self.PYTHON_PROCESS_NAME, self.PYTHON_SORT_INDEX))
            events.extend(self._build_counter_events(python_counts, output_pid, self.PYTHON_PROCESS_NAME))
            python_count = len(python_counts)
            logger.info(
                "Rank %s: 一级流水(Python CPU) 变化点 %d -> 输出 %d 点 (max_points=%d, strategy=%s, 同值合并已启用).",
                rank_id,
                len(raw_counts),
                len(python_counts),
                max_points,
                sample_strategy,
            )
        elif not disable_python:
            logger.warning("Rank %s: Python process not found in trace_view.json, skip 一级流水.", rank_id)

        if not disable_cann and self.CANN_PROCESS in pid_map:
            cann_pid = pid_map[self.CANN_PROCESS]
            output_pid = base_pid + 1
            # Count only Node@launch events, not helper calls such as GetWorkspaceSize
            raw_counts = self._compute_interval_counts(raw_data, cann_pid, self.CANN_LAUNCH_NAME)
            cann_counts = self._downsample_counts(raw_counts, max_points, sample_strategy)
            events.extend(self._build_process_metadata(output_pid, self.CANN_PROCESS_NAME, self.CANN_SORT_INDEX))
            events.extend(self._build_counter_events(cann_counts, output_pid, self.CANN_PROCESS_NAME))
            cann_count = len(cann_counts)
            logger.info(
                "Rank %s: 二级流水(CANN CPU) 变化点 %d -> 输出 %d 点 (max_points=%d, strategy=%s, 同值合并已启用).",
                rank_id,
                len(raw_counts),
                len(cann_counts),
                max_points,
                sample_strategy,
            )
        elif not disable_cann:
            logger.warning("Rank %s: CANN process not found in trace_view.json, skip 二级流水.", rank_id)

        if python_count == 0 and cann_count == 0:
            logger.warning("Rank %s: no pipeline pending tasks counter events generated, skip output.", rank_id)
            return

        if merge_to_source:
            merged_file = os.path.join(self._output_path, self.MERGED_FILE_TEMPLATE.format(rank_id=rank_id))
            self._write_merged_json(merged_file, raw_data, events)
            logger.info(
                "Rank %s: merged trace written to %s (一级流水 %d events, 二级流水 %d events, total %d).",
                rank_id,
                merged_file,
                python_count,
                cann_count,
                len(events),
            )
        else:
            output_file = os.path.join(self._output_path, self.OUTPUT_FILE_TEMPLATE.format(rank_id=rank_id))
            self._write_json(output_file, events)
            logger.info(
                "Rank %s: pipeline pending tasks written to %s (一级流水 %d events, 二级流水 %d events, total %d).",
                rank_id,
                output_file,
                python_count,
                cann_count,
                len(events),
            )

    @classmethod
    def _build_counter_events(cls, counts, output_pid, counter_name):
        """Build counter events (ph="C") from sweep-line counts, using the AI Core Freq bar-chart format.

        One counter event is emitted per count change, with args carrying the current
        pending task count. count=0 points are kept so the bar chart shows idle queue
        periods correctly.

        ts is formatted as a string with 3 decimal places to match the ts type of all
        events in the source trace_view.json (duration/counter events there use strings
        such as "1782806781007976.000"), ensuring MindStudio Insight renders the counter
        bar chart (numeric ts values render as blank bars). counter_name equals
        process_name, matching the AI Core Freq convention.
        """
        if not counts:
            logger.warning("No counter events for %s, skip.", counter_name)
            return []
        events: List[dict] = []
        for ts, count in counts:
            events.append(
                {
                    "ph": cls.PH_COUNTER,
                    "name": counter_name,
                    "pid": output_pid,
                    "tid": 0,
                    "ts": f"{ts:.3f}",
                    "args": {
                        cls.ARGS_COUNT_KEY: count,
                    },
                }
            )
        return events

    @classmethod
    def _build_process_metadata(cls, pid, process_name, sort_index):
        """Build process metadata (process_name/process_labels/process_sort_index), matching AI Core Freq.

        These three metadata events make MindStudio identify the process as a dedicated
        counter process and render it as a bar chart.
        """
        return [
            {"ph": cls.PH_METADATA, "pid": pid, "tid": 0, "name": cls.NAME_PROCESS, "args": {"name": process_name}},
            {
                "ph": cls.PH_METADATA,
                "pid": pid,
                "tid": 0,
                "name": cls.NAME_PROCESS_LABELS,
                "args": {"labels": cls.OUTPUT_PROCESS_LABELS},
            },
            {
                "ph": cls.PH_METADATA,
                "pid": pid,
                "tid": 0,
                "name": cls.NAME_PROCESS_SORT_INDEX,
                "args": {"sort_index": sort_index},
            },
        ]

    @staticmethod
    def _compute_enqueue_dequeue_counts(raw_data, target_pid) -> List[Tuple[float, int]]:
        """First-level pipeline (Python CPU): count queue depth after pairing by args.correlation_id.

        Only paired tasks produce (enqueue_ts, +1) and (dequeue_ts, -1). Unmatched dequeue
        events are ignored with a warning; unmatched enqueue events are treated as still
        queued at the end of the trace. Legacy traces without correlation_id fall back to
        +/-1 with a warning. The duration [ts, ts+dur) is not used because dur is the time
        spent by the enqueue/dequeue operation itself.
        """
        enqueues: Dict[str, List[float]] = {}
        dequeues: Dict[str, List[float]] = {}
        legacy_deltas: List[Tuple[float, int]] = []
        missing_cid = 0

        for item in raw_data:
            if not isinstance(item, dict):
                continue
            if item.get("pid") != target_pid:
                continue
            cat = item.get("cat")
            if cat not in (PipelinePendingTasks.CAT_ENQUEUE, PipelinePendingTasks.CAT_DEQUEUE):
                continue
            ts = item.get("ts")
            if ts is None:
                continue
            try:
                ts_value = float(ts)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(ts_value):
                logger.warning("Skip non-finite enqueue/dequeue ts=%r (pid=%s, cat=%s).", ts, target_pid, cat)
                continue

            args = item.get("args") or {}
            cid = args.get("correlation_id")
            if cid is None:
                missing_cid += 1
                legacy_deltas.append((ts_value, 1 if cat == PipelinePendingTasks.CAT_ENQUEUE else -1))
                continue
            cid = str(cid)
            if cat == PipelinePendingTasks.CAT_ENQUEUE:
                enqueues.setdefault(cid, []).append(ts_value)
            else:
                dequeues.setdefault(cid, []).append(ts_value)

        if missing_cid:
            logger.warning(
                "%d enqueue/dequeue event(s) without args.correlation_id; fall back to legacy +/-1.",
                missing_cid,
            )

        deltas: List[Tuple[float, int]] = list(legacy_deltas)
        unmatched_dequeue = 0
        unmatched_enqueue = 0
        for cid, dq_list in dequeues.items():
            eq_list = sorted(enqueues.get(cid, []))
            dq_list = sorted(dq_list)
            pair_n = min(len(eq_list), len(dq_list))
            for eq_ts, dq_ts in zip(eq_list[:pair_n], dq_list[:pair_n]):
                if dq_ts < eq_ts:
                    logger.warning("correlation_id=%s dequeue before enqueue; skip pair.", cid)
                    continue
                deltas.append((eq_ts, 1))
                deltas.append((dq_ts, -1))
            unmatched_dequeue += len(dq_list) - pair_n
            unmatched_enqueue += len(eq_list) - pair_n
            for eq_ts in eq_list[pair_n:]:
                deltas.append((eq_ts, 1))

        for cid, eq_list in enqueues.items():
            if cid not in dequeues:
                unmatched_enqueue += len(eq_list)
                deltas.extend((ts, 1) for ts in eq_list)

        if unmatched_dequeue:
            logger.warning("Ignored %d unmatched dequeue event(s) without enqueue.", unmatched_dequeue)
        if unmatched_enqueue:
            logger.warning("Kept %d unmatched enqueue event(s) as still queued.", unmatched_enqueue)

        return PipelinePendingTasks._sweep_line(deltas)

    @staticmethod
    def _compute_interval_counts(raw_data, target_pid, target_name) -> List[Tuple[float, int]]:
        """Second-level pipeline (CANN CPU): count the concurrency of [ts, ts+dur) for a named event.

        Only duration events with name=target_name (for example Node@launch) are counted;
        helper calls (GetWorkspaceSize/GetRes, etc.) are ignored. For Node@launch, dur is
        the time CANN spends submitting a task to the device queue, so the interval
        concurrency reflects how many launches are in flight at the same time.
        """
        deltas: List[Tuple[float, int]] = []
        for item in raw_data:
            if not isinstance(item, dict):
                continue
            if item.get("ph") != "X":
                continue
            if item.get("pid") != target_pid:
                continue
            if item.get("name") != target_name:
                continue
            ts = item.get("ts")
            dur = item.get("dur")
            if ts is None or dur is None:
                continue
            try:
                start_time = float(ts)
                duration = float(dur)
            except (TypeError, ValueError):
                continue
            end_time = start_time + duration
            if not (math.isfinite(start_time) and math.isfinite(duration) and math.isfinite(end_time)):
                logger.warning(
                    "Skip non-finite CANN interval ts=%r dur=%r (pid=%s, name=%s).",
                    ts,
                    dur,
                    target_pid,
                    target_name,
                )
                continue
            if duration <= 0:
                continue
            deltas.append((start_time, 1))
            deltas.append((end_time, -1))
        return PipelinePendingTasks._sweep_line(deltas)

    @staticmethod
    def _sweep_line(deltas) -> List[Tuple[float, int]]:
        """Merge deltas with a sweep line: sort by ts, sum deltas at the same timestamp, emit count changes.

        Input [(ts, delta), ...]; output [(ts, count), ...], where count is the number of
        pending tasks at that timestamp until the next change point. Multiple deltas at
        the same timestamp (for example concurrent enqueue/dequeue) are summed before
        emission. A timestamp whose net delta is zero does not change the step function
        and is skipped, except the first point (anchor for an all-zero series) and the
        last timestamp (trace end, required by avg integration and the terminal-zero
        logic). Non-finite timestamps are dropped with a warning, and the current delta
        is always consumed so the loop advances at least once per iteration.
        """
        finite_deltas = [d for d in deltas if math.isfinite(d[0])]
        if len(finite_deltas) != len(deltas):
            logger.warning("Dropped %d delta(s) with non-finite ts.", len(deltas) - len(finite_deltas))
        if not finite_deltas:
            return []
        finite_deltas.sort(key=lambda x: x[0])
        result: List[Tuple[float, int]] = []
        current_count = 0
        i = 0
        n = len(finite_deltas)
        while i < n:
            current_time = finite_deltas[i][0]
            # Consume all deltas at this timestamp first so each iteration advances
            delta_sum = finite_deltas[i][1]
            i += 1
            while i < n and finite_deltas[i][0] == current_time:
                delta_sum += finite_deltas[i][1]
                i += 1
            new_count = current_count + delta_sum
            # A counter is a step function: a point equal to the previous one is
            # redundant. Keep the first point (all-zero series) and the last timestamp
            # (trace end, needed by avg integration and the terminal-zero logic).
            if not result or new_count != current_count or i == n:
                result.append((current_time, new_count))
            current_count = new_count
        return result

    @staticmethod
    def _merge_equal_points(counts, keep_last=True) -> List[Tuple[float, int]]:
        """Drop interior points whose value equals the previous point.

        Counter events are step functions, so a consecutive point with the same value
        adds no information; the first point of each equal-value run keeps the earliest
        timestamp. The last point is kept by default even when it repeats the previous
        value, because its timestamp defines the end of the trace/window (the avg
        integration and the peak terminal-zero logic rely on it).
        """
        merged: List[Tuple[float, int]] = []
        last_index = len(counts) - 1
        for index, (ts, value) in enumerate(counts):
            if merged and merged[-1][1] == value and not (keep_last and index == last_index):
                continue
            merged.append((ts, value))
        # Preserve the caller's list identity when nothing was dropped.
        return merged if len(merged) != len(counts) else counts

    @staticmethod
    def _bucket_counts(counts, bucket_count, strategy) -> List[Tuple[float, int]]:
        """Aggregate count change points into bucket_count points over equal time windows.

        peak takes the maximum count in the window, last takes the last value, and avg is
        the time-weighted average rounded half up. The timestamp of a bucket is the last
        raw sampling point in that window; empty windows are skipped.
        """
        if not counts:
            return []
        ts_min, ts_max = counts[0][0], counts[-1][0]
        span = ts_max - ts_min
        if span <= 0 or bucket_count <= 0:
            return [(counts[-1][0], counts[-1][1])]
        window = span / bucket_count

        last_ts = [None] * bucket_count
        last_count = [0] * bucket_count
        max_count = [0] * bucket_count
        for ts, count in counts:
            idx = min(int((ts - ts_min) / window), bucket_count - 1)
            last_ts[idx] = ts
            last_count[idx] = count
            if count > max_count[idx]:
                max_count[idx] = count

        weighted = [0.0] * bucket_count
        if strategy == PipelinePendingTasks.STRATEGY_AVG:
            # Piecewise-constant integration: the count at counts[i] lasts until counts[i+1]
            for i in range(len(counts) - 1):
                start, end = counts[i][0], counts[i + 1][0]
                if end <= start:
                    continue
                count = counts[i][1]
                idx = min(int((start - ts_min) / window), bucket_count - 1)
                while idx < bucket_count:
                    w_start = ts_min + idx * window
                    w_end = w_start + window
                    lo = max(start, w_start)
                    hi = min(end, w_end)
                    if hi > lo:
                        weighted[idx] += count * (hi - lo)
                    if w_end >= end:
                        break
                    idx += 1

        result: List[Tuple[float, int]] = []
        for idx in range(bucket_count):
            if last_ts[idx] is None:
                continue
            if strategy == PipelinePendingTasks.STRATEGY_LAST:
                value = last_count[idx]
            elif strategy == PipelinePendingTasks.STRATEGY_AVG:
                w_start = ts_min + idx * window
                duration = min(window, ts_max - w_start)
                value = int(math.floor(weighted[idx] / duration + 0.5)) if duration > 0 else 0
            else:
                value = max_count[idx]
            result.append((last_ts[idx], value))
        return result

    @staticmethod
    def _downsample_counts(counts, max_points, strategy="peak") -> List[Tuple[float, int]]:
        """Downsample by bucketing over equal time windows; result <= max_points.

        The raw sweep-line result can contain hundreds of thousands of points (one per op
        start/end), and dumping it directly can freeze MindStudio Insight (AI Core Freq in
        the source trace usually has only a few sampling points). When the raw count
        exceeds max_points, the time span is split into max_points windows.
        For peak with max_points >= 2, one point is reserved for the final zero so the
        last counter is not non-zero after the queue has drained; max_points=1 keeps only
        the peak. Empty windows are skipped, so the result is <= max_points.

        counts: raw sweep-line result [(ts, count), ...] in increasing ts order.
        max_points: target point cap; returns the merged counts (adjacent equal values
            removed) when the point count is <= max_points or max_points <= 0
            (0 disables window bucketing).
        strategy: peak / last / avg, see SAMPLE_STRATEGIES; unknown values fall back to peak.

        Adjacent points with the same value are merged before and after bucketing: they
        add no step-function change and only inflate the JSON. The last point is kept so
        the trace end time survives.
        """
        # Counter points are a step function: adjacent points with the same value are
        # redundant. Merge them first so the cap check and bucketing only see real
        # changes (a short constant run may then need no bucketing at all).
        counts = PipelinePendingTasks._merge_equal_points(counts)
        if not counts or max_points <= 0 or len(counts) <= max_points:
            return counts
        if strategy not in PipelinePendingTasks.SAMPLE_STRATEGIES:
            strategy = PipelinePendingTasks.DEFAULT_SAMPLE_STRATEGY
        ts_min, ts_max = counts[0][0], counts[-1][0]
        if ts_max <= ts_min:
            return counts

        tail_ts, tail_value = counts[-1]
        # peak overwrites the final state with the bucket maximum; reserve one point
        # for the final zero when max_points >= 2
        reserve_tail = strategy == PipelinePendingTasks.STRATEGY_PEAK and tail_value == 0 and max_points >= 2
        budget = max_points - 1 if reserve_tail else max_points
        source = counts[:-1] if reserve_tail else counts
        result = PipelinePendingTasks._bucket_counts(source, budget, strategy)
        if reserve_tail:
            if result and result[-1][0] == tail_ts:
                result[-1] = (tail_ts, tail_value)
            else:
                result.append((tail_ts, tail_value))
        # One point is emitted per non-empty bucket even when the value repeats;
        # merge again so the JSON only carries real value changes.
        return PipelinePendingTasks._merge_equal_points(result)

    @staticmethod
    def _resolve_process_pids(raw_data) -> Dict[str, int]:
        """Map process names to PIDs from ph=="M" && name=="process_name" metadata."""
        pid_map: Dict[str, int] = {}
        for item in raw_data:
            if not isinstance(item, dict):
                continue
            if item.get("ph") != "M" or item.get("name") != "process_name":
                continue
            args = item.get("args") or {}
            name = args.get("name")
            pid = item.get("pid")
            if name and pid is not None:
                pid_map[name] = pid
        return pid_map

    @staticmethod
    def _resolve_output_pid(raw_data) -> int:
        """Output PID = max source PID + 1, creating a dedicated process that cannot clash with source processes."""
        max_pid = 0
        for item in raw_data:
            if not isinstance(item, dict):
                continue
            pid = item.get("pid")
            if pid is None:
                continue
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            max_pid = max(max_pid, pid_int)
        return max_pid + 1

    @staticmethod
    def _write_json(file_path, data):
        # Under non-UTF-8 locales such as cp936, ensure_ascii=False would write Chinese as
        # GBK bytes; escaping all non-ASCII characters keeps the output decodable as UTF-8,
        # and json.loads yields the same semantics.
        content = json.dumps(data, ensure_ascii=True)
        FileManager.create_common_file(file_path, content)

    @staticmethod
    def _write_merged_json(file_path, raw_data, events):
        """Append counter events to the source trace and write a merged JSON for Insight correlation."""
        merged = list(raw_data)
        merged.extend(events)
        content = json.dumps(merged, ensure_ascii=True)
        FileManager.create_common_file(file_path, content)
