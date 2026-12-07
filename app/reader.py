"""What a picker's words mean — read by the model, never by a pattern.

The model gets the pick list, what the bot just asked, the words the bot has been taught (data/learning/slang.json,
"word" -> {"meaning": ...}), and his message. It answers JSON: short (which line, how many missing or picked),
done, or unclear. No model, or it fails: None, and nothing is guessed.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Protocol

import httpx

from .config import Settings

log = logging.getLogger("reader")

SYSTEM = """You are reading one WhatsApp message from a warehouse picker at Cartrends (an auto-parts distributor in India). The bot sent him a pick list and he pressed "Short" or is writing about it. He writes Hindi, English or Hinglish, short and misspelt.

Decide what he means:
- "short": some part is missing. Say which line (its number in the list, or its part number) and either how many pieces are MISSING ("short_by") or how many he actually picked ("picked"). A part number may be in his words, or only a line number. If he does not say how many, leave both null.
- "done": he says everything is picked in full.
- "unclear": neither. Then write "say": one short Hinglish line asking what he means.

JSON only: {"intent":"short"|"done"|"unclear","items":[{"line":<number or null>,"part_no":"<as he wrote or null>","short_by":<number or null>,"picked":<number or null>}],"say":"<only when unclear>"}"""


class Reader(Protocol):
    async def read(self, job: dict, text: str) -> dict | None: ...


class Learning:
    """The words the bot has been taught, kept as plain JSON a person can read and edit."""

    def __init__(self, data_dir: Path):
        self.file = Path(data_dir) / "learning" / "slang.json"

    def words(self) -> dict[str, dict]:
        try:
            return json.loads(self.file.read_text(encoding="utf-8")) or {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def teach(self, term: str, meaning: str) -> None:
        w = self.words()
        w[term.lower().strip()] = {"meaning": meaning.strip()}
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(w, ensure_ascii=False, indent=1), encoding="utf-8")

    def block(self, text: str) -> str:
        said = set(re.findall(r"[a-z0-9]+", text.lower()))
        hits = [(k, v.get("meaning", "")) for k, v in self.words().items() if set(re.findall(r"[a-z0-9]+", k)) <= said and k]
        return ("[Learned words that may be in this message: " + "; ".join(f'"{k}" = {m}' for k, m in hits) + "]") if hits else ""


def build_prompt(job: dict, text: str, learned: str) -> str:
    lines = "\n".join(f"{i + 1}. {l['part_no']} — {l['name']} — {l['qty']} pc" for i, l in enumerate(job["lines"]))
    need = (job.get("partial") or {}).get("need")
    asked = next((l for l in job["lines"] if str(l["line_id"]) == str(need)), None) if need is not None else None
    parts = [learned or None, f"Pick list for SO {job['so']}:\n{lines}",
             f"The bot just asked him how many pieces of {asked['part_no']} are missing." if asked else "The bot asked him which part is short and how many pieces.",
             f"His message:\n{text[:400]}"]
    return "\n\n".join(p for p in parts if p)


def parse_answer(raw: Any) -> dict | None:
    out = raw
    if isinstance(raw, str):
        m = re.search(r"\{.*\}", raw, re.S)
        out = json.loads(m.group(0)) if m else None
    if not isinstance(out, dict):
        return None
    intent = str(out.get("intent") or "").lower()
    if intent not in {"short", "done", "unclear"}:
        return None
    items = out.get("items") if isinstance(out.get("items"), list) else []
    return {"intent": intent, "items": [i for i in items if isinstance(i, dict)], "say": str(out["say"])[:200] if out.get("say") else None}


class GeminiReader:
    def __init__(self, settings: Settings, learning: Learning, client: httpx.AsyncClient | None = None):
        self.s = settings
        self.learning = learning
        self._client = client

    async def read(self, job: dict, text: str) -> dict | None:
        if not self.s.gemini_api_key:
            return None
        user = build_prompt(job, text, self.learning.block(text))
        try:
            client = self._client or httpx.AsyncClient(timeout=12)
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{self.s.gemini_model}:generateContent",
                headers={"x-goog-api-key": self.s.gemini_api_key, "Content-Type": "application/json"},
                json={"systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": [{"role": "user", "parts": [{"text": user}]}],
                      "generationConfig": {"responseMimeType": "application/json", "temperature": 0}})
            if self._client is None:
                await client.aclose()
            r.raise_for_status()
            txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            ans = parse_answer(txt)
            log.info('"%s" -> %s', text[:40], ans and ans["intent"])
            return ans
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            log.warning('could not read "%s": %s', text[:40], e.__class__.__name__)
            return None
