"""第三方接口及场景导入契约。"""

from ipaddress import IPv4Address
from typing import Annotated, Literal, Self
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator

from enums import AutoTestTcpDatagramLength, AutoTestTcpEndSymbol, AutoTestTcpRadix

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Cell = str | bool | int | float | None
BodyType = Literal["none", "json", "xml", "raw", "form-data", "x-www-form-urlencoded"]


class ImportScene(BaseModel, extra="forbid"):
    """一个测试场景及其正文覆盖值。"""

    name: Name = Field(max_length=255)
    type: Literal["正", "反"]
    test_data: dict[Name, Cell] = Field(default_factory=dict)


class ImportInterface(BaseModel):
    """公共接口模板和目标应用配置。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    PASO: Name = Field(max_length=255)
    interface_name: Name = Field(max_length=251)
    tag_mode: Name = Field(max_length=64)
    tag_name: Name = Field(max_length=64)
    env_name: Name = Field(max_length=64)
    config_name: Name = Field(max_length=128)
    ip: IPv4Address
    port: int = Field(strict=True, ge=1, le=65535)
    protocol: Literal["http", "tcp"] = "http"
    body_type: BodyType | None = None
    body: dict[str, JsonValue] | str | None = None

    method: Literal["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"] | None = None
    url: Name | None = Field(None, max_length=2048)
    headers: dict[Name, str] = Field(default_factory=dict)
    get_param: dict[str, str] = Field(default_factory=dict, description="预留查询参数，仅接收")

    tcp_encoding: Name = Field("utf-8", max_length=32)
    tcp_radix: AutoTestTcpRadix = AutoTestTcpRadix.NONE
    tcp_radix_length: int | None = Field(None, strict=True, ge=2, le=10)
    tcp_datagram_length: AutoTestTcpDatagramLength = AutoTestTcpDatagramLength.EXCLUDE
    tcp_request_end_symbol: AutoTestTcpEndSymbol = AutoTestTcpEndSymbol.NONE
    tcp_response_end_symbol: str = Field("无", max_length=64)

    @field_validator("PASO", mode="before")
    @classmethod
    def normalize_mark(cls, value: object) -> object:
        """去除应用标识中的空白并统一大小写。

        :param value: 第三方应用标识
        :return: 平台应用标识
        """
        return "".join(value.split()).upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_request(self) -> Self:
        """按协议校验请求并补齐HTTP正文类型。

        :return: 规范化的接口模板
        :raises ValueError: 协议或正文不匹配
        """
        if self.protocol == "http":
            self._validate_http()
            self.body_type = self.body_type or ("json" if self.body is not None else "none")
        else:
            self._validate_tcp()
        if self.body_type == "none":
            if self.body is not None:
                raise ValueError("none 不允许携带 body")
        elif self.body_type in ("xml", "raw"):
            if not isinstance(self.body, str):
                raise ValueError("XML 和 raw 的 body 必须是字符串")
            if self.body_type == "xml":
                try:
                    ElementTree.fromstring(self.body)
                except ElementTree.ParseError as exc:
                    raise ValueError("body 不是有效的 XML") from exc
        elif not isinstance(self.body, dict):
            raise ValueError("JSON 和表单的 body 必须是对象")
        elif self.body_type != "json" and any(not isinstance(v, str) for v in self.body.values()):
            raise ValueError("表单只支持文本字段")
        return self

    def _validate_http(self) -> None:
        """校验HTTP专用字段。

        :return: 无返回值
        :raises ValueError: 请求方式或路径无效
        单次调用，仅用于主干解耦，无复用意图
        """
        if any(key.startswith("tcp_") for key in self.model_fields_set):
            raise ValueError("HTTP 不支持 TCP 专用字段")
        if not self.method:
            raise ValueError("HTTP 必须指定 method")
        if not self.url or not self.url.startswith("/") or self.url.startswith("//") or any(
            char in self.url for char in ("?", "#", "\\", "\r", "\n")
        ):
            raise ValueError("url 须为以单个 / 开头且不含查询串和片段的相对路径")
        if self.method in ("GET", "HEAD") and (self.body is not None or self.body_type not in (None, "none")):
            raise ValueError("GET 和 HEAD 不支持请求正文")

    def _validate_tcp(self) -> None:
        """校验TCP正文类型与分帧参数。

        :return: 无返回值
        :raises ValueError: 协议字段冲突或长度位缺失
        单次调用，仅用于主干解耦，无复用意图
        """
        if self.model_fields_set.intersection({"method", "url", "headers", "get_param"}):
            raise ValueError("TCP 不支持 HTTP 专用字段")
        if self.body_type not in ("json", "xml", "raw"):
            raise ValueError("TCP 的 body_type 必须为 json、xml 或 raw")
        if self.tcp_radix != AutoTestTcpRadix.NONE:
            if self.tcp_radix_length is None:
                raise ValueError("使用长度头时必须填写 tcp_radix_length")
            if self.tcp_request_end_symbol != AutoTestTcpEndSymbol.NONE or self.tcp_response_end_symbol not in ("", "无"):
                raise ValueError("TCP 长度头和结束符不能同时使用")
        elif self.tcp_radix_length is not None:
            raise ValueError("使用 tcp_radix_length 时必须指定报文进制")


class IntegrationImport(BaseModel, extra="forbid"):
    """一次导入一个接口及其场景。"""

    created_user: Annotated[Name, StringConstraints(to_upper=True)] = Field(
        max_length=16, description="公共接口和脚本归属人工号，新建记录的创建人由白名单令牌确定"
    )
    interface: ImportInterface
    cases: list[ImportScene] = Field(min_length=1)


class ImportReceipt(BaseModel):
    """整批导入回执。"""

    code: Literal["000000", "999999"]
    message: str
    interface_count: int = 0
    script_count: int = 0
    positive_case_count: int = 0
    negative_case_count: int = 0
