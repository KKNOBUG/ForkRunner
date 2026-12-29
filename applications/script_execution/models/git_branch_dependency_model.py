"""Git分支依赖表"""

from tortoise import fields
from applications.base.services.scaffold import ScaffoldModel
from .git_branch_model import GitBranchModel


class GitBranchDependencyModel(ScaffoldModel):
    """分支虚拟环境中已安装的依赖包及实际版本"""

    branch = fields.ForeignKeyField(
        "models.GitBranchModel",
        related_name="dependencies",
        on_delete=fields.RESTRICT,
        description="所属分支ID",
    )
    package_name = fields.CharField(max_length=255, description="规范化后的依赖包名")
    installed_version = fields.CharField(max_length=128, description="实际安装的依赖版本")
    created_time = fields.DatetimeField(auto_now_add=True, description="依赖记录写入时间")

    class Meta:
        """同一分支内包名唯一"""

        table = "tbx_git_branch_dependency"
        table_description = "脚本执行-Git分支依赖表"
        unique_together = (("branch", "package_name"),)


# 先注册分支表，确保Aerich建表时能找到被引用的模型
__models__ = (GitBranchModel, GitBranchDependencyModel)
