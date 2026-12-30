"""十一agent，支持连续会话、分支执行与证据验收的本地助手。"""

import logging

__version__ = "6.0.0"

# 遵循库的日志惯例，保留 NullHandler，避免未配置日志时触发
# Python 默认向标准错误输出的兜底处理器。
logging.getLogger(__name__).addHandler(logging.NullHandler())
