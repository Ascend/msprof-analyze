# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2024 Huawei Technologies Co.,Ltd.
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
"""Shared, configurable size checks for profiling input files."""

import os

from msprof_analyze.prof_common.additional_args_manager import AdditionalArgsManager
from msprof_analyze.prof_common.constant import Constant


class FileSizeError(RuntimeError):
    """An input file exceeds its configured size limit."""


def check_file_size(file_path, *, text=False, max_size=None):
    """Check size without bypassing ownership or permission validation.

    Explicit byte limits take precedence over environment configuration.
    Existing callers using --force continue to bypass this size check.
    """
    if AdditionalArgsManager().force:
        return
    explicit_limit = max_size is not None
    env_name = 'MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB' if text else 'MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'
    if max_size is None:
        max_size = Constant.MAX_COMMON_SIZE if text else Constant.MAX_DATA_FILE_SIZE
        configured = os.environ.get(env_name)
        if configured is not None:
            if not configured.isascii() or not configured.isdecimal() or int(configured) <= 0:
                raise ValueError(f'{env_name} must be a positive integer in GiB, got {configured!r}.')
            max_size = int(configured) * 1024**3
    file_size = os.path.getsize(file_path)
    if file_size > max_size:
        adjustment = 'Increase the explicit byte limit' if explicit_limit else f'Increase {env_name}'
        raise FileSizeError(
            f'The file({file_path}) size is {file_size} bytes, exceeds the limit of {max_size} bytes. '
            f'{adjustment} and retry. '
            f'{Constant.FORCE_BYPASSES_SECURITY}'
        )
