"""Git分支刷新记录表"""

from tortoise import fields
from applications.base.services.scaffold import ScaffoldModel, UpperCharField
from enums.base_enum_cls import StringEnum
from .git_branch_model import GitBranchModel


class GitBranchUpdateResult(StringEnum):
    """分支刷新结果枚举"""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class GitBranchUpdateModel(ScaffoldModel):
    """记录一次分支刷新的前后提交、结果、失败原因和操作人"""

    branch = fields.ForeignKeyField(
        "models.GitBranchModel", related_name="update_records", on_delete=fields.RESTRICT, description="分支ID",
    )
    old_sha = fields.CharField(max_length=64, null=True, description="拉取前分支表中的HEAD")
    new_sha = fields.CharField(max_length=64, null=True, description="本次拉取获得的远端HEAD")
    result = fields.CharEnumField(GitBranchUpdateResult, description="本次拉取结果")
    message = fields.CharField(max_length=512, null=True, description="拉取失败原因摘要")
    updated_user = UpperCharField(max_length=16, null=True, description="本次拉取的操作人账号")
    created_time = fields.DatetimeField(auto_now_add=True, description="更新记录写入时间")

    class Meta:
        """按分支和刷新时间建立查询索引"""

        table = "tbx_git_branch_update"
        table_description = "脚本执行-Git分支更新记录表"
        indexes = (("branch", "created_time"),)


# 先注册分支模型，保证建表时外键可解析
__models__ = (GitBranchModel, GitBranchUpdateModel)
