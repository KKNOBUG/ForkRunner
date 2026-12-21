"""在单次HTTP交换中保留响应元数据。"""

from httpx import Response


class ResponseHeaders(dict):
    """通过字典属性携带状态码和原始重复头，映射内容仍为平台响应头。"""

    def __init__(self, values: dict, raw: list[tuple[bytes, bytes]], status_code: int | None = None) -> None:
        """保留当前响应的头部和状态码。

        :param values: 平台原有响应头
        :param raw: 未合并解码的有序响应头
        :param status_code: HTTP响应状态码
        :return: 无
        """
        super().__init__(values)
        self.raw = raw
        self.status_code = status_code

    @classmethod
    def from_response(cls, response: Response, values: dict | None = None) -> "ResponseHeaders":
        """为调试和执行构建仅供提取与断言使用的响应头。

        :param response: 实际HTTP响应
        :param values: 引擎已经解码的响应头，调试时沿用原始映射
        :return: 当前响应的头部及元数据
        """
        return cls(dict(response.headers) if values is None else values, response.headers.raw, response.status_code)
