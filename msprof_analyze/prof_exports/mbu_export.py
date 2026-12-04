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

from msprof_analyze.prof_exports.base_stats_export import BaseStatsExport
from msprof_analyze.prof_exports.mfu_export import QUERY_KERNEL_SHAPES_TEMPLATE
from msprof_analyze.prof_common.constant import Constant


# Issue #29 限定 Matmul / FlashAttention / GroupedMatmul 三类算子。
# 新增已验证的 Device opType 时更新此清单及中英文支持列表；SQL 和计算层共同使用。
TARGET_OP_TYPES = ("MatMulV2", "MatMulV3", "FlashAttentionScore", "GroupedMatmul", "GroupedMatMul")
OP_TYPE_PARAMS = tuple(f"op_type_{index}" for index in range(len(TARGET_OP_TYPES)))

QUERY_KERNEL_BYTES = QUERY_KERNEL_SHAPES_TEMPLATE.format(
    extra_columns=",\n            (SELECT value FROM STRING_IDS WHERE id = t.outputDataTypes) AS output_types",
    where_clause=(
        "WHERE task.startNs >= ? AND task.startNs <= ? "
        f"AND compute_info.type IN ({', '.join('?' for _ in TARGET_OP_TYPES)})"
    ),
)


class KernelBytesExport(BaseStatsExport):
    def __init__(self, db_path, recipe_name, step_range=None):
        params = {Constant.START_NS: 0, Constant.END_NS: Constant.MAX_INTEGER}
        if step_range is not None:
            params.update(step_range)
        params.update(zip(OP_TYPE_PARAMS, TARGET_OP_TYPES))
        super().__init__(db_path, recipe_name, param_dict=params)
        self._query = QUERY_KERNEL_BYTES

    def get_param_order(self):
        return [Constant.START_NS, Constant.END_NS, *OP_TYPE_PARAMS]
