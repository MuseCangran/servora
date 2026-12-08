"""Compatibility bridge for inherited EchoMind callers.

Servora's live path uses StateStore.events for history, StateStore RunState for
current task facts, and MemoryService for source-validated long-term preferences.
Legacy Redis/Chroma summaries are NEVER imported as current identity or approvals.
"""
from memory.legacy_conversation_memory import MemoryManager, MemoryContext, Message, MsgRole, chromadb, redis, AsyncAnthropic
from servora.memory.service import MemoryService

__all__ = ["MemoryManager", "MemoryContext", "Message", "MsgRole", "MemoryService"]
