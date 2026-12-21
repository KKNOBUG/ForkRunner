"""通过平台统一的配置实例读取MCP配置。"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings

# 平台接口和本机OAuth固定走回环地址，远程访问独立校验网关地址。
LOOPBACK = "127.0.0.1"
GATEWAY_PORT = 8520
GATEWAY_ORIGIN = f"http://{LOOPBACK}:{GATEWAY_PORT}"


class MCPSettings(BaseSettings):
    """声明本地stdio使用的平台凭据。"""

    MCP_PLATFORM_TOKEN: SecretStr = SecretStr("")
