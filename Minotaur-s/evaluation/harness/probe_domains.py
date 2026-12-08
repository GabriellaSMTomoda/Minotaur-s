"""Checks whether candidate domains can be read by the app's static extractor before they enter the
allowlist (no Tavily credits: listing pages/feeds and articles are downloaded like `ArticleExtractor`).

Usage: `.venv/bin/python probe_domains.py [N]` → artifacts/harness/probe-domains.md
A domain qualifies when most sampled articles give full text (not partial, not snippet) with a date.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

import netcache
import pipeline as p

CANDIDATES = {
    # fact-checkers (hoaxes, internet rumours, celebrity death hoaxes)
    "boatos.org": ["https://www.boatos.org/feed", "https://www.boatos.org/"],
    "e-farsas.com": ["https://www.e-farsas.com/feed", "https://www.e-farsas.com/"],
    "checamos.afp.com": ["https://checamos.afp.com/list", "https://checamos.afp.com/"],  # 403 to the app UA
    "projetocomprova.com.br": ["https://projetocomprova.com.br/feed/", "https://projetocomprova.com.br/"],
    "noticias.uol.com.br": ["https://noticias.uol.com.br/confere/"],  # 403 to the app UA
    # entertainment / celebrities
    "gshow.globo.com": ["https://gshow.globo.com/"],
    "revistaquem.globo.com": ["https://revistaquem.globo.com/"],
    "extra.globo.com": ["https://extra.globo.com/famosos/"],
    "caras.com.br": ["https://caras.com.br/"],
    "contigo.com.br": ["https://contigo.com.br/"],
    "ofuxico.com.br": ["https://www.ofuxico.com.br/"],
}


def article_links(domain: str, listing: str, n: int) -> list[str]:
    page = netcache.html(listing)
    if not page.get("html"):
        return []
    html = page["html"]
    if "<rss" in html[:500] or "<feed" in html[:500]:
        soup = BeautifulSoup(html, "xml")
        links = [l.get_text(strip=True) or l.get("href", "") for l in soup.find_all("link")]
    else:
        soup = BeautifulSoup(html, "lxml")
        links = [urljoin(page["final_url"], a["href"]) for a in soup.find_all("a", href=True)]
    out = []
    for url in links:
        parts = urlsplit(url)
        host = (parts.hostname or "").removeprefix("www.")
        if parts.scheme != "https" or not (host == domain or host.endswith("." + domain)):
            continue
        path = parts.path.rstrip("/")
        if path.count("/") < 1 or len(path) < 25 or re.search(r"/(tag|categoria|category|autor|author|page)/", path):
            continue
        clean = f"https://{parts.hostname}{parts.path}"
        if clean not in out:
            out.append(clean)
    return out[:n]


def claim_review(html: str) -> dict | None:
    soup = BeautifulSoup(html, "lxml")
    found = []

    def visit(obj):
        if isinstance(obj, list):
            for x in obj:
                visit(x)
        elif isinstance(obj, dict):
            types = obj.get("@type")
            if "ClaimReview" in (types if isinstance(types, list) else [types]):
                found.append(obj)
            for v in obj.values():
                if isinstance(v, (list, dict)):
                    visit(v)
    for s in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            visit(json.loads(s.string or ""))
        except (ValueError, TypeError):
            pass
    if not found:
        return None
    rating = found[0].get("reviewRating") or {}
    return {"claimReviewed": str(found[0].get("claimReviewed", ""))[:80],
            "rating": rating.get("alternateName") if isinstance(rating, dict) else None}


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    p.ALLOWLIST.extend(d for d in CANDIDATES if d not in p.ALLOWLIST)  # this process only
    lines = ["# Sondagem de domínios candidatos (extração estática, sem Tavily)", "",
             "| domínio | amostra | texto completo | com data | ClaimReview | mediana caracteres | observação |",
             "|---|---:|---:|---:|---:|---:|---|"]
    for domain, listings in CANDIDATES.items():
        urls = []
        for listing in listings:
            urls += [u for u in article_links(domain, listing, n) if u not in urls]
        urls = urls[:n]
        full = dated = reviews = 0
        sizes, notes = [], []
        for url in urls:
            art = p.extract({"url": url, "title": "", "content": ""})
            page = netcache.html(url)
            if page.get("html") and claim_review(page["html"]):
                reviews += 1
                if len(notes) < 1:
                    notes.append(json.dumps(claim_review(page["html"]), ensure_ascii=False))
            if not art:
                notes.append(f"falhou {page.get('status')} {page.get('error') or ''}".strip())
                continue
            full += not art["partial"]
            dated += art["published"] is not None
            sizes.append(len(art["text"]))
        med = sorted(sizes)[len(sizes) // 2] if sizes else 0
        lines.append(f"| {domain} | {len(urls)} | {full} | {dated} | {reviews} | {med} | {'; '.join(notes)[:160]} |")
        print(lines[-1])
    out = Path(__file__).resolve().parents[1] / "artifacts" / "harness" / "probe-domains.md"
    out.write_text("\n".join(lines) + "\n")
    print("->", out)


if __name__ == "__main__":
    main()
