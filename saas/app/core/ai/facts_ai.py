"""Batch message classification with a cheap Gemini model, run once per message as it is saved.

The model only labels: who is speaking (staff or seller voice), the intent, the taxonomy category
and the priority. It never supplies AWBs or statuses; those come from code rules. Answers outside the
allowed values are rejected in code.
"""

from __future__ import annotations

import json
import time

import httpx

from app.shared.logistics import taxonomy

VOICES = ["staff", "seller", "unclear"]
INTENTS = ["new_issue", "follow_up", "status_update", "action_taken", "info_request", "resolution_claim",
           "receipt_confirmation", "acknowledgement", "other"]
PRIORITIES = ["normal", "high", "critical"]

INSTRUCTIONS = f"""You label WhatsApp messages from Bigship seller-support groups. Bigship is a logistics
company. Each group has sellers (Bigship's customers, who ship parcels) and Bigship staff (KAM / support,
who answer). Messages are in English, Hindi or Hinglish.

For every input item return one output item with the same "i":
- voice: "staff" if it reads like Bigship support answering or acting (status updates, "arranging",
  "will check", "noted, escalated", asking the seller for details, tagging colleagues); "seller" if it reads
  like a customer raising, chasing or confirming a problem; "unclear" if you cannot tell. The sender's name
  can help (staff names often contain BIGSHIP, KAM or a team name) but is not proof.
- intent: new_issue (first report of a problem), follow_up (chasing an earlier issue), status_update
  (reports a shipment state), action_taken (staff did or will do something), info_request (asks for
  details), resolution_claim (says it is solved/delivered/picked), receipt_confirmation (seller confirms the
  customer received it / issue resolved), acknowledgement (ok/thanks/noted), other.
- category and subcategory: exactly one pair from this list, copied exactly, or category "Uncategorized"
  with an empty subcategory if none fits or the message raises no issue:
{taxonomy.prompt_list()}
- priority: "critical" for legal threats, fraud, police, very high value or repeated severe complaints;
  "high" for urgent / ASAP / angry chasing; otherwise "normal".
Judge only from the text given. Do not explain."""

SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "i": {"type": "INTEGER"},
            "voice": {"type": "STRING", "enum": VOICES},
            "intent": {"type": "STRING", "enum": INTENTS},
            "category": {"type": "STRING"},
            "subcategory": {"type": "STRING"},
            "priority": {"type": "STRING", "enum": PRIORITIES},
        },
        "required": ["i", "voice", "intent", "category", "priority"],
    },
}


def classify_batch(items: list[dict], settings, client: httpx.Client | None = None) -> tuple[dict[int, dict], dict]:
    """items: [{i, group, sender, reply_to, text}] -> ({i: labels}, usage). Raises on transport errors."""
    if not settings.gemini_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    started = time.monotonic()
    body = {
        "contents": [{"role": "user", "parts": [{"text": INSTRUCTIONS + "\n\nINPUT:\n" + json.dumps(items, ensure_ascii=False)}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "responseSchema": SCHEMA},
    }
    http = client or httpx.Client(timeout=120, trust_env=False)
    try:
        response = http.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{settings.facts_ai_model}:generateContent",
            headers={"x-goog-api-key": settings.gemini_key}, json=body,
        )
        response.raise_for_status()
        data = response.json()
    finally:
        if client is None:
            http.close()
    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    usage = data.get("usageMetadata", {})
    results = {}
    for row in json.loads(text):
        if not isinstance(row, dict) or not isinstance(row.get("i"), int):
            continue
        category, subcategory = taxonomy.normalize(row.get("category"), row.get("subcategory"))
        results[row["i"]] = dict(
            voice=row.get("voice") if row.get("voice") in VOICES else "unclear",
            intent=row.get("intent") if row.get("intent") in INTENTS else "other",
            category=category, subcategory=subcategory,
            priority=row.get("priority") if row.get("priority") in PRIORITIES else "normal",
        )
    return results, dict(input_tokens=usage.get("promptTokenCount", 0), output_tokens=usage.get("candidatesTokenCount", 0),
                         latency_ms=round((time.monotonic() - started) * 1000, 1))
