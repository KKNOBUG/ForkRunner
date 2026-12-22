# -*- coding: utf-8 -*-

'''
    把数据库中一次数据生成任务的全部测试场景导出为excel表格，并写入本地下载目录
'''

from __future__ import annotations

import os
import shutil
import tempfile
from copy import copy
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from applications.data_generation.models.autotest_data_generate_result_model import AutoTestDataGenerateResultModel
from applications.data_generation.models.autotest_data_generate_task_model import AutoTestDataGenerateTaskModel
from applications.data_generation.schemas.autotest_data_generate_schema import normalize_generated_file_name
from applications.data_generation.services.autotest_data_generate_result_crud import AutoTestDataGenerateResultCrud
from applications.data_generation.services.autotest_data_generate_result_utils import get_result_value
from celery_scheduler.celery_task_contract import path_to_storage_key
from configure import PROJECT_CONFIG
from core.exceptions import ParameterException


_CASE_STEPS = "1、按照描述发送请求接口\n2、校验响应报文"
_EXPECTED_RESPONSES = {"正": "接口响应成功", "反": "接口响应失败"}


@dataclass(frozen=True)
class DataGenerateExportFile:
    """数据生成导出文件定位信息，负责接收参数并把参数保存到新对象的属性中"""
    file_name: str
    file_path: str
    storage_key: str
    size: int


def _write_cell(cell: Cell, value: Optional[str]) -> None:
    """将生成数据作为文本写入Excel单元格。"""
    cell.value = "" if value is None else value
    # 避免以“=”开头的测试数据被Excel当作公式执行。
    cell.data_type = "s"


def _normalize_results(results: Sequence[Any]) -> List[Dict[str, Any]]:
    """校验导出场景并原样保留名称，整理字段映射供工作簿写入。

    :param results: 任务已保存的全部测试场景。
    :return: 通过空名及重复校验的场景名称和字段映射列表。
    :raises ParameterException: 场景列表为空、名称无效或字段映射不合法。
    """
    if not results:
        raise ParameterException(message="导出数据生成结果失败, 当前任务没有可导出的测试场景")

    normalized: List[Dict[str, Any]] = []
    #已经出现过的场景名称
    seen_names = set()

    for result in results:
        #读取场景名称
        name = str(get_result_value(result, "scene_name") or "")
        #！：scenario_data必须是字典结构，允许空字典
        data = get_result_value(result, "scenario_data")

        if not name.strip():
            raise ParameterException(message="导出数据生成结果失败, 测试场景名称为空")
        if name in seen_names:
            raise ParameterException(message=f"导出数据生成结果失败, 测试场景名称重复: {name}")
        if not isinstance(data, Mapping):
            raise ParameterException(message=f"测试场景[{name}]的数据必须是字段映射")

        #当前场景名称不存在，添加进set
        seen_names.add(name)
        normalized_data: Dict[str, Any] = {}
        #提取出测试数据对应的键和值
        for raw_key, raw_value in data.items():
            path = str(raw_key)
            if path in normalized_data:
                raise ParameterException(message=f"测试场景[{name}]存在重复字段路径: {path}")
            normalized_data[path] = raw_value
        normalized.append({"scene_name": name, "scenario_data": normalized_data})
    return normalized


def _parse_scene_name(scene_name: str) -> tuple[str, str]:
    """拆出常规场景开头的正反标记，保留字段名括号及完整校验描述。

    :param scene_name: 第一张表中的原始场景名，包括基准场景和字段异常提示。
    :return: 案例显示用的场景名和正反标记，正交易场景为正，其他无标记行返回空标记。
    """
    if scene_name.startswith(("[正]", "[反]")):
        return scene_name[3:], scene_name[1]
    return scene_name, "正" if scene_name == "正交易场景" else ""


def _copy_test_case_header(sheet: Worksheet) -> None:
    """从案例模版的测试案例页或首个工作表复制首行及格式，未部署模版时保留空首行。

    :param sheet: 新建的测试案例页，仅写入表头、首行合并范围、行高和列宽。
    :raises OSError: 模版存在但无法读取。
    """
    path = os.path.join(PROJECT_CONFIG.OUTPUT_TEMPLATE_DIR, "案例模版.xlsx")
    if not os.path.isfile(path):
        return
    template = load_workbook(path, keep_links=False)
    try:
        source = template["测试案例"] if "测试案例" in template.sheetnames else template.worksheets[0]
        sheet.row_dimensions[1].height = source.row_dimensions[1].height
        for dimension in source.column_dimensions.values():
            for column in range(dimension.min, dimension.max + 1):
                sheet.column_dimensions[get_column_letter(column)].width = dimension.width
        for cell in source[1]:
            target = sheet.cell(1, cell.column)
            if isinstance(cell.value, str):
                _write_cell(target, cell.value)
            else:
                target.value = cell.value
            # 跨工作簿的样式编号不通用，分别复制样式属性。
            if cell.has_style:
                target.font = copy(cell.font)
                target.fill = copy(cell.fill)
                target.border = copy(cell.border)
                target.alignment = copy(cell.alignment)
                target.number_format = cell.number_format
                target.protection = copy(cell.protection)
        for merged in source.merged_cells.ranges:
            if merged.max_row == 1:
                sheet.merge_cells(str(merged))
    finally:
        template.close()


