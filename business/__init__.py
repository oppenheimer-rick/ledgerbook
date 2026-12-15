"""Business-service integrations built on top of core.generic_loop.

Each integration is a thin extension: it supplies a system prompt, a set of
tool schemas and handlers, and then hands control to ``GenericAgentLoop``.
Nothing here re-implements the ReAct machinery.

Today's integration: a money-ledger / payment-due service
    app (CLI or HTTP)  ->  FastAPI backend  ->  local SQLite ledger  ->  notifications
"""
from . import db, service, notify, tools  # noqa: F401

__all__ = ["db", "service", "notify", "tools"]