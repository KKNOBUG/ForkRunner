"""由本机部署管理员签发、查看和撤销MCP集成令牌。"""

import argparse
import asyncio
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from applications.autotest.mcp.errors import ToolError
from applications.autotest.mcp.integration_token import TOKEN_KIND, issue_token, revoke_token
from applications.autotest.mcp.mysql_store import gateway_database
from applications.autotest.mcp.oauth import SCOPES
from applications.autotest.mcp.store import user_store
from configure import PROJECT_CONFIG


async def manage(args: argparse.Namespace) -> None:
    """在网关状态库管理长期凭证并将新密钥写入独占文件。

    :param args: 已解析的操作参数
    :return: 无
    :raises ToolError: 账号或权限无效
    :raises OSError: 密钥文件无法安全创建
    """
    async with gateway_database(load_users=args.command == "create"):
        if args.command == "list":
            for row in await user_store(0).list(TOKEN_KIND):
                print(row["id"], row["name"], row["owner"], row["resource"], ",".join(row["scopes"]))
            return
        if args.command == "revoke":
            if not await revoke_token(args.id):
                raise SystemExit("撤销失败, 未找到有效的集成令牌")
            print("已撤销集成令牌", args.id)
            return
        scopes = SCOPES if args.all_scopes else set(args.scope)
        if not args.origin:
            raise SystemExit("签发失败, 请使用 --origin 指定网关根地址")
        # 文件不可覆盖且只有当前系统用户可读写，明文不经终端输出。
        key, token = await issue_token(args.owner, args.name, args.origin, scopes)
        try:
            with os.fdopen(os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                output.write(token)
        except OSError:
            await revoke_token(key)
            raise
        print("已签发集成令牌，撤销标识为", key)


def main() -> None:
    """解析管理员令牌命令。

    :return: 无
    """
    parser = argparse.ArgumentParser(description="管理独立于个人登录的 MCP 集成令牌")
    actions = parser.add_subparsers(dest="command", required=True)
    create = actions.add_parser("create")
    create.add_argument("--owner", type=int, required=True, help="已启用的平台用户 ID")
    create.add_argument("--name", required=True, help="集成名称")
    create.add_argument("--origin", default=PROJECT_CONFIG.MCP_PUBLIC_URL, help="MCP 网关根地址，不含 /mcp")
    create.add_argument("--out", type=Path, required=True, help="保存令牌的新文件")
    permissions = create.add_mutually_exclusive_group(required=True)
    permissions.add_argument("--scope", choices=sorted(SCOPES), action="append")
    permissions.add_argument("--all-scopes", action="store_true")
    actions.add_parser("list")
    actions.add_parser("revoke").add_argument("id", help="list 输出的撤销标识")
    try:
        asyncio.run(manage(parser.parse_args()))
    except FileExistsError:
        sys.exit("签发失败, 输出文件已存在，请指定新文件")
    except ToolError as exc:
        sys.exit(exc.message)


if __name__ == "__main__":
    main()
