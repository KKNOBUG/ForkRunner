from pydantic import BaseModel, Field

from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateList


class JmeterPreviewNode(BaseModel):
    node_ref: str = Field(description="本次预览中的节点标识")
    source_path: str = Field(description="组件在原测试计划中的位置")
    step_no: int = Field(description="节点在当前脚本中的步骤序号")


class JmeterPreviewScript(AutoTestStepTreeUpdateList):
    source_path: str = Field(description="原线程组路径")
    node_refs: list[JmeterPreviewNode] = Field(description="原组件与生成步骤的对应关系")


class JmeterImportIssue(BaseModel):
    code: str = Field(description="转换提示代码")
    message: str = Field(description="处理结果与需要用户确认的差异")
    source_path: str
    node_ref: str
    affected_step_refs: list[str]
    must_skip: bool = Field(description="转换器是否将受影响的步骤设为跳过")


class JmeterPreviewSummary(BaseModel):
    thread_groups: int
    http_requests: int
    tcp_requests: int = 0
    generated_steps: int
    skipped_steps: int
    disabled_nodes: int
    unsupported_components: int


class JmeterPreviewData(BaseModel):
    scripts: list[JmeterPreviewScript]
    issues: list[JmeterImportIssue]
    summary: JmeterPreviewSummary


class JmeterPreviewResponse(BaseModel):
    code: str
    status: str
    message: str
    data: JmeterPreviewData | None = None
    total: int | None = None
