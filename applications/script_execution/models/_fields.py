"""Git名称字段：数据库按大小写区分分支名、应用编号和脚本名"""

from tortoise import fields


class _GitNameField(fields.CharField):
    """区分大小写的字符串字段，用于分支名、应用编号和脚本名"""

    class _db_mysql:
        """记录MySQL建表时使用的列类型"""

        def __init__(self, field: fields.CharField) -> None:
            """
            保存字段定义，供生成列类型时读取最大长度
            :param field: 模型声明的字符字段
            """
            self.field = field

        @property
        def SQL_TYPE(self) -> str:
            """返回区分大小写的MySQL VARCHAR列定义"""
            return f"VARCHAR({self.field.max_length}) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
