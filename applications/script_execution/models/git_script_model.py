"""Git脚本表"""

from tortoise import fields
from tortoise.validators import MaxValueValidator, MinValueValidator
from applications.base.services.scaffold import MaintainMixin, ScaffoldModel, TimestampMixin, UpperCharField
from ._fields import _GitNameField
from .git_branch_model import GitBranchModel


class GitScriptModel(ScaffoldModel, MaintainMixin, TimestampMixin):
    """按分支、所属人和文件名标识脚本，分别记录Git同步状态和用户手动隐藏状态。"""

    branch = fields.ForeignKeyField(
        "models.GitBranchModel", related_name="scripts", on_delete=fields.RESTRICT, description="所属分支ID",
    )
    script_name = _GitNameField(max_length=255, description="Git中的Python文件名")
    owner_user = UpperCharField(max_length=16, db_index=True, description="脚本所属人账号")
    script_tags = fields.JSONField(null=True, description="脚本所属标签")
    last_variables = fields.JSONField(null=True, description="最近一次提交的脚本变量")
    is_hidden = fields.BooleanField(default=False, description="是否手动删除并隐藏")
    state = fields.SmallIntField(
        default=0, null=True, validators=[MinValueValidator(0), MaxValueValidator(0)],
        description="记录状态（0 正常，NULL 已删除）",
    )

    class Meta:
        """同一分支内按所属人和脚本名区分；删除后保留软删除记录"""

        table = "tbx_git_script"
        table_description = "脚本执行-Git脚本配置表"
        unique_together = (("branch", "owner_user", "script_name", "state"),)


# 先注册分支模型，保证建表时外键可解析
__models__ = (GitBranchModel, GitScriptModel)
