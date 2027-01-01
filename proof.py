from ddgs import DDGS


def search(query: str, max_results: int = 5) -> list[dict]:
    results = DDGS().text(query, region="ru-ru", max_results=max_results)
    return [
        {
            "title": (r.get("title") or "").strip()[:120],
            "url": r.get("href") or "",
            "body": (r.get("body") or "").strip()[:300],
        }
        for r in results
        if r.get("href")
    ]
#123