"""Validates drafted evaluation claims before they join the dev set or the frozen test set.

Usage: `python3 validate_claims.py FILE [FILE...]` (stdlib only). Exits non-zero on schema errors.
Checks: schema and allowed values, claim length, source quote length, duplicates inside the files and
against `dev_claims.jsonl` / `pending_candidates.jsonl` / `known_regressions.jsonl` (normalized text and
token overlap), and prints counts per category × verdict.
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
CATEGORIES = {"trivial_atemporal", "historico", "boato", "noticia_atual", "fofoca", "noticia_quiz", "sem_resposta"}
VERDICTS = {"CONFIRMADO", "CONTRADITO", "SEM_INFORMACAO"}
LABEL_SOURCES = {"wikipedia", "headline", "fact_checker", "construction", "quiz_source"}
# Optional: "source_candidate" = id in pending_candidates.jsonl the claim was taken from (skips that warning).
REQUIRED = ["id", "claim", "verdict", "category", "split", "reference_date", "label_source", "evidence_url",
            "evidence_quote", "perturbation", "origin", "review_status", "reviewers"]
STOP = set("a o as os de da do das dos e em no na nos nas um uma que por para com se ao foi é ser".split())


def norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", t).split())


def tokens(text: str) -> set[str]:
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in STOP and len(w) > 2}


def load(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def main(paths: list[str]) -> int:
    errors, warnings = [], []
    rows = []
    for p in paths:
        for k, r in enumerate(load(Path(p)), 1):
            rows.append((f"{Path(p).name}:{k}", r))
    references = [("dev", r["claim"]) for r in load(DATA / "dev_claims.jsonl")]
    references += [("pendente", r["claim"]) for r in load(DATA / "pending_candidates.jsonl")]
    references += [("regressao", r.get("hypothesis", "")) for r in load(DATA / "known_regressions.jsonl")]
    ids, texts = set(), {}
    for where, r in rows:
        missing = [k for k in REQUIRED if k not in r]
        if missing:
            errors.append(f"{where}: campos ausentes {missing}")
            continue
        if r["id"] in ids:
            errors.append(f"{where}: id repetido {r['id']}")
        ids.add(r["id"])
        if r["category"] not in CATEGORIES:
            errors.append(f"{where}: categoria inválida {r['category']}")
        if r["verdict"] not in VERDICTS:
            errors.append(f"{where}: veredito inválido {r['verdict']}")
        if (r["category"] == "sem_resposta") != (r["verdict"] == "SEM_INFORMACAO"):
            errors.append(f"{where}: sem_resposta ⇔ SEM_INFORMACAO")
        if r["label_source"] not in LABEL_SOURCES:
            errors.append(f"{where}: label_source inválido {r['label_source']}")
        if not 15 <= len(r["claim"]) <= 200:
            errors.append(f"{where}: afirmação com {len(r['claim'])} caracteres")
        if r["category"] != "sem_resposta":
            if not str(r["evidence_url"]).startswith("https://"):
                errors.append(f"{where}: evidence_url ausente")
            if not r["evidence_quote"] or len(r["evidence_quote"]) > 300:
                errors.append(f"{where}: evidence_quote vazio ou > 300")
        if r["label_source"] == "construction" and not isinstance(r["perturbation"], dict):
            errors.append(f"{where}: construction exige perturbation {{from, changed, source_url}}")
        if r["category"] in ("noticia_atual", "fofoca") and not r["reference_date"]:
            errors.append(f"{where}: reference_date obrigatória em {r['category']}")
        if r["review_status"] in ("reviewed", "gold") or r["reviewers"]:
            errors.append(f"{where}: rótulo não revisado não pode ser marcado como revisado")
        key = norm(r["claim"])
        if key in texts:
            errors.append(f"{where}: texto repetido de {texts[key]}")
        texts[key] = where
        toks = tokens(r["claim"])
        for name, ref in references:
            if name == "pendente" and r.get("source_candidate"):
                continue
            other = tokens(ref)
            if toks and other and len(toks & other) / len(toks | other) >= 0.6:
                warnings.append(f"{where}: parecida com {name}: {ref[:90]!r}")
                break
    seen = [(w, tokens(r["claim"])) for w, r in rows if "claim" in r]
    for i, (wa, ta) in enumerate(seen):
        for wb, tb in seen[i + 1:]:
            if ta and tb and len(ta & tb) / len(ta | tb) >= 0.6:
                warnings.append(f"{wa} parecida com {wb}")
    counts = Counter((r.get("category"), r.get("verdict")) for _, r in rows)
    print("contagem:", json.dumps({f"{c}/{v}": n for (c, v), n in sorted(counts.items(), key=str)}, ensure_ascii=False))
    for w in warnings:
        print("AVISO", w)
    for e in errors:
        print("ERRO", e)
    print(f"{len(rows)} afirmações, {len(errors)} erros, {len(warnings)} avisos")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
