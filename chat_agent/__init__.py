"""A minimal DeepSeek chatbot with session memory."""

import logging

# Library convention: keep a NullHandler so a missing configuration never
# reaches Python's last-resort stderr handler.
logging.getLogger(__name__).addHandler(logging.NullHandler())
