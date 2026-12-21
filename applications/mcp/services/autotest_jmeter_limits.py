"""统一JMX解析、附件传输和独立解析进程的字节上限。"""

JMX_MAX_BYTES = 8 * 1024 * 1024
# 8 MiB主件编码后约10.67 MiB，另需容纳JSON清单和候选说明。
JMX_MESSAGE_BYTES = 13 * 1024 * 1024
