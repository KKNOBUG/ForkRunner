"""Git分支与应用收藏表"""

from tortoise import fields
from applications.base.services.scaffold import ScaffoldModel
from ._fields import _GitNameField
from .git_branch_model import GitBranchModel


class GitBranchFavoriteModel(ScaffoldModel):
    """用户收藏的应用编号或分支，二者必须且只能提供一个"""

    # 数据库保存 user_id / branch_id；related_name 提供反向查询，不增加额外列。
    user = fields.ForeignKeyField(
        "models.User", related_name="git_branch_favorites", on_delete=fields.RESTRICT, description="收藏人ID",
    )
    branch = fields.ForeignKeyField(
        "models.GitBranchModel", related_name="favorites", on_delete=fields.RESTRICT, null=True,
        description="被收藏分支ID",
    )
    app_code = _GitNameField(max_length=255, null=True, description="被收藏的一级应用编号")
    created_time = fields.DatetimeField(auto_now_add=True, description="收藏时间")

    async def save(self, *args, **kwargs) -> None:
        """
        保存前校验收藏目标必须是应用或分支之一
        :param args: 传给 Tortoise 保存方法的位置参数
        :param kwargs: 传给 Tortoise 保存方法的关键字参数
        :raises ValueError: 两个目标都为空、都填写或应用编号为空字符串
        """
        if (self.branch_id is None) == (self.app_code is None) or self.app_code == "":
            raise ValueError("应用编号和分支ID必须且只能提供一个")
        await super().save(*args, **kwargs)

    class Meta:
        """同一用户不能重复收藏同一个应用或分支"""

        table = "tbx_git_branch_favorite"
        table_description = "脚本执行-Git分支收藏表"
        unique_together = (("user", "branch"), ("user", "app_code"))


# 先注册收藏表引用的分支模型
__models__ = (GitBranchModel, GitBranchFavoriteModel)
