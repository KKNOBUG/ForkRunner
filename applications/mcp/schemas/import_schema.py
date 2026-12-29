"""脚本上传会话及导入任务的工具参数。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from applications.mcp.services.jmeter.limits import JMX_MAX_BYTES
from .common_schema import OperatorInput, ProjectSelection
from .draft_schema import EXPECTED_REVISION_DESCRIPTION, REQUEST_ID_DESCRIPTION
from .step_schema import EnvironmentName


MAX_ATTACHMENT = 1024 * 1024
MAX_FILE = JMX_MAX_BYTES
MAX_TOTAL = 2 * MAX_ATTACHMENT
MAX_FILES = 8
_MAX_B64 = 4 * ((MAX_FILE + 2) // 3)
UPLOAD_SESSION_DESCRIPTION = "open 返回的上传会话ID，在会话有效期内使用。"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=False)


class Open(Input, OperatorInput, ProjectSelection):
    action: Literal["open"] = Field(description="为已有应用创建上传会话，返回 upload_session_id。")
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    format: Literal["auto", "python", "jmeter"] = Field(
        "auto",
        description="主文件格式。auto 按扩展名识别，python 对应 .py，jmeter 对应 .jmx。",
    )


class GetUpload(Input):
    action: Literal["get"] = Field(description="查询上传会话的文件清单和状态。")
    upload_session_id: str = Field(min_length=1, max_length=128, description=UPLOAD_SESSION_DESCRIPTION)


class Attachment(Input):
    name: str = Field(min_length=1, max_length=160, description="原始文件名，保留扩展名，不含目录。CSV 名称须与脚本引用一致。")
    content_base64: str = Field(min_length=1, max_length=_MAX_B64, description="原始文件字节的标准 Base64 编码，不含数据 URL 前缀。")


class Upload(Input):
    action: Literal["upload"] = Field(description="把主文件及其依赖提交到已打开的上传会话。")
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    upload_session_id: str = Field(min_length=1, max_length=128, description=UPLOAD_SESSION_DESCRIPTION)
    files: list[Attachment] = Field(
        min_length=1, max_length=MAX_FILES,
        description="提交一份 .py 或 .jmx 主文件及可选的 CSV 依赖。JMX 会话合计最多 8 MiB，Python 会话合计最多 2 MiB。Python 和 CSV 单文件最多 1 MiB。",
    )


class Dependency(Input):
    name: str = Field(min_length=1, max_length=160, description="会话清单中被脚本引用的 CSV 文件名，含扩展名且不可重复。")
    file_id: str = Field(min_length=1, max_length=128, description="同一会话清单中与 name 对应的依赖文件ID。")


class DraftTarget(Input):
    draft_id: str = Field(min_length=1, max_length=128, description="尝试合并本次导入结果的目标草稿ID。")
    expected_revision: PositiveInt = Field(description=EXPECTED_REVISION_DESCRIPTION)


class ScriptCandidate(Input):
    node_ref: str = Field(pattern=r"^n[1-9][0-9]{0,5}$", description="JMX_AI_REQUIRED 条目的 source_ref.node_ref，指向待转换的原组件。")
    expression: str = Field(min_length=2, max_length=4096, description=(
        "Agent依据原脚本编写的Python字典表达式。通过session_variables.get读取，键为写回变量名。"
        "内联JDBC改用jdbc:前缀加JSON对象，queries为原查询声明名数组，columns为原输出列名数组，"
        "pools为逐条对应的JDBCDataSource节点编号数组。须核对原路由，禁止传SQL正文或凭据。"
        "断言只返回布尔字段passed。仅允许简单条件、字符串处理、JSON和数值转换，禁止导入、外部访问和原始凭证。"
    ))


class Start(Input):
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    project_id: PositiveInt = Field(description="上传会话返回的所属应用ID。")
    file_id: str = Field(min_length=1, max_length=128, description="上传清单中主脚本的文件ID，CSV 文件另列在 dependencies。")
    format: Literal["auto", "python", "jmeter"] = Field("auto", description="主脚本解析格式。auto 按文件扩展名识别，显式指定时须与主文件一致。")
    dependencies: list[Dependency] = Field(
        default_factory=list, max_length=MAX_FILES - 1,
        description="本次导入需要的 CSV 文件清单，均须来自主文件所在会话。JMX 前置查询可按清单提供同名脱敏测试快照，将替代该查询并随步骤保存。",
    )
    target: DraftTarget | None = Field(None, description="指定要合并的已有草稿及修订号，省略时新建草稿。")
    enabled_only: bool = Field(False, description="仅新建 JMX 草稿时可传 true 以忽略停用项。默认保留停用项并跳过执行，不能与 target 同用。")
    csv_special_values: bool = Field(False, description=(
        "仅JMX的CSV数据集。默认保留原文。用户明确要求按平台特殊值导入时传true，"
        "查询参数、请求头及表单的#空字符串和#NULL写为空串，#单个空格写入一个空格，#不发送移除字段。"))
    env_name: EnvironmentName | None = Field(None, description="仅JMX，用户指定的整份脚本执行环境，优先于变量推断")
    candidates: list[ScriptCandidate] = Field(default_factory=list, max_length=64, description=(
        "仅JMX。针对未识别脚本提交Agent候选，使用新的request_id。未确认时生成默认跳过且阻止发布的预览。"))
    approved_import_id: str | None = Field(None, pattern=r"^[0-9a-f]{64}$", description=(
        "仅在向用户展示全部候选并获得明确确认后填写上次待审预览的import_id。须原样重传候选、文件和启用选项，换新request_id。"))

    def candidate_review(self, proposals: dict[str, str]) -> list:
        """生成候选预览和确认时使用的来源与转换选项。

        :param proposals: 组件编号到候选表达式的映射
        :return: 默认模式下与历史预览兼容的比对字段
        """
        review = [self.file_id, self.enabled_only, proposals]
        if self.csv_special_values:
            review.append(self.csv_special_values)
        return review


class GetImport(Input):
    import_id: str = Field(min_length=1, max_length=128, description="start_script_import 返回的导入记录ID，可用于轮询进度和查询转换结果。")
    category: Literal["mapped", "config_needed", "changed", "unsupported"] | None = Field(
        None,
        description="按已映射、待配置、行为变化或不支持筛选转换条目，省略时查询全部类别。",
    )
    cursor: str = Field(default="0", pattern=r"^\d{1,8}$", description="筛选后的起始偏移，翻页时原样传入上次返回的 next_cursor。")
    limit: int = Field(default=50, ge=1, le=200, description="每页最多返回的转换条目数。")