def _write_test_case_sheet(
        workbook: Workbook,
        results: Sequence[AutoTestDataGenerateResultModel],
        context: Mapping[str, str],
) -> None:
    """在常规工作簿末尾追加测试案例，复制模版表头，从第二行起每个场景写一条案例。

    :param workbook: 已生成测试数据页的工作簿，保存和关闭由导出服务负责。
    :param results: 与测试数据页相同的有序结果，含不带正反标记的提示行。
    :param context: 任务提交时保存的脚本步骤名称和脚本所属应用名称。
    """
    sheet = workbook.create_sheet("测试案例")
    for column, width in {"C": 54, "D": 54, "E": 24, "J": 32, "K": 20, "Q": 22}.items():
        sheet.column_dimensions[column].width = width
    _copy_test_case_header(sheet)
    wrapped = Alignment(vertical="center", wrap_text=True)
    for row, result in enumerate(results, start=2):
        scene_name, polarity = _parse_scene_name(get_result_value(result, "scene_name"))
        title = f"[{context['step_name']}][{scene_name}]"
        sheet.row_dimensions[row].height = 36
        sheet.cell(row, 2, row - 1)
        values = {
            3: title,
            4: title,
            5: context["project_name"],
            6: "中",
            7: polarity,
            10: _CASE_STEPS,
            11: _EXPECTED_RESPONSES.get(polarity, ""),
            17: "自动化-功能测试",
        }
        for column, value in values.items():
            if value:
                _write_cell(sheet.cell(row, column), value)
        for column in (3, 4, 10):
            sheet.cell(row, column).alignment = wrapped


def build_data_generate_workbook(results: Sequence[Any]) -> Workbook:
    """
        按“字段路径为列、场景为行”创建Excel内容。
        results：全部测试场景
        Workbook：一个excel文件对象
    """
    #检查整理测试结果，得到一个键值对数组
    scenarios = _normalize_results(results)
    field_paths: List[str] = []
    seen_paths = set()
    #读取一条测试场景
    for scenario in scenarios:
        #从测试场景获取测试数据的键
        for raw_path in scenario["scenario_data"]:
            path = str(raw_path)
            #快速去重并保留原本顺序
            if path not in seen_paths:
                seen_paths.add(path)
                field_paths.append(path)
    #创建一个工作薄对象
    workbook = Workbook()
    #获取当前活动工作表
    sheet = workbook.active
    #设置sheet名
    sheet.title = "测试数据"
    #冻结窗格，方便查看
    sheet.freeze_panes = "D2"

    #表格样式
    header_fill = PatternFill("solid", fgColor="2F75B5")
    section_fill = PatternFill("solid", fgColor="D9EAF7")
    thin = Side(style="thin", color="A6A6A6")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # 数据生成仅写入BODY；保留HEAD分区列以兼容数据编辑表格结构。
    headers = ["", "Head", "Body", *field_paths]
    for column, value in enumerate(headers, start=1):
        #表示表格中对应的单元格
        cell = sheet.cell(row=1, column=column)
        _write_cell(cell, value)
        #设置字段名列的样式
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        #对齐方式/自动换行
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    #写入每一条测试场景，从第二行开始
    for row, scenario in enumerate(scenarios, start=2):
        #组装该行要写入的数据
        values = [
            scenario["scene_name"],
            "",
            "",
            *(scenario["scenario_data"].get(path) for path in field_paths),
        ]
        #写哪一列
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column)
            _write_cell(cell, value)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border

    #设置excel表格的样式
    sheet.row_dimensions[1].height = 32
    sheet.column_dimensions["A"].width = min(
        80,
        max(24, max((len(scenario["scene_name"]) for scenario in scenarios), default=12) + 2),
    )
    sheet.column_dimensions["B"].width = 12
    sheet.column_dimensions["C"].width = 12
    for column in range(4, len(field_paths) + 4):
        sheet.column_dimensions[get_column_letter(column)].width = 24
    sheet.auto_filter.ref = (
        f"A1:{get_column_letter(len(field_paths) + 3)}{len(scenarios) + 1}"
    )
    return workbook


