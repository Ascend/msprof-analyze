# Copyright (c) 2026, Huawei Technologies Co., Ltd.
# All rights reserved.
#
# Licensed under the Apache License, Version 2.0  (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import argparse
import json
import os
import tempfile
import unittest
from unittest.mock import call
from unittest.mock import patch

from msprof_analyze.cluster_analyse.cluster_analysis import Interface
from msprof_analyze.cluster_analyse.recipes.pipeline_pending_tasks.pipeline_pending_tasks import PipelinePendingTasks
from msprof_analyze.prof_common.constant import Constant


class TestSweepLine(unittest.TestCase):
    """Test the shared sweep-line merge PipelinePendingTasks._sweep_line."""

    def test_empty_returns_empty(self):
        self.assertEqual(PipelinePendingTasks._sweep_line([]), [])

    def test_single_plus_delta(self):
        self.assertEqual(PipelinePendingTasks._sweep_line([(100.0, 1)]), [(100.0, 1)])

    def test_pair_plus_minus_different_ts(self):
        # (100,+1),(200,-1) -> (100,1),(200,0)
        self.assertEqual(PipelinePendingTasks._sweep_line([(100.0, 1), (200.0, -1)]), [(100.0, 1), (200.0, 0)])

    def test_same_ts_deltas_merged(self):
        # Two +1 deltas at the same timestamp -> merged into count=2
        self.assertEqual(PipelinePendingTasks._sweep_line([(100.0, 1), (100.0, 1)]), [(100.0, 2)])

    def test_same_ts_plus_minus_cancel(self):
        # +1 and -1 at the same timestamp -> net 0
        self.assertEqual(PipelinePendingTasks._sweep_line([(100.0, 1), (100.0, -1)]), [(100.0, 0)])

    def test_unsorted_input_sorted(self):
        # Unsorted input must be sorted automatically
        self.assertEqual(
            PipelinePendingTasks._sweep_line([(300.0, -1), (100.0, 1), (200.0, 1)]),
            [(100.0, 1), (200.0, 2), (300.0, 1)],
        )

    def test_back_to_back_same_ts_no_duplicate(self):
        # A preceding -1 and a following +1 at the same timestamp net to 0; the
        # unchanged count is skipped (no redundant point), and the last timestamp is kept
        self.assertEqual(
            PipelinePendingTasks._sweep_line([(100.0, 1), (200.0, -1), (200.0, 1), (300.0, -1)]),
            [(100.0, 1), (300.0, 0)],
        )

    def test_sweep_line_skips_unchanged_interior_points(self):
        # count stays 1 on [0, 3): the no-op points at t=1/t=2 are dropped
        deltas = [(0.0, 1), (1.0, -1), (1.0, 1), (2.0, -1), (2.0, 1), (3.0, -1)]
        self.assertEqual(PipelinePendingTasks._sweep_line(deltas), [(0.0, 1), (3.0, 0)])

    def test_sweep_line_keeps_last_timestamp(self):
        # The last no-op timestamp is kept so the trace end time (used by avg) survives
        self.assertEqual(
            PipelinePendingTasks._sweep_line([(100.0, 1), (200.0, -1), (200.0, 1)]),
            [(100.0, 1), (200.0, 1)],
        )

    def test_nan_and_inf_skipped(self):
        # Non-finite timestamps must be dropped and must not block subsequent points
        result = PipelinePendingTasks._sweep_line(
            [(float("nan"), 1), (100.0, 1), (float("inf"), -1), (200.0, -1)]
        )
        self.assertEqual(result, [(100.0, 1), (200.0, 0)])


