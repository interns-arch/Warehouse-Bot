"""Nothing of the backend reaches a person: HTTP codes, JSON, error class names, setting names and our own addresses
become plain words, or go. Every message to a picker or a manager passes through clean()."""
from __future__ import annotations

import json
import re

DOWN = "Dealer Portal abhi jawab nahi de raha"


def _json_words(blob: str) -> str | None:
    try:
        o = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(o, dict):
        return ""
    for k in ("detail", "message", "error", "msg"):
        v = o.get(k)
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return "; ".join(str((x or {}).get("msg") or (x or {}).get("message") or "") for x in v if isinstance(x, dict)).strip("; ")
    return ""


def clean(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    s = text
    s = re.sub(r"Dealer Portal (?:GET|POST|PUT|PATCH|DELETE) \S+ -> HTTP (\d{3})\s*",
               lambda m: DOWN + ". " if int(m.group(1)) >= 500 else "Dealer Portal ne mana kiya — ", s)
    s = re.sub(r"Dealer Portal login failed\s*\([^)]*\)\s*:?\s*(?:HTTP\s*\d{3})?", "Dealer Portal login nahi ho paya", s, flags=re.I)
    if re.search(r"<!DOCTYPE|<html[\s>]|<body[\s>]", s, re.I):
        s = re.split(r"<!DOCTYPE|<html[\s>]|<body[\s>]", s, maxsplit=1, flags=re.I)[0].rstrip() + " " + DOWN + "."
    s = re.sub(r"\{\"[^{}]*\}", lambda m: (w if (w := _json_words(m.group(0))) is not None else m.group(0)), s)
    s = re.sub(r"\s*\(?\bHTTP\s*\d{3}\b\)?", "", s)
    s = re.sub(r"\b(?:Traceback|[A-Z]\w*Error|[A-Z]\w*Exception)\b:?[^\n]*", "technical dikkat", s)
    s = re.sub(r"\b(?:ConnectError|ReadTimeout|ConnectTimeout|ECONNREFUSED|ETIMEDOUT)\b", "connection nahi ho paya", s)
    s = re.sub(r"\s*\(?\b(?:DEALER_PORTAL|PICKING|PICKER|WHATSAPP|GEMINI|PORTAL|DASHBOARD|HOLD)_[A-Z0-9_]+\b\)?", "", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"(?:/app|/home/\w+|[A-Z]:\\)[\w./\\-]+\.py(?::\d+)*", "", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def plain(e: object, n: int = 140) -> str:
    """An error, as words a person may see (kept on the job, shown on the dashboard)."""
    return re.sub(r"\s+", " ", clean(str(e) or e.__class__.__name__))[:n] or "technical dikkat"
