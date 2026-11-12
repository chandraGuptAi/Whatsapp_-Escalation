from __future__ import annotations

from functools import lru_cache
from pathlib import Path

KEY = "quick_report"
PROMPT_VERSION = "quick-v2"


@lru_cache
def system_prompt() -> str:
    return (Path(__file__).parents[2] / "core" / "analysis" / "prompts" / "quick-report.md").read_text(encoding="utf-8")
