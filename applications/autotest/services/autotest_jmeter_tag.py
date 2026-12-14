"""按应用查找JMeter导入脚本的默认标签。"""

from collections import defaultdict

from applications.autotest.dependencies import AutoTestServices
from enums import ResourceTag
from services import DataScope


JMETER_TAG_NAME = "Jmeter导入"
JMETER_TAG_MODE = "导入来源"


async def jmeter_tag_ids(projects: set[int], scope: DataScope, services: AutoTestServices) -> dict[int, int]:
    """批量查找目标应用中可见的导入标签。

    :param projects: 目标应用编号集合
    :param scope: 当前账号的数据范围
    :param services: 自动化测试服务
    :return: 应用编号与可复用标签编号的对应表
    """
    tag_scope = await scope.for_tag(ResourceTag.TAG.value)
    query = services.tag_curd.model.filter(tag_project__in=projects, tag_name=JMETER_TAG_NAME, state=0)
    owner = tag_scope.read_q("created_user")
    if owner is not None:
        query = query.filter(owner)
    candidates = defaultdict(dict)
    for project, mode, tag_id in await query.values_list("tag_project", "tag_mode", "id"):
        candidates[project][mode] = tag_id
    # 同名标签可分属多个大类，优先用导入来源，其余情况只复用唯一候选。
    return {
        project: modes[JMETER_TAG_MODE] if JMETER_TAG_MODE in modes else next(iter(modes.values()))
        for project, modes in candidates.items() if JMETER_TAG_MODE in modes or len(modes) == 1
    }
