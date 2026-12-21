"""通过平台统一的配置实例读取MCP配置。"""

from pathlib import Path
from typing import List, Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings


class MCPSettings(BaseSettings):
    """声明MCP网关及持久化配置。"""

    # MCP门面与平台后端共享按账号隔离的草稿和操作回执。
    MCP_STATE_PATH: str = str(Path(__file__).resolve().parents[2] / "output" / "mcp" / "state.sqlite3")
    MCP_STORE_BACKEND: Literal["sqlite", "mysql"] = "sqlite"
    MCP_PLATFORM_URL: str = ""
    MCP_PUBLIC_URL: str = ""
    MCP_PLATFORM_TOKEN: SecretStr = SecretStr("")
    MCP_OAUTH_REDIRECT_URIS: List[str] = []