class TestComputeEnqueueDequeueCounts(unittest.TestCase):
    """Test first-level pipeline (Python) PipelinePendingTasks._compute_enqueue_dequeue_counts.

    Only the ts of cat=enqueue (+1) and cat=dequeue (-1) are counted; duration intervals are not used.
    """

    def test_empty_raw_data(self):
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts([], 1), [])

    def test_no_matching_pid(self):
        raw_data = [{"ph": "X", "pid": 2, "ts": 100, "dur": 14, "cat": "enqueue"}]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [])

    def test_cpu_op_ignored(self):
        # cpu_op must not be counted (PyTorch operator execution is not a queue operation)
        raw_data = [{"ph": "X", "pid": 1, "ts": 100, "dur": 50, "cat": "cpu_op", "name": "aten::add"}]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [])

    def test_python_function_ignored(self):
        # python_function call-stack frames must not be counted
        raw_data = [{"ph": "X", "pid": 1, "ts": 100, "dur": 50, "cat": "python_function"}]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [])

    def test_single_enqueue_dequeue_pair(self):
        # Enqueue@ts=100(+1), Dequeue@ts=200(-1) -> (100,1),(200,0)
        raw_data = [
            {
                "ph": "X",
                "pid": 1,
                "ts": 100,
                "dur": 14,
                "cat": "enqueue",
                "name": "Enqueue@op",
                "args": {"correlation_id": 1},
            },
            {
                "ph": "X",
                "pid": 1,
                "ts": 200,
                "dur": 10,
                "cat": "dequeue",
                "name": "Dequeue@op",
                "args": {"correlation_id": 1},
            },
        ]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(100.0, 1), (200.0, 0)])

    def test_two_overlapping_pairs(self):
        # Two tasks are enqueued overlapping
        # Enqueue@100(+1), Enqueue@150(+1), Dequeue@200(-1), Dequeue@250(-1)
        # -> (100,1),(150,2),(200,1),(250,0)
        raw_data = [
            {
                "ph": "X",
                "pid": 1,
                "ts": 100,
                "dur": 14,
                "cat": "enqueue",
                "name": "Enqueue@a",
                "args": {"correlation_id": 1},
            },
            {
                "ph": "X",
                "pid": 1,
                "ts": 150,
                "dur": 12,
                "cat": "enqueue",
                "name": "Enqueue@b",
                "args": {"correlation_id": 2},
            },
            {
                "ph": "X",
                "pid": 1,
                "ts": 200,
                "dur": 10,
                "cat": "dequeue",
                "name": "Dequeue@a",
                "args": {"correlation_id": 1},
            },
            {
                "ph": "X",
                "pid": 1,
                "ts": 250,
                "dur": 8,
                "cat": "dequeue",
                "name": "Dequeue@b",
                "args": {"correlation_id": 2},
            },
        ]
        self.assertEqual(
            PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1),
            [(100.0, 1), (150.0, 2), (200.0, 1), (250.0, 0)],
        )

    def test_dur_not_used_for_interval(self):
        # dur does not affect the count (ts only); a large dur does not extend the interval
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "dur": 9999, "cat": "enqueue", "name": "Enqueue@op"},
            {"ph": "X", "pid": 1, "ts": 110, "dur": 5, "cat": "dequeue", "name": "Dequeue@op"},
        ]
        # ts only: 100(+1),110(-1) -> (100,1),(110,0)
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(100.0, 1), (110.0, 0)])

    def test_string_ts_supported(self):
        # ts values in the source trace are strings and must be parsed correctly
        raw_data = [
            {"ph": "X", "pid": 1, "ts": "1782806781101024.170", "dur": 14, "cat": "enqueue", "name": "Enqueue@op"},
            {"ph": "X", "pid": 1, "ts": "1782806781101053.390", "dur": 35, "cat": "dequeue", "name": "Dequeue@op"},
        ]
        result = PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1)
        self.assertEqual(len(result), 2)
        self.assertAlmostEqual(result[0][0], 1782806781101024.17, places=2)
        self.assertEqual(result[0][1], 1)
        self.assertAlmostEqual(result[1][0], 1782806781101053.39, places=2)
        self.assertEqual(result[1][1], 0)

    def test_other_cat_ignored(self):
        # Other cat values such as cpu_op / user_annotation must not be counted
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "dur": 50, "cat": "cpu_op", "name": "aten::add"},
            {"ph": "X", "pid": 1, "ts": 110, "dur": 50, "cat": "user_annotation", "name": "step"},
            {"ph": "X", "pid": 1, "ts": 100, "dur": 14, "cat": "enqueue", "name": "Enqueue@op"},
            {"ph": "X", "pid": 1, "ts": 200, "dur": 10, "cat": "dequeue", "name": "Dequeue@op"},
        ]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(100.0, 1), (200.0, 0)])

    def test_isolated_dequeue_ignored(self):
        # An unmatched dequeue (cid=99) must be ignored and must not lower the count during later complete tasks
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 0, "cat": "dequeue", "args": {"correlation_id": 99}},
            {"ph": "X", "pid": 1, "ts": 10, "cat": "enqueue", "args": {"correlation_id": 1}},
            {"ph": "X", "pid": 1, "ts": 20, "cat": "dequeue", "args": {"correlation_id": 1}},
        ]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(10.0, 1), (20.0, 0)])

    def test_unmatched_enqueue_kept(self):
        # Tasks still queued at the end of the trace must remain counted as 1
        raw_data = [{"ph": "X", "pid": 1, "ts": 10, "cat": "enqueue", "args": {"correlation_id": 1}}]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(10.0, 1)])

    def test_duplicate_correlation_id_pairs_fifo(self):
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 10, "cat": "enqueue", "args": {"correlation_id": 1}},
            {"ph": "X", "pid": 1, "ts": 15, "cat": "enqueue", "args": {"correlation_id": 1}},
            {"ph": "X", "pid": 1, "ts": 20, "cat": "dequeue", "args": {"correlation_id": 1}},
            {"ph": "X", "pid": 1, "ts": 25, "cat": "dequeue", "args": {"correlation_id": 1}},
        ]
        self.assertEqual(
            PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1),
            [(10.0, 1), (15.0, 2), (20.0, 1), (25.0, 0)],
        )

    def test_missing_correlation_id_falls_back(self):
        # Legacy traces without correlation_id keep the +/-1 compatibility behavior
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "cat": "enqueue"},
            {"ph": "X", "pid": 1, "ts": 200, "cat": "dequeue"},
        ]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [(100.0, 1), (200.0, 0)])

    def test_nan_ts_skipped(self):
        raw_data = [{"ph": "X", "pid": 1, "ts": "NaN", "cat": "enqueue", "args": {"correlation_id": 1}}]
        self.assertEqual(PipelinePendingTasks._compute_enqueue_dequeue_counts(raw_data, 1), [])


