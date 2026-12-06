"""features/ai_chat 的对外表面。外部只许 import 这里的东西。"""

from features.ai_chat.service import (
    DEFAULT_HISTORY_TURNS,
    DEFAULT_RETRIEVAL_LIMIT,
    NO_CONTEXT_MESSAGE,
    NO_HITS_MESSAGE,
    AiChatError,
    ThreadSummary,
    ask,
    summarize_thread,
)

__all__ = [
    "DEFAULT_HISTORY_TURNS",
    "DEFAULT_RETRIEVAL_LIMIT",
    "NO_CONTEXT_MESSAGE",
    "NO_HITS_MESSAGE",
    "AiChatError",
    "ThreadSummary",
    "ask",
    "summarize_thread",
]
