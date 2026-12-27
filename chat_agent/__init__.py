"""带会话记忆的轻量级 DeepSeek 聊天机器人。"""

import logging

# 遵循库的日志惯例，保留 NullHandler，避免未配置日志时触发
# Python 默认向标准错误输出的兜底处理器。
logging.getLogger(__name__).addHandler(logging.NullHandler())
