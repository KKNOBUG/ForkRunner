"""将第三方请求及场景转换为平台请求步骤和数据源。"""

import re
from collections import defaultdict
from typing import Any

from applications.autotest.models.autotest_step_model import AutoTestStepModel
from applications.autotest.schemas.autotest_integration_schema import ImportInterface, ImportScene
from applications.autotest.schemas.autotest_step_schema import AutoTestStepCreate
from applications.autotest.services.autotest_data_source_parser import DataSourceMatrixParser
from applications.autotest.services.autotest_data_source_service import DataSourceService
from applications.autotest.services.autotest_runtime.protocol_tcp import resolve_tcp_frame_config
from core.exceptions import ParameterException
from enums import AutoTestCaseAttr, AutoTestStepType

SCENE_TYPES = {"正": AutoTestCaseAttr.TRUE_CASE, "反": AutoTestCaseAttr.FALSE_CASE}
FORM_FIELDS = {"form-data": "request_form_data", "x-www-form-urlencoded": "request_form_urlencoded"}


def key_value_rows(values: dict[str, str]) -> list[dict[str, str]]:
    """将请求头或表单转换为平台键值行。

    :param values: 字段名和值
    :return: 按提交顺序排列的键值行
    """
    return [{"key": key, "value": value, "desc": ""} for key, value in values.items()]


def request_step(template: ImportInterface) -> AutoTestStepCreate:
    """按协议和报文类型构造公共接口的请求步骤。

    :param template: 接口模板
    :return: 待绑定应用和配置的请求步骤
    :raises ParameterException: TCP编码无效
    """
    fields: dict[str, Any] = {"request_args_type": template.body_type}
    if template.protocol == "http":
        # get_param 仅接收，不写入 request_params，也不拼接到 URL。
        fields.update(step_type=AutoTestStepType.HTTP, request_method=template.method,
                      request_url=template.url, request_header=key_value_rows(template.headers))
    else:
        resolve_tcp_frame_config(template)
        fields["step_type"] = AutoTestStepType.TCP
        fields.update(template.model_dump(include={k for k in ImportInterface.model_fields if k.startswith("tcp_")}))
    if template.body_type == "json":
        fields["request_body"] = template.body
    elif template.body_type in ("xml", "raw"):
        fields["request_text"] = template.body
    elif template.body_type in FORM_FIELDS:
        fields[FORM_FIELDS[template.body_type]] = key_value_rows(template.body)
    return AutoTestStepCreate(step_no=1, step_name=template.interface_name, **fields)


def scene_names(scenes: list[ImportScene]) -> list[str]:
    """给同组重名场景追加序号并避开第三方已指定的名称。

    :param scenes: 同一类型的场景
    :return: 与输入顺序对应的唯一名称
    """
    reserved = {scene.name for scene in scenes}
    counters: dict[str, int] = {}
    result = []
    for scene in scenes:
        base = scene.name
        name = base
        if base in counters:
            while name in reserved:
                counters[base] += 1
                suffix = f"-{counters[base]}"
                name = base[:255 - len(suffix)] + suffix
            reserved.add(name)
        else:
            counters[base] = 0
        result.append(name)
    return result


def field_aliases(paths: dict[str, str]) -> dict[str, list[str]]:
    """按报文叶子字段建立名称到平台路径的索引。

    :param paths: 平台采集的正文路径和原值
    :return: 每个字段名对应的候选路径
    """
    aliases = defaultdict(list)
    for path in paths:
        leaf = path.rsplit("/", 1)[-1] if path.startswith("./") else path.rsplit(".", 1)[-1]
        aliases[re.sub(r"\[\d+\]$", "", leaf)].append(path)
    return aliases


def scene_values(scene: ImportScene, template: ImportInterface, paths: dict[str, str],
                 aliases: dict[str, list[str]]) -> dict[str, str]:
    """将场景替换字段定位到平台正文路径。

    :param scene: 场景
    :param template: 接口模板
    :param paths: 可替换字段路径
    :param aliases: 字段名称索引
    :return: 正文分区替换值
    :raises ParameterException: 字段不存在或路径不唯一
    """
    # GET 查询参数测试数据替换暂不处理，仍保留场景名。
    if template.method in ("GET", "HEAD"):
        return {}
    values = {}
    for key, value in scene.test_data.items():
        if value is None or value == "":
            continue
        matches = [key] if key in paths else aliases.get(key, [])
        if not matches and key in template.get_param:
            continue
        if not matches:
            raise ParameterException(message=f"场景[{scene.name}]的字段[{key}]在请求正文中不存在")
        if len(matches) != 1 or matches[0] in values:
            raise ParameterException(message=f"场景[{scene.name}]的字段[{key}]重复，请使用唯一的完整路径")
        # #不发送 不做删除处理，按普通字符串原样保存和发送。
        values[matches[0]] = DataSourceMatrixParser.cell_text_value(value)
    return values


async def build_datasets(template: ImportInterface, step: AutoTestStepCreate,
                         scenes: list[ImportScene]) -> dict[AutoTestCaseAttr, dict[str, Any]]:
    """复用数据源字段采集和矩阵解析生成正反脚本数据。

    :param template: 接口模板
    :param step: 公共接口请求步骤
    :param scenes: 全部场景
    :return: 按脚本属性分组的数据源创建参数
    :raises ParameterException: 场景字段无法定位
    """
    source = AutoTestStepModel(**step.model_dump(exclude_none=True))
    fields = DataSourceService.collect_step_report_original(source)
    paths = fields["BODY"]
    aliases = field_aliases(paths)
    header = ["场景", "HEAD", *fields["HEAD"], "BODY", *paths, "ASSERT_HEAD", "ASSERT_BODY"]
    prefix = [""] * (len(fields["HEAD"]) + 2)
    groups = defaultdict(list)
    for scene in scenes:
        groups[SCENE_TYPES[scene.type]].append(scene)

    datasets = {}
    for attr, group in groups.items():
        names = scene_names(group)
        matrix = [header]
        for name, scene in zip(names, group):
            values = scene_values(scene, template, paths, aliases)
            matrix.append([name, *prefix, *(values.get(path, "") for path in paths), "", ""])
        parsed, _, cleaned, axis = await DataSourceMatrixParser.parse_dataframe_matrix_async(
            matrix, axis=DataSourceMatrixParser.AXIS_HORIZONTAL
        )
        # 通用解析器会去掉无覆盖值的行，导入时这些行代表沿用模板的有效场景。
        rows = {row[0]: row for row in cleaned[1:]}
        datasets[attr] = {
            "parsed_data": {name: parsed.get(name, {}) for name in names},
            "dataset_names": names,
            "dataframe": [header, *(rows.get(row[0], row) for row in matrix[1:])],
            "axis": axis,
        }
    return datasets
