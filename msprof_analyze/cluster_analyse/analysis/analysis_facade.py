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
import time
from multiprocessing import Process, Value, Lock
from pathlib import Path
from tqdm import tqdm

from msprof_analyze.cluster_analyse.analysis.communication_analysis import CommunicationAnalysis
from msprof_analyze.cluster_analyse.analysis.comm_matrix_analysis import CommMatrixAnalysis
from msprof_analyze.cluster_analyse.analysis.step_trace_time_analysis import StepTraceTimeAnalysis
from msprof_analyze.cluster_analyse.analysis.host_info_analysis import HostInfoAnalysis
from msprof_analyze.cluster_analyse.analysis.cluster_base_info_analysis import ClusterBaseInfoAnalysis
from msprof_analyze.cluster_analyse.common_func.context import Context
from msprof_analyze.cluster_analyse.common_func.context import init_subprocess
from msprof_analyze.cluster_analyse.common_func.analysis_loader import get_class_from_name
from msprof_analyze.prof_common.additional_args_manager import AdditionalArgsManager
from msprof_analyze.prof_common.constant import Constant
from msprof_analyze.prof_common.json_output import set_json_success
from msprof_analyze.prof_common.logger import get_logger
from msprof_analyze.prof_common.path_manager import PathManager
from msprof_analyze.cluster_analyse.recipes.communication_group_map.communication_group_map import CommunicationGroupMap
from msprof_analyze.cluster_analyse.recipes.communication_time_sum.communication_time_sum import CommunicationTimeSum
from msprof_analyze.cluster_analyse.recipes.communication_matrix_sum.communication_matrix_sum import CommMatrixSum

logger = get_logger()


def run_task(analysis_cls, params, completed_processes, lock, config):
    init_subprocess(config)
    analysis = analysis_cls(params)
    analysis.run(completed_processes, lock)


