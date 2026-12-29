import json
import logging
import re

log = logging.getLogger(__name__)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().replace("ё", "е")).strip()


def load_triggers(path: str = "triggers.json"):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, OSError) as exc:
        log.error("triggers.json не читается: %s", exc)
        return []
    triggers = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        patterns = [_norm(p) for p in item.get("patterns", []) if isinstance(p, str) and p.strip()]
        replies = [r for r in item.get("replies", []) if isinstance(r, str) and r.strip()]
        if patterns and replies:
            triggers.append({"patterns": patterns, "replies": replies})
    return triggers


def match_trigger(triggers, text: str):
    norm = _norm(text)
    if not norm:
        return None
    for i, t in enumerate(triggers):
        for pattern in t["patterns"]:
            words = _norm(pattern).split()
            if words and all(w in norm for w in words):
                return i
    return None