class AutoTestDataGenerateExportService:
    """从任务快照和结果重建常规工作簿，管理下载文件并原样发布智能生成的工作簿。"""

    def __init__(
            self,
            result_crud: Optional[AutoTestDataGenerateResultCrud] = None,
            output_root: Optional[str] = None,
    ):
        self.result_crud = result_crud or AutoTestDataGenerateResultCrud()
        self.output_root = os.path.abspath(output_root or PROJECT_CONFIG.OUTPUT_DOWNLOAD_DIR)

    @staticmethod
    def _safe_file_name(file_name: str) -> str:
        """
            验证生成的excel表格文件名
        """
        try:
            return normalize_generated_file_name(file_name)
        except ValueError as exc:
            raise ParameterException(message=str(exc)) from exc

    def _task_output_dir(self, task_code: str) -> str:
        """
            生成当前任务的专属输出目录
        """
        code = str(task_code or "").strip()
        if not code or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in code):
            raise ParameterException(message="数据生成任务标识不合法")
        target = os.path.abspath(os.path.join(self.output_root, "autotest_data_generate", code))
        if os.path.commonpath((self.output_root, target)) != self.output_root:
            raise ParameterException(message="数据生成导出目录越界")
        return target

    def get_task_file(
            self,
            task: AutoTestDataGenerateTaskModel,
            *,
            require_exists: bool = True,
    ) -> DataGenerateExportFile:
        """返回任务固定下载文件；智能生成用它保留Agent原始工作簿。"""
        file_name = self._safe_file_name(task.generated_file_name)
        file_path = os.path.abspath(os.path.join(
            self._task_output_dir(task.task_code),
            file_name,
        ))
        if require_exists and not os.path.isfile(file_path):
            raise ParameterException(message=f"数据生成文档[{file_name}]不存在")
        storage_key = (
            path_to_storage_key(file_path)
            if self.output_root == os.path.abspath(PROJECT_CONFIG.OUTPUT_DOWNLOAD_DIR)
            else os.path.relpath(file_path, self.output_root).replace("\\", "/")
        )
        return DataGenerateExportFile(
            file_name=file_name,
            file_path=file_path,
            storage_key=storage_key,
            size=os.path.getsize(file_path) if os.path.isfile(file_path) else 0,
        )

    def publish_task_file(
            self,
            task: AutoTestDataGenerateTaskModel,
            source_path: str | os.PathLike[str],
    ) -> DataGenerateExportFile:
        """将已校验的Agent工作簿原子发布到任务下载目录。"""
        source = os.path.realpath(os.fspath(source_path))
        if not os.path.isfile(source):
            raise ParameterException(message="待发布的智能生成工作簿不存在")
        target = self.get_task_file(task, require_exists=False)
        output_dir = os.path.dirname(target.file_path)
        os.makedirs(output_dir, exist_ok=True)
        temp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix=".intelligent_data_generate_",
                    suffix=".xlsx",
                    dir=output_dir,
                    delete=False,
            ) as temp_file:
                temp_path = temp_file.name
            shutil.copyfile(source, temp_path)
            os.replace(temp_path, target.file_path)
            temp_path = None
        finally:
            if temp_path and os.path.isfile(temp_path):
                os.unlink(temp_path)
        return self.get_task_file(task)

    async def export_task(
            self,
            task: AutoTestDataGenerateTaskModel,
    ) -> DataGenerateExportFile:
        """按提交时的案例信息导出常规任务，首次生成和再次下载均原子替换任务文件。

        :param task: 已保存场景的常规任务，历史快照允许缺少案例信息。
        :return: 导出完成的工作簿名称、路径、存储键和字节数。
        :raises ParameterException: 场景、文件名或任务标识无效。
        :raises OSError: 下载目录或工作簿文件读写失败。
        """
        #根据任务表的id查询数据生成结果表的内容
        results: List[AutoTestDataGenerateResultModel] = await self.result_crud.list_by_task_id(task.id)
        #构建excel工作薄
        workbook = build_data_generate_workbook(results)
        #校验生成文件名
        file_name = self._safe_file_name(task.generated_file_name)
        #计算任务专属输出目录
        output_dir = self._task_output_dir(task.task_code)
        #创建输出目录
        os.makedirs(output_dir, exist_ok=True)
        #
        target_path = os.path.abspath(os.path.join(output_dir, file_name))
        temp_path: Optional[str] = None
        try:
            # 旧任务没有提交时的名称快照，保留其原有单表下载格式。
            context = (task.interface_schema_snapshot or {}).get("case_context")
            if context:
                _write_test_case_sheet(workbook, results, context)
            with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix=".data_generate_",
                    suffix=".xlsx",
                    dir=output_dir,
                    delete=False,
            ) as temp_file:
                temp_path = temp_file.name
            workbook.save(temp_path)
            os.replace(temp_path, target_path)
            temp_path = None
        #异常时清理资源
        finally:
            workbook.close()
            if temp_path and os.path.isfile(temp_path):
                os.unlink(temp_path)

        if self.output_root == os.path.abspath(PROJECT_CONFIG.OUTPUT_DOWNLOAD_DIR):
            storage_key = path_to_storage_key(target_path)
        else:
            storage_key = os.path.relpath(target_path, self.output_root).replace("\\", "/")
        #返回包含四个属性的DataGenerateExportFile类
        return DataGenerateExportFile(
            file_name=file_name,
            file_path=target_path,
            storage_key=storage_key,
            size=os.path.getsize(target_path),
        )
