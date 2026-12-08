"""Google Fact Check Tools (ClaimReview search) through the Worker's `POST /factcheck`: free, no Tavily credit.

Each claim × review pair becomes a text-less fact-check source carrying one ClaimReview. It goes through the
same matching (cosine + NLI between `claimReviewed` and the user's claim) and the same PT rating table as the
JSON-LD read from downloaded pages (spike 13), so a review of a *neighbouring* hoax does not vote.
"""
from __future__ import annotations

from urllib.parse import urlsplit

import netcache
import textutil as tu


def query_for(claim: str) -> str:
    return claim.strip().rstrip(".!?…").strip()


def to_articles(results: list[dict]) -> list[dict]:
    """Worker results (already normalized: https URL, claim, rating, publisher, dates) -> harness articles."""
    out, seen = [], set()
    for r in results:
        url = r.get("url") or ""
        key = tu.canonical_url(url) if url else ""
        if not url.startswith("https://") or not r.get("claim") or not r.get("rating") or key in seen:
            continue
        seen.add(key)
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        date = r.get("review_date") or r.get("claim_date")
        out.append({"url": url, "final_url": url, "title": r.get("title") or "", "text": "",
                    "published": tu.parse_date(date), "provenance": "claimReview", "partial": False,
                    "canonical": url, "original": None, "domain": host, "kind": "factCheck",
                    "claim_reviews": [{"claim_reviewed": r["claim"], "rating": r["rating"], "value": None,
                                       "best": None, "worst": None, "date": date}]})
    return out


def collect(ctx: dict) -> list[dict]:
    """Network only when the cache misses (and never with HARNESS_OFFLINE=1, which raises OfflineMiss)."""
    res = netcache.factcheck(query_for(ctx["text"]))
    if res.get("status") != 200 or not res.get("json"):
        return []
    return to_articles(res["json"].get("results") or [])
