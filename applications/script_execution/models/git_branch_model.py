"""Git分支登记表"""

from tortoise import fields
from tortoise.validators import MaxValueValidator, MinValueValidator
from applications.base.services.scaffold import MaintainMixin, ScaffoldModel, TimestampMixin
from enums.base_enum_cls import StringEnum
from ._fields import _GitNameField


class GitBranchUpdateStatus(StringEnum):
    """分支最近一次刷新结果；尚未刷新时为空"""

    OK = "OK"
    FAIL = "FAIL"


class GitBranchModel(ScaffoldModel, MaintainMixin, TimestampMixin):
    """分支登记信息：Python版本、最近成功同步的提交和刷新状态"""

    branch_name = _GitNameField(max_length=255, description="Git分支名")
    python_version = fields.CharField(max_length=32, description="分支脚本使用的Python版本")
    head_sha = fields.CharField(max_length=64, null=True, description="最近一次成功拉取的远端分支HEAD")
    last_update_time = fields.DatetimeField(null=True, description="最近一次拉取时间")
    update_status = fields.CharEnumField(GitBranchUpdateStatus, null=True, description="最近一次拉取结果")
    # 0 表示正常，NULL 表示已删除；利用 MySQL 唯一键对 NULL 的规则，允许同名分支重新登记。
    state = fields.SmallIntField(
        default=0, null=True, validators=[MinValueValidator(0), MaxValueValidator(0)],
        description="记录状态（0 正常，NULL 已删除）",
    )

    class Meta:
        """同一分支名只能有一条正常记录"""

        table = "tbx_git_branch"
        table_description = "脚本执行-Git分支表"
        unique_together = (("branch_name", "state"),)
