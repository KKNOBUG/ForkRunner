"""Git分支扫描的请求与结果模型"""

import re
from pydantic import BaseModel, ConfigDict, Field

COMMIT_SHA_PATTERN = r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
OWNER_PATTERN = r"^(?:[0-9]{6}|CS[0-9]+)$"

APPLICATION_CODE = r"[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*"
_BRANCH_NAME = re.compile(rf"{APPLICATION_CODE}(?:-[^/\\~^:?*\[\x00-\x20\x7f]+)?")


def matches_import_name(branch_name: str) -> bool:
    """
    校验分支名。应用编号每段可包含英文字母和数字，段间用单个英文句点分隔
    :param branch_name: 待校验的Git分支名
    :return: 符合规则返回True，否则返回False
    """
    return (
        len(branch_name) <= 255
        and ".." not in branch_name and "@{" not in branch_name
        and not branch_name.endswith((".", ".lock"))
        and _BRANCH_NAME.fullmatch(branch_name) is not None
    )


class GitScanRequest(BaseModel):
    """扫描分支请求：只传分支名，仓库地址由服务端配置决定"""

    model_config = ConfigDict(extra="forbid")

    branch_name: str = Field(..., min_length=1, max_length=255, description="应用编号或应用编号-业务名")


class GitScriptEntry(BaseModel):
    """扫描到的一条脚本，所属人取脚本所在目录名"""

    script_name: str
    owner_user: str
    script_path: str


class GitScanResult(BaseModel):
    """一次 Git 提交的脚本清单和依赖文件路径"""

    branch_name: str
    commit_sha: str
    requirements_path: str
    scripts: list[GitScriptEntry]


class GitBranchEntry(BaseModel):
    """远端分支名称、提交号和名称是否可导入"""

    branch_name: str
    commit_sha: str
    matches_import_name: bool