class TestComputeIntervalCounts(unittest.TestCase):
    """Test second-level pipeline (CANN) PipelinePendingTasks._compute_interval_counts.

    Only the concurrency of [ts, ts+dur) intervals for name=target_name is counted.
    """

    def test_empty_raw_data(self):
        self.assertEqual(PipelinePendingTasks._compute_interval_counts([], 1, "Node@launch"), [])

    def test_no_matching_pid(self):
        raw_data = [{"ph": "X", "pid": 2, "ts": 100, "dur": 50, "name": "Node@launch"}]
        self.assertEqual(PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"), [])

    def test_only_matching_name_counted(self):
        # Only Node@launch is counted; other names are ignored
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "dur": 50, "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 110, "dur": 30, "name": "AscendCL@aclrtGetRes"},
            {"ph": "X", "pid": 1, "ts": 120, "dur": 20, "name": "AscendCL@GetWorkspaceSize"},
        ]
        # Only Node@launch[100,150) -> (100,1),(150,0)
        self.assertEqual(
            PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"), [(100.0, 1), (150.0, 0)]
        )

    def test_two_overlapping_launches(self):
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "dur": 200, "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 150, "dur": 200, "name": "Node@launch"},
        ]
        # [100,300) ∩ [150,350) -> (100,1),(150,2),(300,1),(350,0)
        self.assertEqual(
            PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"),
            [(100.0, 1), (150.0, 2), (300.0, 1), (350.0, 0)],
        )

    def test_zero_duration_ignored(self):
        raw_data = [
            {"ph": "X", "pid": 1, "ts": 100, "dur": 0, "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 200, "dur": 50, "name": "Node@launch"},
        ]
        # Only dur=50 is counted -> (200,1),(250,0)
        self.assertEqual(
            PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"), [(200.0, 1), (250.0, 0)]
        )

    def test_non_x_events_ignored(self):
        raw_data = [
            {"ph": "M", "pid": 1, "name": "process_name", "args": {"name": "CANN"}},
            {"ph": "X", "pid": 1, "ts": 100, "dur": 50, "name": "Node@launch"},
            {"ph": "s", "pid": 1, "ts": 120, "id": 1, "name": "Node@launch"},
        ]
        self.assertEqual(
            PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"), [(100.0, 1), (150.0, 0)]
        )

    def test_string_ts_supported(self):
        raw_data = [
            {"ph": "X", "pid": 1, "ts": "1782806781103957.050", "dur": 21.07, "name": "Node@launch"},
        ]
        result = PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch")
        self.assertEqual(len(result), 2)
        self.assertAlmostEqual(result[0][0], 1782806781103957.05, places=2)
        self.assertEqual(result[0][1], 1)

    def test_non_finite_interval_skipped(self):
        raw_data = [
            {"ph": "X", "pid": 1, "ts": "NaN", "dur": 10, "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 100, "dur": "NaN", "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 200, "dur": "inf", "name": "Node@launch"},
            {"ph": "X", "pid": 1, "ts": 300, "dur": 10, "name": "Node@launch"},
        ]
        self.assertEqual(
            PipelinePendingTasks._compute_interval_counts(raw_data, 1, "Node@launch"),
            [(300.0, 1), (310.0, 0)],
        )


class TestMergeEqualPoints(unittest.TestCase):
    """Test the lossless compression of step-function counter points."""

    def test_merge_drops_interior_equal_points(self):
        counts = [(0.0, 1), (1.0, 1), (2.0, 1), (3.0, 0)]
        self.assertEqual(PipelinePendingTasks._merge_equal_points(counts), [(0.0, 1), (3.0, 0)])

    def test_merge_keeps_last_timestamp(self):
        # All-zero series: keep the first and last point to preserve the span
        counts = [(0.0, 0), (1.0, 0), (2.0, 0)]
        self.assertEqual(PipelinePendingTasks._merge_equal_points(counts), [(0.0, 0), (2.0, 0)])

    def test_merge_keep_last_false(self):
        counts = [(0.0, 0), (1.0, 0), (2.0, 0)]
        self.assertEqual(
            PipelinePendingTasks._merge_equal_points(counts, keep_last=False),
            [(0.0, 0)],
        )


class TestDownsampleCounts(unittest.TestCase):
    """Test downsampling PipelinePendingTasks._downsample_counts.

    Adjacent equal-value points are merged losslessly first; if the merged result still
    exceeds max_points, change points are bucketed into equal time windows and the peak
    count is taken per bucket. max_points caps the number of output events, so the result
    can be far below the cap when values repeat.
    """

    def test_empty_returns_empty(self):
        self.assertEqual(PipelinePendingTasks._downsample_counts([], 10), [])

    def test_small_count_returns_unchanged(self):
        counts = [(100.0, 1), (200.0, 2), (300.0, 0)]
        self.assertIs(PipelinePendingTasks._downsample_counts(counts, 10), counts)

    def test_max_points_zero_still_merges_equal_points(self):
        # 0 disables window bucketing, but the lossless equal-value merge still applies
        counts = [(100.0, 1), (110.0, 1), (120.0, 1), (200.0, 0)]
        self.assertEqual(
            PipelinePendingTasks._downsample_counts(counts, 0),
            [(100.0, 1), (200.0, 0)],
        )

    def test_single_point_returns_unchanged(self):
        counts = [(100.0, 1)]
        self.assertIs(PipelinePendingTasks._downsample_counts(counts, 10), counts)

    def test_zero_span_returns_unchanged(self):
        counts = [(100.0, 1), (100.0, 2), (100.0, 0)]
        self.assertIs(PipelinePendingTasks._downsample_counts(counts, 1), counts)

    def test_downsample_reduces_count(self):
        counts = [(float(i), i % 3) for i in range(10)]
        result = PipelinePendingTasks._downsample_counts(counts, 3)
        self.assertLessEqual(len(result), 3)
        self.assertGreater(len(result), 0)

    def test_downsample_preserves_peak(self):
        counts = [(0.0, 1), (1.0, 5), (2.0, 1), (3.0, 0), (4.0, 2), (5.0, 1), (6.0, 0), (7.0, 0), (8.0, 0), (9.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 3)
        peak_values = [c for _, c in result]
        self.assertIn(5, peak_values)

    def test_downsample_ts_monotonic(self):
        counts = [(float(i), i % 4) for i in range(100)]
        result = PipelinePendingTasks._downsample_counts(counts, 10)
        ts_list = [t for t, _ in result]
        self.assertEqual(ts_list, sorted(ts_list))
        original_ts = set(t for t, _ in counts)
        for t in ts_list:
            self.assertIn(t, original_ts)

    def test_downsample_count_non_negative(self):
        counts = [(float(i), i % 5) for i in range(50)]
        result = PipelinePendingTasks._downsample_counts(counts, 5)
        for _, c in result:
            self.assertGreaterEqual(c, 0)

    def test_downsample_last_point_includes_final_zero(self):
        counts = [(0.0, 1), (10.0, 2), (20.0, 1), (30.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 2)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 2)
        self.assertEqual(result[1], (30.0, 0))

    def test_downsample_max_points_one(self):
        counts = [(0.0, 1), (10.0, 3), (20.0, 2), (30.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 1)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], 3)

    def test_downsample_large_dataset(self):
        # 2000 constant blocks -> 2000 merged points > max_points -> bucket peaks are
        # distinct, so the near-cap point count is preserved after the final merge
        counts = [(float(i), i // 50) for i in range(100000)]
        result = PipelinePendingTasks._downsample_counts(counts, 1000)
        self.assertLessEqual(len(result), 1000)
        self.assertGreater(len(result), 900)

    def test_downsample_peak_keeps_final_zero(self):
        # Review case: peak must keep a separate final zero even when it shares a bucket with the peak
        counts = [(0.0, 1), (10.0, 2), (20.0, 1), (30.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        self.assertEqual(result, [(20.0, 2), (30.0, 0)])

    def test_downsample_avg_time_weighted(self):
        # Review case: count=1 for 99% of the time; the time-weighted average is 0.99 -> 1
        counts = [(0.0, 1), (99.0, 0), (100.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 1, strategy="avg")
        self.assertEqual(result, [(100.0, 1)])

    def test_downsample_merges_equal_points_first(self):
        # count stays 1 on [0, 3); after the lossless merge there are only 2 points,
        # so no bucketing is needed and the start time stays 0 for every strategy
        counts = [(0.0, 1), (1.0, 1), (2.0, 1), (3.0, 0)]
        for strategy in PipelinePendingTasks.SAMPLE_STRATEGIES:
            self.assertEqual(
                PipelinePendingTasks._downsample_counts(counts, 2, strategy=strategy),
                [(0.0, 1), (3.0, 0)],
            )

    def test_downsample_output_has_no_interior_duplicates(self):
        counts = [(float(i), 1) for i in range(20)] + [(20.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 5, strategy="peak")
        self.assertEqual(result, [(0.0, 1), (20.0, 0)])
        self.assertTrue(all(a[1] != b[1] for a, b in zip(result, result[1:])))

    def test_downsample_output_merge_runs_after_bucketing(self):
        # Alternating 0/1 never merges at the entrance; every peak bucket is 1, so the
        # final merge must collapse the bucketed points to one plus the terminal zero.
        counts = [(float(i), i % 2) for i in range(2000)] + [(2000.0, 0)]
        result = PipelinePendingTasks._downsample_counts(counts, 100, strategy="peak")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 1)
        self.assertEqual(result[-1], (2000.0, 0))
        self.assertTrue(all(a[1] != b[1] for a, b in zip(result, result[1:])))


class TestDownsampleStrategies(unittest.TestCase):
    """Test the semantic differences of the peak/last/avg downsampling strategies."""

    def _make_counts(self):
        return [(0.0, 1), (10.0, 5), (20.0, 2), (30.0, 1), (40.0, 3), (50.0, 0)]

    def test_peak_strategy(self):
        result = PipelinePendingTasks._downsample_counts(
            self._make_counts(), 2, strategy=PipelinePendingTasks.STRATEGY_PEAK
        )
        self.assertEqual(len(result), 2)
        # Final state is 0; peak reserves one point for the final zero when max_points >= 2
        self.assertEqual([c for _, c in result], [5, 0])

    def test_peak_strategy_nonzero_tail(self):
        counts = [(0.0, 1), (10.0, 5), (20.0, 2), (30.0, 1), (40.0, 3), (50.0, 2)]
        result = PipelinePendingTasks._downsample_counts(counts, 2, strategy=PipelinePendingTasks.STRATEGY_PEAK)
        self.assertEqual([c for _, c in result], [5, 3])

    def test_last_strategy(self):
        result = PipelinePendingTasks._downsample_counts(
            self._make_counts(), 2, strategy=PipelinePendingTasks.STRATEGY_LAST
        )
        self.assertEqual(len(result), 2)
        self.assertEqual([c for _, c in result], [2, 0])

    def test_avg_strategy(self):
        result = PipelinePendingTasks._downsample_counts(
            self._make_counts(), 2, strategy=PipelinePendingTasks.STRATEGY_AVG
        )
        self.assertEqual(len(result), 2)
        # Time-weighted: window 0 = 1*10 + 5*10 + 2*5 = 70 -> 2.8 -> 3
        # window 1 = 2*5 + 1*10 + 3*10 = 50 -> 2
        self.assertEqual([c for _, c in result], [3, 2])

    def test_last_preserves_zero_which_peak_loses(self):
        counts = [(0.0, 3), (2.0, 0), (10.0, 1)]
        peak = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        last = PipelinePendingTasks._downsample_counts(counts, 2, strategy="last")
        self.assertEqual(peak[0][1], 3)
        self.assertEqual(last[0][1], 0)

    def test_peak_captures_spike_which_last_loses(self):
        counts = [(0.0, 1), (1.0, 9), (2.0, 1), (4.0, 0), (10.0, 0)]
        peak = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        last = PipelinePendingTasks._downsample_counts(counts, 2, strategy="last")
        self.assertEqual(peak[0][1], 9)
        self.assertEqual(last[0][1], 0)

    def test_avg_smooths_fluctuation(self):
        counts = [(0.0, 0), (2.0, 4), (4.0, 2), (10.0, 0)]
        peak = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        last = PipelinePendingTasks._downsample_counts(counts, 2, strategy="last")
        avg = PipelinePendingTasks._downsample_counts(counts, 2, strategy="avg")
        self.assertEqual(peak[0][1], 4)
        self.assertEqual(last[0][1], 2)
        self.assertEqual(avg[0][1], 2)

    def test_default_strategy_is_peak(self):
        counts = [(0.0, 1), (10.0, 5), (20.0, 2), (30.0, 0)]
        default = PipelinePendingTasks._downsample_counts(counts, 2)
        peak = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        self.assertEqual(default, peak)

    def test_strategies_same_point_count(self):
        # Monotonic counts so no bucket peak repeats and the final merge drops nothing
        counts = [(float(i), i) for i in range(100)]
        peak = PipelinePendingTasks._downsample_counts(counts, 10, strategy="peak")
        last = PipelinePendingTasks._downsample_counts(counts, 10, strategy="last")
        avg = PipelinePendingTasks._downsample_counts(counts, 10, strategy="avg")
        self.assertEqual(len(peak), len(last))
        self.assertEqual(len(last), len(avg))
        self.assertEqual([t for t, _ in peak], [t for t, _ in last])
        self.assertEqual([t for t, _ in last], [t for t, _ in avg])

    def test_invalid_strategy_falls_back_to_peak(self):
        counts = [(0.0, 1), (10.0, 5), (20.0, 2), (30.0, 0)]
        unknown = PipelinePendingTasks._downsample_counts(counts, 2, strategy="unknown")
        peak = PipelinePendingTasks._downsample_counts(counts, 2, strategy="peak")
        self.assertEqual(unknown, peak)


class TestMaxPointsArgument(unittest.TestCase):
    def _parser(self):
        parser = argparse.ArgumentParser()
        PipelinePendingTasks.add_parser_argument(parser)
        return parser

    def test_negative_rejected(self):
        with self.assertRaises(SystemExit):
            self._parser().parse_args(["--max_points", "-1"])

    def test_zero_allowed(self):
        self.assertEqual(self._parser().parse_args(["--max_points", "0"]).max_points, 0)

    def test_positive_allowed(self):
        self.assertEqual(self._parser().parse_args(["--max_points", "16"]).max_points, 16)


class TestMergeToSourceArgument(unittest.TestCase):
    def _parser(self):
        parser = argparse.ArgumentParser()
        PipelinePendingTasks.add_parser_argument(parser)
        return parser

    def test_default_is_merge(self):
        self.assertTrue(self._parser().parse_args([]).merge_to_source)

    def test_explicit_merge(self):
        self.assertTrue(self._parser().parse_args(["--merge_to_source"]).merge_to_source)


class TestTextInputCapability(unittest.TestCase):
    def test_pipeline_recipe_supports_text(self):
        from msprof_analyze.cluster_analyse.analysis.analysis_facade import AnalysisFacade

        self.assertTrue(PipelinePendingTasks.supports_text_input)
        self.assertTrue(AnalysisFacade.supports_text_input("pipeline_pending_tasks"))

    def test_unknown_recipe_does_not_support_text(self):
        from msprof_analyze.cluster_analyse.analysis.analysis_facade import AnalysisFacade

        self.assertFalse(AnalysisFacade.supports_text_input("not_a_recipe"))


class TestResolveProcessPids(unittest.TestCase):
    def test_resolve_python_and_cann(self):
        raw_data = [
            {"ph": "M", "pid": 3637, "name": "process_name", "args": {"name": "Python"}},
            {"ph": "M", "pid": 3724543, "name": "process_name", "args": {"name": "CANN"}},
            {"ph": "M", "pid": 3724736, "name": "process_name", "args": {"name": "AI Core Freq"}},
        ]
        pid_map = PipelinePendingTasks._resolve_process_pids(raw_data)
        self.assertEqual(pid_map["Python"], 3637)
        self.assertEqual(pid_map["CANN"], 3724543)
        self.assertEqual(pid_map["AI Core Freq"], 3724736)

    def test_ignore_invalid_metadata(self):
        raw_data = [
            {"ph": "M", "name": "thread_name", "args": {"name": "thread"}, "tid": 1, "pid": 1},
            {"ph": "M", "name": "process_name", "args": {}, "pid": 2},
            {"ph": "M", "name": "process_name", "args": {"name": "Python"}},
        ]
        pid_map = PipelinePendingTasks._resolve_process_pids(raw_data)
        self.assertEqual(pid_map, {})

    def test_empty(self):
        self.assertEqual(PipelinePendingTasks._resolve_process_pids([]), {})


class TestResolveOutputPid(unittest.TestCase):
    """Test _resolve_output_pid: output PID = max source PID + 1."""

    def test_max_pid_plus_one(self):
        raw_data = [
            {"ph": "M", "pid": 100, "name": "process_name", "args": {"name": "Python"}},
            {"ph": "X", "pid": 200, "ts": 1, "dur": 1},
            {"ph": "X", "pid": 350, "ts": 2, "dur": 1},
        ]
        self.assertEqual(PipelinePendingTasks._resolve_output_pid(raw_data), 351)

    def test_no_pid_returns_one(self):
        raw_data = [
            {"ph": "M", "name": "process_name", "args": {"name": "Python"}},
            {"ph": "X", "ts": 1, "dur": 1},
        ]
        self.assertEqual(PipelinePendingTasks._resolve_output_pid(raw_data), 1)

    def test_empty_returns_one(self):
        self.assertEqual(PipelinePendingTasks._resolve_output_pid([]), 1)

    def test_invalid_pid_ignored(self):
        raw_data = [
            {"ph": "X", "pid": "abc", "ts": 1, "dur": 1},
            {"ph": "X", "pid": 200, "ts": 2, "dur": 1},
        ]
        self.assertEqual(PipelinePendingTasks._resolve_output_pid(raw_data), 201)


class TestBuildCounterEvents(unittest.TestCase):
    """Test _build_counter_events: build counter events (ph="C") from sweep-line counts."""

    def test_events_counters_and_count(self):
        counts = [(100.0, 1), (200.0, 1), (300.0, 0)]
        events = PipelinePendingTasks._build_counter_events(counts, 201, PipelinePendingTasks.PYTHON_PROCESS_NAME)
        self.assertEqual(len(events), 3)
        for ev in events:
            self.assertEqual(ev["ph"], PipelinePendingTasks.PH_COUNTER)
            self.assertEqual(ev["name"], PipelinePendingTasks.PYTHON_PROCESS_NAME)
            self.assertEqual(ev["pid"], 201)
            self.assertEqual(ev["tid"], 0)
            self.assertIsInstance(ev["ts"], str)
            self.assertIn(PipelinePendingTasks.ARGS_COUNT_KEY, ev["args"])
        self.assertEqual(events[0]["ts"], "100.000")
        self.assertEqual(events[0]["args"][PipelinePendingTasks.ARGS_COUNT_KEY], 1)

    def test_ts_is_string_with_three_decimals(self):
        counts = [(1782806781099357.2, 1), (1782806781099992.8, 0)]
        events = PipelinePendingTasks._build_counter_events(counts, 201, "P")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["ts"], "1782806781099357.250")
        for ev in events:
            self.assertIsInstance(ev["ts"], str)

    def test_empty_counts_returns_empty(self):
        events = PipelinePendingTasks._build_counter_events([], 201, "P")
        self.assertEqual(events, [])


class TestBuildProcessMetadata(unittest.TestCase):
    """Test _build_process_metadata: build the three metadata events."""

    def test_metadata_three_events(self):
        metadata = PipelinePendingTasks._build_process_metadata(
            201, PipelinePendingTasks.PYTHON_PROCESS_NAME, PipelinePendingTasks.PYTHON_SORT_INDEX
        )
        self.assertEqual(len(metadata), 3)
        names = [m["name"] for m in metadata]
        self.assertEqual(
            names,
            [
                PipelinePendingTasks.NAME_PROCESS,
                PipelinePendingTasks.NAME_PROCESS_LABELS,
                PipelinePendingTasks.NAME_PROCESS_SORT_INDEX,
            ],
        )
        self.assertEqual(metadata[0]["args"]["name"], PipelinePendingTasks.PYTHON_PROCESS_NAME)
        self.assertEqual(metadata[2]["args"]["sort_index"], PipelinePendingTasks.PYTHON_SORT_INDEX)

    def test_cann_metadata_uses_cann_sort_index(self):
        metadata = PipelinePendingTasks._build_process_metadata(
            202, PipelinePendingTasks.CANN_PROCESS_NAME, PipelinePendingTasks.CANN_SORT_INDEX
        )
        self.assertEqual(metadata[0]["args"]["name"], PipelinePendingTasks.CANN_PROCESS_NAME)
        self.assertEqual(metadata[2]["args"]["sort_index"], PipelinePendingTasks.CANN_SORT_INDEX)


class TestRecipeRun(unittest.TestCase):
    """End-to-end test of run() using a temporary directory and real file writes."""

    def _make_params(self, tmp_dir, extra_args=None):
        return {
            Constant.COLLECTION_PATH: tmp_dir,
            Constant.DATA_MAP: {0: tmp_dir},
            Constant.RECIPE_NAME: "TestRecipe",
            Constant.EXPORT_TYPE: "text",
            Constant.PROFILING_TYPE: Constant.PYTORCH,
            Constant.CLUSTER_ANALYSIS_OUTPUT_PATH: tmp_dir,
            Constant.EXTRA_ARGS: extra_args or [],
        }

    def _make_trace_view(self):
        # pid=100 Python, pid=200 CANN
        # Python: enqueue/dequeue events (paired by correlation_id) + noise events
        # CANN: Node@launch events + noise events
        return [
            {"ph": "M", "pid": 100, "tid": 0, "name": "process_name", "args": {"name": "Python"}},
            {"ph": "M", "pid": 200, "tid": 0, "name": "process_name", "args": {"name": "CANN"}},
            # Python enqueue/dequeue (cpu_op/python_function must not be counted)
            {
                "ph": "X",
                "pid": 100,
                "tid": 10,
                "ts": 1000,
                "dur": 14,
                "name": "Enqueue@op1",
                "cat": "enqueue",
                "args": {"correlation_id": 1},
            },
            {
                "ph": "X",
                "pid": 100,
                "tid": 10,
                "ts": 1200,
                "dur": 12,
                "name": "Enqueue@op2",
                "cat": "enqueue",
                "args": {"correlation_id": 2},
            },
            {"ph": "X", "pid": 100, "tid": 10, "ts": 1050, "dur": 100, "name": "py_frame1", "cat": "python_function"},
            {
                "ph": "X",
                "pid": 100,
                "tid": 20,
                "ts": 1100,
                "dur": 10,
                "name": "Dequeue@op1",
                "cat": "dequeue",
                "args": {"correlation_id": 1},
            },
            {
                "ph": "X",
                "pid": 100,
                "tid": 20,
                "ts": 1400,
                "dur": 8,
                "name": "Dequeue@op2",
                "cat": "dequeue",
                "args": {"correlation_id": 2},
            },
            # CANN Node@launch (aclrtGetRes must not be counted)
            {"ph": "X", "pid": 200, "tid": 30, "ts": 1100, "dur": 300, "name": "Node@launch"},
            {"ph": "X", "pid": 200, "tid": 30, "ts": 1200, "dur": 50, "name": "AscendCL@aclrtGetRes"},
        ]

    def _write_trace(self, tmp_dir):
        ascend_dir = os.path.join(tmp_dir, Constant.SINGLE_OUTPUT)
        os.makedirs(ascend_dir)
        trace_path = os.path.join(ascend_dir, "trace_view.json")
        with open(trace_path, "w", encoding="utf-8") as f:
            json.dump(self._make_trace_view(), f)
        return trace_path

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_writes_valid_chrome_trace_json(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._write_trace(tmp_dir)
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            recipe._extra_args["merge_to_source"] = False
            recipe.run(context=None)

            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            self.assertTrue(os.path.exists(output_file))
            with open(output_file, "r", encoding="utf-8") as f:
                events = json.load(f)

            # One metadata set per pipeline; three metadata events each, six in total
            process_names = [e for e in events if e.get("name") == PipelinePendingTasks.NAME_PROCESS]
            self.assertEqual(len(process_names), 2)
            process_name_values = {e["args"]["name"] for e in process_names}
            self.assertEqual(
                process_name_values,
                {
                    PipelinePendingTasks.PYTHON_PROCESS_NAME,
                    PipelinePendingTasks.CANN_PROCESS_NAME,
                },
            )

            counters = [e for e in events if e.get("ph") == PipelinePendingTasks.PH_COUNTER]
            self.assertTrue(len(counters) > 0)

            python_counters = [e for e in counters if e["name"] == PipelinePendingTasks.PYTHON_PROCESS_NAME]
            cann_counters = [e for e in counters if e["name"] == PipelinePendingTasks.CANN_PROCESS_NAME]
            self.assertTrue(len(python_counters) > 0)
            self.assertTrue(len(cann_counters) > 0)

            for ev in counters:
                self.assertIn(
                    ev["name"], {PipelinePendingTasks.PYTHON_PROCESS_NAME, PipelinePendingTasks.CANN_PROCESS_NAME}
                )
                self.assertEqual(ev["tid"], 0)
                self.assertIsInstance(ev["ts"], str)
                self.assertIn(PipelinePendingTasks.ARGS_COUNT_KEY, ev["args"])

            # Output PIDs: Python = max(100,200)+1 = 201, CANN = 202
            self.assertEqual({e["pid"] for e in python_counters}, {201})
            self.assertEqual({e["pid"] for e in cann_counters}, {202})

            # Verify Python counts:
            # enqueue@1000(+1), enqueue@1200(+1), dequeue@1100(-1), dequeue@1400(-1)
            # (py_frame1 is not counted because cat=python_function; cpu_op is not counted either)
            # After sorting: 1000(+1),1100(-1),1200(+1),1400(-1)
            # -> (1000,1),(1100,0),(1200,1),(1400,0)
            python_counts = [(e["ts"], e["args"][PipelinePendingTasks.ARGS_COUNT_KEY]) for e in python_counters]
            self.assertEqual(python_counts, [("1000.000", 1), ("1100.000", 0), ("1200.000", 1), ("1400.000", 0)])

            # Verify CANN counts: Node@launch[1100,1400) -> (1100,1),(1400,0)
            # (AscendCL@aclrtGetRes is ignored because the name does not match)
            cann_counts = [(e["ts"], e["args"][PipelinePendingTasks.ARGS_COUNT_KEY]) for e in cann_counters]
            self.assertEqual(cann_counts, [("1100.000", 1), ("1400.000", 0)])

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_merge_keeps_zero_after_trailing_source_events(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            ascend_dir = os.path.join(tmp_dir, Constant.SINGLE_OUTPUT)
            os.makedirs(ascend_dir)
            trace = [
                {"ph": "M", "pid": 100, "tid": 0, "name": "process_name", "args": {"name": "Python"}},
                {"ph": "M", "pid": 200, "tid": 0, "name": "process_name", "args": {"name": "CANN"}},
                {
                    "ph": "X",
                    "pid": 100,
                    "tid": 1,
                    "ts": 100,
                    "name": "Enqueue@op",
                    "cat": "enqueue",
                    "args": {"correlation_id": 1},
                },
                {
                    "ph": "X",
                    "pid": 100,
                    "tid": 1,
                    "ts": 200,
                    "name": "Dequeue@op",
                    "cat": "dequeue",
                    "args": {"correlation_id": 1},
                },
                # Source event after the queue has drained; the merged counter must stay at zero
                {"ph": "X", "pid": 300, "tid": 1, "ts": 300, "dur": 10, "name": "tail_op"},
            ]
            with open(os.path.join(ascend_dir, PipelinePendingTasks.TRACE_VIEW_FILE), "w", encoding="utf-8") as f:
                json.dump(trace, f)

            recipe = PipelinePendingTasks(self._make_params(tmp_dir, ["--merge_to_source"]))
            recipe.run(context=None)

            merged_file = os.path.join(recipe._output_path, PipelinePendingTasks.MERGED_FILE_TEMPLATE.format(rank_id=0))
            with open(merged_file, "r", encoding="utf-8") as f:
                events = json.load(f)
            python_counters = [
                e
                for e in events
                if e.get("ph") == PipelinePendingTasks.PH_COUNTER
                and e.get("name") == PipelinePendingTasks.PYTHON_PROCESS_NAME
            ]
            self.assertEqual(python_counters[-1]["args"][PipelinePendingTasks.ARGS_COUNT_KEY], 0)
            self.assertTrue(any(e.get("name") == "tail_op" for e in events))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_defaults_to_merge_to_source(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._write_trace(tmp_dir)
            # merge_to_source is the default now; no flag is passed
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            recipe.run(context=None)

            merged_file = os.path.join(recipe._output_path, PipelinePendingTasks.MERGED_FILE_TEMPLATE.format(rank_id=0))
            standalone_file = os.path.join(
                recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0)
            )
            self.assertTrue(os.path.exists(merged_file))
            self.assertFalse(os.path.exists(standalone_file))

            with open(merged_file, "r", encoding="utf-8") as f:
                events = json.load(f)
            # Source events 9 (2M+5PythonX+2CANNX) + 2 metadata sets (6) + 4 python counters + 2 cann counters = 21
            self.assertEqual(len(events), 9 + 6 + 4 + 2)

            src_events = [e for e in events if e.get("ph") == "X"]
            self.assertEqual(len(src_events), 7)  # 5 python + 2 cann

            counters = [e for e in events if e.get("ph") == PipelinePendingTasks.PH_COUNTER]
            self.assertEqual(len(counters), 6)  # 4 python + 2 cann

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_skips_missing_trace_view(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            recipe.run(context=None)
            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            self.assertFalse(os.path.exists(output_file))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_with_disable_cann(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._write_trace(tmp_dir)
            recipe = PipelinePendingTasks(self._make_params(tmp_dir, ["--disable_cann"]))
            recipe._extra_args["merge_to_source"] = False
            recipe.run(context=None)

            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            with open(output_file, "r", encoding="utf-8") as f:
                events = json.load(f)
            counters = [e for e in events if e.get("ph") == PipelinePendingTasks.PH_COUNTER]
            cann_events = [e for e in counters if e["name"] == PipelinePendingTasks.CANN_PROCESS_NAME]
            self.assertEqual(len(cann_events), 0)
            self.assertTrue(any(e["name"] == PipelinePendingTasks.PYTHON_PROCESS_NAME for e in counters))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_with_disable_python(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._write_trace(tmp_dir)
            recipe = PipelinePendingTasks(self._make_params(tmp_dir, ["--disable_python"]))
            recipe._extra_args["merge_to_source"] = False
            recipe.run(context=None)

            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            with open(output_file, "r", encoding="utf-8") as f:
                events = json.load(f)
            counters = [e for e in events if e.get("ph") == PipelinePendingTasks.PH_COUNTER]
            python_events = [e for e in counters if e["name"] == PipelinePendingTasks.PYTHON_PROCESS_NAME]
            self.assertEqual(len(python_events), 0)
            self.assertTrue(any(e["name"] == PipelinePendingTasks.CANN_PROCESS_NAME for e in counters))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_respects_rank_list(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            rank0 = os.path.join(tmp_dir, "rank0")
            rank1 = os.path.join(tmp_dir, "rank1")
            os.makedirs(rank0)
            os.makedirs(rank1)
            params = self._make_params(rank0)
            params[Constant.DATA_MAP] = {0: rank0, 1: rank1}
            params[Constant.RANK_LIST] = "1"
            recipe = PipelinePendingTasks(params)
            with patch.object(PipelinePendingTasks, "_analyze_rank") as mock_analyze:
                recipe.run(context=None)
            self.assertEqual(mock_analyze.call_args_list, [call(1, rank1)])

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_run_raises_when_rank_fails(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            with patch.object(PipelinePendingTasks, "_analyze_rank", side_effect=RuntimeError("boom")):
                with patch(
                    "msprof_analyze.cluster_analyse.recipes.pipeline_pending_tasks."
                    "pipeline_pending_tasks.logger.exception"
                ) as mock_exception:
                    with self.assertRaises(RuntimeError):
                        recipe.run(context=None)
            self.assertTrue(mock_exception.called)

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_analyze_rank_rejects_directory(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            os.makedirs(os.path.join(tmp_dir, Constant.SINGLE_OUTPUT, PipelinePendingTasks.TRACE_VIEW_FILE))
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            recipe._analyze_rank(0, tmp_dir)  # a directory is not a regular file; skip without raising
            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            self.assertFalse(os.path.exists(output_file))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_analyze_rank_read_failure(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self._write_trace(tmp_dir)
            recipe = PipelinePendingTasks(self._make_params(tmp_dir))
            with patch(
                "msprof_analyze.cluster_analyse.recipes.pipeline_pending_tasks."
                "pipeline_pending_tasks.FileManager.read_json_file",
                side_effect=OSError("boom"),
            ):
                recipe._analyze_rank(0, tmp_dir)  # read failure must be caught and not propagated
            output_file = os.path.join(recipe._output_path, PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0))
            self.assertFalse(os.path.exists(output_file))

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_write_json_is_ascii(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "out.json")
            data = [{"name": PipelinePendingTasks.PYTHON_PROCESS_NAME}]
            PipelinePendingTasks._write_json(file_path, data)
            with open(file_path, "rb") as f:
                raw = f.read()
            self.assertTrue(raw.isascii())
            self.assertEqual(json.loads(raw.decode("utf-8")), data)

    @patch("msprof_analyze.prof_common.path_manager.PathManager.check_output_directory_path")
    def test_write_merged_json_is_ascii(self, _mock_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "merged.json")
            raw_data = [{"ph": "X", "name": "op"}]
            events = [{"ph": "C", "name": PipelinePendingTasks.CANN_PROCESS_NAME}]
            PipelinePendingTasks._write_merged_json(file_path, raw_data, events)
            with open(file_path, "rb") as f:
                content = f.read()
            self.assertTrue(content.isascii())
            self.assertEqual(json.loads(content.decode("utf-8")), raw_data + events)


class TestTextInputThroughInterface(unittest.TestCase):
    """Test that JSON-only input reaches the recipe through the public Interface entry."""

    @patch("msprof_analyze.cluster_analyse.cluster_analysis.PathManager.check_output_directory_path")
    @patch("msprof_analyze.cluster_analyse.cluster_analysis.ProfDataAllocate")
    def test_json_only_input_runs_via_interface(self, mock_allocator, _mock_output_check):
        with tempfile.TemporaryDirectory() as tmp_dir:
            TestRecipeRun()._write_trace(tmp_dir)

            allocator = mock_allocator.return_value
            allocator.allocate_prof_data.return_value = True
            allocator.data_map = {0: tmp_dir}
            allocator.data_type = Constant.TEXT
            allocator.prof_type = Constant.PYTORCH

            params = {
                Constant.PROFILING_PATH: tmp_dir,
                Constant.MODE: "pipeline_pending_tasks",
                Constant.CLUSTER_ANALYSIS_OUTPUT_PATH: tmp_dir,
                Constant.EXPORT_TYPE: "text",
                Constant.RANK_LIST: "0",
                Constant.PARALLEL_MODE: Constant.CONCURRENT_MODE,
            }
            with patch.object(PipelinePendingTasks, "get_extra_argument", return_value={"merge_to_source": False}):
                Interface(params).run()

            output_file = os.path.join(
                tmp_dir,
                Constant.CLUSTER_ANALYSIS_OUTPUT,
                "PipelinePendingTasks",
                PipelinePendingTasks.OUTPUT_FILE_TEMPLATE.format(rank_id=0),
            )
            self.assertTrue(os.path.isfile(output_file))
            with open(output_file, "r", encoding="utf-8") as f:
                events = json.load(f)
            self.assertTrue(any(e.get("ph") == PipelinePendingTasks.PH_COUNTER for e in events))


if __name__ == "__main__":
    unittest.main()
