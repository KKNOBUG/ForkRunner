"""脚本标签配置和源码预览的请求与响应模型"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

_RecordId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class GitScriptTagsUpdate(BaseModel):
    """用非空的平台标签ID列表覆盖所选脚本的标签，应用由服务端确定"""

    model_config = ConfigDict(extra="forbid")
    script_ids: list[_RecordId] = Field(min_length=1)
    tag_ids: list[_RecordId] = Field(min_length=1)


class GitScriptSource(BaseModel):
    """脚本源码及其版本信息"""

    script_id: int
    script_name: str
    script_path: str
    python_version: str
    commit_sha: str
    source: str