class AnalysisFacade:
    text_module = {
        CommunicationAnalysis,
        StepTraceTimeAnalysis,
        CommMatrixAnalysis,
        HostInfoAnalysis,
        ClusterBaseInfoAnalysis,
    }
    db_module = {StepTraceTimeAnalysis, ClusterBaseInfoAnalysis, HostInfoAnalysis}

    def __init__(self, params: dict):
        self.params = params

    def cluster_analyze(self):
        # Use multiple processes for multiple profilers
        process_list = []
        if self.params.get(Constant.DATA_TYPE) == Constant.DB:
            analysis_module = self.db_module
            self.cluster_analyze_with_recipe()
        else:
            analysis_module = self.text_module

        num_processes = len(analysis_module)
        completed_processes = Value('i', 0)
        lock = Lock()

        # Custom progress bar format showing completed and total task counts
        bar_format = '{l_bar}{bar} | {n_fmt}/{total_fmt}'
        config = {
            "force": AdditionalArgsManager().force,
        }
        with tqdm(total=num_processes, desc="Cluster analyzing", bar_format=bar_format) as pbar:
            for analysis in analysis_module:
                process = Process(target=run_task, args=(analysis, self.params, completed_processes, lock, config))
                process.start()
                process_list.append(process)
            last_progress = 0
            while any(p.is_alive() for p in process_list):
                with lock:
                    current_progress = completed_processes.value
                if current_progress > last_progress:
                    pbar.update(current_progress - last_progress)
                    last_progress = current_progress
                time.sleep(0.1)
            for process in process_list:
                process.join()
            final_progress = completed_processes.value
            if final_progress > last_progress:
                pbar.update(final_progress - last_progress)

    def do_recipe(self, recipe_class):
        if not recipe_class or len(recipe_class) != 2:
            logger.error("Invalid input recipe_class, should be two elements, e.g. (class_name, class)")
            return
        try:
            logger.info("Recipe %s analysis is starting to launch.", recipe_class[0])
            with Context.create_context(self.params.get(Constant.PARALLEL_MODE)) as context:
                self.params[Constant.RECIPE_NAME] = recipe_class[0]
                with recipe_class[1](self.params) as recipe:
                    recipe.run(context)
            logger.info("Recipe %s analysis finished.", recipe_class[0])
        except Exception as e:
            logger.error("Recipe %s analysis launched failed, %s.", recipe_class[0], e)

    def recipe_analyze(self):
        recipe_class = get_class_from_name(self.params.get(Constant.ANALYSIS_MODE))
        if recipe_class:
            self.do_recipe(recipe_class)

    def cluster_statistic(self):
        recipe_class = get_class_from_name(Constant.CLUSTER_STATISTIC)
        if not recipe_class:
            raise RuntimeError("Could not load the cluster_statistic recipe.")
        recipe_name, recipe_type = recipe_class
        params = dict(self.params, **{Constant.RECIPE_NAME: recipe_name})
        output_dir = Path(params[Constant.CLUSTER_ANALYSIS_OUTPUT_PATH]) / Constant.CLUSTER_ANALYSIS_OUTPUT
        PathManager.check_output_directory_path(str(output_dir))
        db_path = output_dir / Constant.DB_CLUSTER_COMMUNICATION_ANALYZER
        mode = params.get(Constant.PARALLEL_MODE, Constant.CONCURRENT_MODE)

        if db_path.is_symlink():
            raise ValueError(
                f"Output database is a symbolic link at {db_path}. Use -o to select another output directory."
            )
        with Context.create_context(mode, max_workers=recipe_type.MAX_PENDING_RANKS) as context:
            with recipe_type(params) as recipe:
                tables = recipe.run(context)
            if tables is None:
                raise ValueError("No usable communication data for the selected ranks. See the analysis log.")
            mapping_params = dict(params, **{Constant.RECIPE_NAME: CommunicationGroupMap.__name__})
            with CommunicationGroupMap(mapping_params) as mapping_recipe:
                mapping_recipe.run(context)
                if mapping_recipe.group_df is not None and not mapping_recipe.group_df.empty:
                    tables.append(Constant.TABLE_COMMUNICATION_GROUP_MAPPING)
        base_info = ClusterBaseInfoAnalysis(params)
        base_info.run()
        if base_info.distributed_args:
            tables.append(Constant.TABLE_CLUSTER_BASE_INFO)

        step_trace = StepTraceTimeAnalysis(params)
        step_trace.run()
        if step_trace.step_data_list:
            tables.append(step_trace.CLUSTER_TRACE_TIME_TABLE)

        host_info = HostInfoAnalysis(params)
        host_info.run()
        if host_info.all_rank_host_info:
            tables.append(Constant.TABLE_HOST_INFO)
        if host_info.all_rank_device_info:
            tables.append(Constant.TABLE_RANK_DEVICE_MAP)

        message = {"tables": tables}
        if tables:
            message["db_path"] = str(db_path)
            logger.info("Generated cluster statistics in %s.", db_path)
        else:
            logger.info("No cluster statistics tables were written.")
        set_json_success(msg_dict=message)

    @staticmethod
    def supports_text_input(analysis_mode: str) -> bool:
        """Return whether the selected recipe declares support for TEXT (trace_view.json only) input."""
        recipe_class = get_class_from_name(analysis_mode)
        return bool(recipe_class and getattr(recipe_class[1], "supports_text_input", False))

    def cluster_analyze_with_recipe(self):
        recipes = [["CommunicationGroupMap", CommunicationGroupMap]]
        if self.params.get(Constant.ANALYSIS_MODE) in (Constant.ALL, Constant.COMMUNICATION_TIME):
            recipes.append(["CommunicationTimeSum", CommunicationTimeSum])
        if self.params.get(Constant.ANALYSIS_MODE) in (Constant.ALL, Constant.COMMUNICATION_MATRIX):
            recipes.append(["CommMatrixSum", CommMatrixSum])
        for recipe_class in recipes:
            self.do_recipe(recipe_class)
