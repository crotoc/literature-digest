"""features/ai_chat。详见 contract.py。"""

from features.ai_chat.contract import (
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
