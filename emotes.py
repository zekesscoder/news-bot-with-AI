import re

_EMO_RE = re.compile(r"\[emo:([a-z]+)\]")

#123
def extract_emote(answer: str, default: str = "happy"):
    match = _EMO_RE.search(answer or "")
    name = match.group(1) if match else default
    clean = _EMO_RE.sub("", answer or "").strip()
    return clean, name
