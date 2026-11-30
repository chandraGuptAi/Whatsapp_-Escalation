"""AI chat: questions and reports over the WhatsApp escalation data, with sensitive-data warnings,
Excel/PDF/Word downloads and a billed token ledger (app.ai_calls)."""
from app.core.modules import Module

from . import api

MODULE = Module(key="ai_chat", name="AI chat", router=api.router)
