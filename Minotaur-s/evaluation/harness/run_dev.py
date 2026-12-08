"""Runs the harness over the dev set (or, once, the frozen test set) and writes a report with traces.

Usage:
  python run_dev.py collect --app-parity --dry-run     # offline: counts uncached provider queries (= credits)
  python run_dev.py collect --app-parity               # app's expansion schedule -> <id>.app.pkl
  python run_dev.py analyze --mode sentence --suffix .app --run v3-app
  python run_dev.py report --run v3-app --aggregator v3 [--baseline v3b]
  python run_dev.py report --split test --final ...    # frozen test: once for the baseline, once at the end

Every metric is reported per category. Neither set is gold: dev labels are drafted, test labels come
from construction or from the fact-checker's own verdict (`label_source`), with no human review.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import pickle
import sys
import time
from collections import Counter
from pathlib import Path

import netcache
import pipeline as p
import textutil as tu

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE.parent / "data"
SPLITS = {"dev": DATA_DIR / "dev_claims.jsonl", "test": DATA_DIR / "test_claims.jsonl"}
DATA = SPLITS["dev"]
TEST_MANIFEST = DATA_DIR / "test_manifest.json"
ARTIFACTS = HERE.parent / "artifacts" / "harness"
FINAL_LEDGER = ARTIFACTS / "test" / "FINAL_RUNS.jsonl"
COLLECTED = HERE.parent / "snapshots" / "collected"
VERDICTS = ["CONFIRMADO", "CONTRADITO", "DIVERGENTE", "SEM_INFORMACAO", "NAO_ENCONTRADO", "ERRO_LEITURA"]
DECISIVE = {"CONFIRMADO", "CONTRADITO"}
ACCEPTED = {"SEM_INFORMACAO": {"SEM_INFORMACAO", "NAO_ENCONTRADO"}}  # "no answer" claims


def records(only=None, split="dev"):
    rows = [json.loads(l) for l in SPLITS[split].read_text().splitlines() if l.strip()]
    return [r for r in rows if not only or r["id"] in only or r.get("group") in only or r.get("category") in only]


def run_dir(run: str, split: str) -> Path:
    return ARTIFACTS / run if split == "dev" else ARTIFACTS / "test" / run


def guard_test(args, action: str):
    """The test set is frozen: no tuning on it, and every evaluation is recorded."""
    if args.split != "test":
        return
    if not args.final:
        sys.exit(f"`{action}` no teste congelado exige --final. Ajustes só no dev; o teste roda uma vez na "
                 "linha de base e uma vez no fim.")
    if not TEST_MANIFEST.exists():
        sys.exit("test_manifest.json ausente: congele o teste antes de avaliá-lo.")
    manifest = json.loads(TEST_MANIFEST.read_text())
    digest = hashlib.sha256(SPLITS["test"].read_bytes()).hexdigest()
    if manifest.get("sha256") != digest:
        sys.exit("test_claims.jsonl mudou depois do congelamento (SHA-256 difere do manifesto).")


def cmd_collect(args):
    COLLECTED.mkdir(parents=True, exist_ok=True)
    suffix = args.suffix or (".app" if args.app_parity else "")
    if args.dry_run:
        if not args.app_parity:
            sys.exit("--dry-run só existe com --app-parity")
        netcache.OFFLINE = True  # nothing leaves the machine: misses are counted, not fetched
    need, claims_needing, expanded, upper_bound = Counter(), 0, 0, 0
    for r in records(args.only, args.split):
        path = COLLECTED / f"{r['id']}{suffix}.pkl"
        if path.exists() and not args.force:
            continue
        ctx = tu.claim_context(r["claim"], p.reference_for(r))
        missing = [] if args.dry_run else None
        try:
            if args.app_parity:
                col = p.collect_app(ctx, missing)
            else:
                col = p.collect(ctx, max_queries=args.max_queries, force_expand=args.force_expand)
        except Exception as e:  # noqa: BLE001
            print("ERR", r["id"], e, file=sys.stderr)
            continue
        if args.dry_run:
            kinds = Counter(m["kind"] for m in missing)
            queries = sum(v for k, v in kinds.items() if k != "html")
            claims_needing += queries > 0
            expanded += col["expanded"]
            upper_bound += bool(kinds.get("html")) or kinds.get("descriptive", 0) > 0
            need.update(kinds)
            print(r["id"], "expande" if col["expanded"] else "-", dict(kinds) or "")
            continue
        path.write_bytes(pickle.dumps({"ctx": ctx, **col}))
        print(r["id"], len(col["queries"]), "queries", len(col["items"]), "items", len(col["articles"]), "articles",
              col["errors"] or "")
    if args.dry_run:
        credits = sum(v for k, v in need.items() if k != "html")
        print(f"\nDry run: {credits} consultas fora do cache (= créditos Tavily) em {claims_needing} afirmações; "
              f"por tipo {dict(need)}; {expanded} expansões; {upper_bound} afirmações com estimativa de teto "
              "(consulta primária ou página ausente do cache).")


def cmd_collect_wiki(args):
    import wiki
    for r in records(args.only, args.split):
        path = COLLECTED / f"{r['id']}.pkl"
        if not path.exists():
            continue
        col = pickle.loads(path.read_bytes())
        if "wiki_articles" in col and not args.force:
            continue
        col["wiki_articles"] = wiki.collect_wiki(col["ctx"])
        path.write_bytes(pickle.dumps(col))
        print(r["id"], [a["title"] for a in col["wiki_articles"]])


def cmd_collect_factcheck(args):
    """Google Fact Check through the deployed Worker route: free (no Tavily credit), cached by query."""
    import factcheck
    for r in records(args.only, args.split):
        path = COLLECTED / f"{r['id']}.pkl"
        if path.exists():
            found = factcheck.collect(pickle.loads(path.read_bytes())["ctx"])
            print(r["id"], len(found), [a["claim_reviews"][0]["rating"] for a in found][:5])


def analyzer(mode):
    import analysis
    if mode == "baseline":
        return analysis.analyze_baseline
    import evidence
    return evidence.ANALYZERS[mode]


def cmd_analyze(args):
    guard_test(args, "analyze")
    out = run_dir(args.run, args.split)
    out.mkdir(parents=True, exist_ok=True)
    fn = analyzer(args.mode)
    fallback, fc_missing = [], []
    for r in records(args.only, args.split):
        base = COLLECTED / f"{r['id']}.pkl"
        variant = COLLECTED / f"{r['id']}{args.suffix}.pkl"
        src = variant if args.suffix and variant.exists() else base
        if not src.exists():
            continue
        if args.suffix and src == base:
            if args.strict_suffix:
                continue
            fallback.append(r["id"])
        col = pickle.loads(src.read_bytes())
        wiki_articles = (pickle.loads(base.read_bytes()) if base.exists() else col).get("wiki_articles", [])
        if args.wiki_intro:  # the deployed /wiki route: lead section only, rebuilt from the cached extracts
            import wiki
            wiki_articles = wiki.collect_wiki(col["ctx"], intro=True)
        if args.wiki_lead:  # only the article's lead section (first characters of the plain extract)
            wiki_articles = [{**a, "text": a["text"][:args.wiki_lead].rsplit(".", 1)[0] + "."} for a in wiki_articles]
        arts = col["articles"] + (wiki_articles if args.with_wiki else [])
        if args.with_factcheck:  # cached Google Fact Check pairs (collect-factcheck); a miss counts as none
            import factcheck
            try:
                arts = arts + factcheck.collect(col["ctx"])
            except netcache.OfflineMiss:
                fc_missing.append(r["id"])
        if args.snippets:  # Tavily chunks of results that were not downloaded
            read = {tu.canonical_url(a[k]) for a in col["articles"] for k in ("url", "final_url")}
            extra = []
            for item in p.rank_articles(col["items"], col["ctx"]["text"]):
                snip = None if tu.canonical_url(item["url"]) in read else p.snippet_article(item)
                if snip:
                    extra.append(snip)
                if len(extra) >= args.snippets:
                    break
            arts = arts + extra
        res = fn(col["ctx"], arts)
        res.update({"id": r["id"], "items": len(col["items"]) + (len(wiki_articles) if args.with_wiki else 0),
                    "articles": len(arts), "queries": col["queries"], "claim": col["ctx"]["text"],
                    "ctx_kind": col["ctx"]["kind"], "collection": src.name[len(r["id"]):]})
        (out / f"{r['id']}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
        print(r["id"], res["pairs"], "pairs", file=sys.stderr)
    if fallback:
        print(f"aviso: {len(fallback)} casos sem `{args.suffix}` usaram a coleta base: {fallback[:10]}", file=sys.stderr)
    if fc_missing:
        print(f"aviso: {len(fc_missing)} casos sem checagem do Google em cache (rode collect-factcheck): "
              f"{fc_missing[:10]}", file=sys.stderr)


def wilson(k, n, z=1.96):
    if n == 0:
        return (None, None)
    ph = k / n
    d = 1 + z * z / n
    c = (ph + z * z / (2 * n)) / d
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / d
    return (round(c - h, 3), round(c + h, 3))


def decide(res, aggregator, policy):
    import analysis
    if res["items"] == 0:
        return "NAO_ENCONTRADO", []
    if res["articles"] == 0:
        return "ERRO_LEITURA", []
    if not res["sources"]:
        return "SEM_INFORMACAO", []
    if aggregator == "baseline":
        return analysis.verdict_baseline(res["sources"])
    import evidence
    return evidence.aggregate(res["sources"], res.get("ctx_kind", "timeless"), policy, res["claim"])


def evaluate(run, aggregator="baseline", policy=None, only=None, split="dev"):
    rows = []
    for r in records(only, split):
        path = run_dir(run, split) / f"{r['id']}.json"
        if not path.exists():
            continue
        res = json.loads(path.read_text())
        verdict, votes = decide(res, aggregator, policy)
        rows.append({"record": r, "verdict": verdict, "votes": votes, "res": res})
    return rows


def is_correct(x) -> bool:
    expected = x["record"]["verdict"]
    return x["verdict"] in ACCEPTED.get(expected, {expected})


def _canon(v: str) -> str:
    return "SEM_INFORMACAO" if v == "NAO_ENCONTRADO" else v


def _rate(k, n):
    return round(k / n, 3) if n else None


def metrics(rows) -> dict:
    """Accuracy with a Wilson interval, macro-F1 over the expected classes, directional precision
    (right among CONFIRMADO/CONTRADITO answers), coverage (share of decisive answers), error kinds and
    provider calls per claim."""
    n = len(rows)
    correct = sum(map(is_correct, rows))
    decisive = [x for x in rows if x["verdict"] in DECISIVE]
    right_dir = sum(map(is_correct, decisive))
    f1 = []
    for label in sorted({_canon(x["record"]["verdict"]) for x in rows}):
        tp = sum(_canon(x["verdict"]) == label == _canon(x["record"]["verdict"]) for x in rows)
        fp = sum(_canon(x["verdict"]) == label != _canon(x["record"]["verdict"]) for x in rows)
        fn = sum(_canon(x["record"]["verdict"]) == label != _canon(x["verdict"]) for x in rows)
        f1.append(2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0.0)
    credits = [len(x["res"].get("queries") or []) for x in rows]
    return {"n": n, "correct": correct, "accuracy": _rate(correct, n), "accuracy_ci95": wilson(correct, n),
            "macro_f1": round(sum(f1) / len(f1), 3) if f1 else None,
            "directional_precision": _rate(right_dir, len(decisive)),
            "directional_ci95": wilson(right_dir, len(decisive)),
            "coverage": _rate(len(decisive), n),
            "divergente": sum(x["verdict"] == "DIVERGENTE" for x in rows),
            "wrong_direction": sum({x["verdict"], x["record"]["verdict"]} == DECISIVE for x in rows),
            "sem_informacao": sum(x["verdict"] == "SEM_INFORMACAO" for x in rows),
            "credits_per_claim": round(sum(credits) / n, 2) if n else None}


def category_of(record: dict) -> str:
    return record.get("category") or record.get("group") or "?"


def summarize(rows):
    s = metrics(rows)
    cats = {}
    for x in rows:
        cats.setdefault(category_of(x["record"]), []).append(x)
    groups = {}
    for x in rows:
        g = groups.setdefault(x["record"].get("group", "?"), [0, 0])
        g[0] += is_correct(x)
        g[1] += 1
    s.update({"by_group": {k: f"{a}/{b}" for k, (a, b) in sorted(groups.items())},
              "by_category": {k: metrics(v) for k, v in sorted(cats.items())},
              "distribution": dict(Counter(x["verdict"] for x in rows))})
    return s


def _pct(v):
    return "—" if v is None else f"{100 * v:.0f}%"


def _ci(ci):
    return "" if ci[0] is None else f" ({100 * ci[0]:.0f}–{100 * ci[1]:.0f})"


def category_table(s) -> list[str]:
    lines = ["| categoria | n | acerto (IC95%) | macro-F1 | precisão direcional | cobertura | DIVERGENTE | "
             "direção oposta | SEM_INFO | créditos/af. |", "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name, m in [*s["by_category"].items(), ("**total**", s)]:
        lines.append(f"| {name} | {m['n']} | {_pct(m['accuracy'])}{_ci(m['accuracy_ci95'])} | {m['macro_f1']} | "
                     f"{_pct(m['directional_precision'])} | {_pct(m['coverage'])} | {m['divergente']} | "
                     f"{m['wrong_direction']} | {m['sem_informacao']} | {m['credits_per_claim']} |")
    return lines


def comparison(rows, base_rows, s, bs) -> list[str]:
    """Per-category delta against another run on the same cases, plus the cases that flipped."""
    base = {x["record"]["id"]: x for x in base_rows}
    common = [x for x in rows if x["record"]["id"] in base]
    fixed = [x for x in common if is_correct(x) and not is_correct(base[x["record"]["id"]])]
    broken = [x for x in common if not is_correct(x) and is_correct(base[x["record"]["id"]])]
    lines = ["| categoria | acerto base → novo | DIVERGENTE | direção oposta |", "|---|---|---|---|"]
    for name in sorted(set(s["by_category"]) | set(bs["by_category"])):
        a, b = bs["by_category"].get(name), s["by_category"].get(name)
        if a and b:
            lines.append(f"| {name} | {a['correct']}/{a['n']} → {b['correct']}/{b['n']} | {a['divergente']} → "
                         f"{b['divergente']} | {a['wrong_direction']} → {b['wrong_direction']} |")
    lines += ["", f"Corrigidos ({len(fixed)}): " + ", ".join(
        f"{x['record']['id']} ({base[x['record']['id']]['verdict']}→{x['verdict']})" for x in fixed)]
    lines += [f"Quebrados ({len(broken)}): " + ", ".join(
        f"{x['record']['id']} ({base[x['record']['id']]['verdict']}→{x['verdict']})" for x in broken)]
    return lines


def cmd_report(args):
    guard_test(args, "report")
    policy = json.loads(Path(args.policy).read_text()) if args.policy else None
    if args.set:  # quick ablations: --set local_negation=false claim_review='{"enabled": false}'
        import evidence
        policy = dict(policy or evidence.DEFAULT_POLICY)
        for item in args.set:
            key, value = item.split("=", 1)
            value = json.loads(value)
            policy[key] = {**policy[key], **value} if isinstance(value, dict) and isinstance(policy.get(key), dict) else value
    rows = evaluate(args.run, args.aggregator, policy, args.only, args.split)
    s = summarize(rows)
    note = ("> Conjunto **dev, não-gold** (`evaluation/data/dev_claims.jsonl`, rótulos rascunhados, sem revisão "
            "humana). Não é teste cego; não usar como métrica de promoção." if args.split == "dev" else
            "> **Teste congelado, não-gold**: rótulos por construção ou pelo veredito da agência (`label_source`), "
            "sem revisão humana. Avaliado só na linha de base e no fim; nenhum ajuste foi feito nele.")
    lines = [f"# Relatório do harness — run `{args.run}`, agregador `{args.aggregator}`, split `{args.split}`", "",
             note, "",
             f"- Casos: **{s['n']}** · acertos: **{s['correct']}** ({s['accuracy']}, IC95% {s['accuracy_ci95']})",
             f"- Fontes divergentes: **{s['divergente']}** · direção oposta (erro grave): **{s['wrong_direction']}** · "
             f"cobertura {s['coverage']} · precisão direcional {s['directional_precision']}",
             f"- Créditos Tavily por afirmação: {s['credits_per_claim']}", "", "## Por categoria", "",
             *category_table(s), ""]
    if args.baseline:
        base_policy = policy
        if args.baseline_set:
            import evidence
            base_policy = dict(policy or evidence.DEFAULT_POLICY)
            for item in args.baseline_set:
                key, value = item.split("=", 1)
                value = json.loads(value)
                base_policy[key] = {**base_policy[key], **value} if isinstance(value, dict) and isinstance(base_policy.get(key), dict) else value
        base_rows = evaluate(args.baseline, args.baseline_aggregator or args.aggregator, base_policy, args.only, args.split)
        lines += [f"## Comparação com `{args.baseline}`", "", *comparison(rows, base_rows, s, summarize(base_rows)), ""]
    lines += ["## Matriz (linhas = esperado, colunas = previsto)", "",
              "| esperado \\ previsto | " + " | ".join(VERDICTS) + " |", "|---|" + "---|" * len(VERDICTS)]
    for exp in sorted({x["record"]["verdict"] for x in rows}):
        cnt = Counter(x["verdict"] for x in rows if x["record"]["verdict"] == exp)
        lines.append(f"| {exp} | " + " | ".join(str(cnt.get(v, 0)) for v in VERDICTS) + " |")
    lines += ["", "## Erros (trace)", ""]
    for x in rows:
        if is_correct(x):
            continue
        r = x["record"]
        lines.append(f"### {r['id']} [{category_of(r)}] — esperado {r['verdict']}, previsto **{x['verdict']}**")
        lines.append(f"> {r['claim']}")
        lines.append(f"- consultas {len(x['res'].get('queries') or [])}, itens {x['res']['items']}, artigos "
                     f"{x['res']['articles']}, fontes {len(x['res']['sources'])}, pares {x['res']['pairs']}")
        for v in x["votes"][:6]:
            lines.append(f"  - voto `{v['label']}` {v.get('confidence', v.get('score', 0)):.2f} [{v['origin']}] {v.get('text', '')[:160]!r}")
        lines.append("")
    out_dir = ARTIFACTS if args.split == "dev" else ARTIFACTS / "test"
    out = out_dir / f"report-{args.run}-{args.aggregator}.md"
    out.write_text("\n".join(lines))
    if args.split == "test":
        FINAL_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        previous = FINAL_LEDGER.read_text().splitlines() if FINAL_LEDGER.exists() else []
        with FINAL_LEDGER.open("a") as f:
            f.write(json.dumps({"run": args.run, "aggregator": args.aggregator, "policy": args.policy,
                                "at": time.strftime("%Y-%m-%dT%H:%M:%S")}) + "\n")
        if len(previous) >= 2:
            print(f"aviso: o teste já foi avaliado {len(previous)} vezes; cada avaliação extra o enfraquece como "
                  "teste cego.", file=sys.stderr)
    printable = {k: v for k, v in s.items() if k != "by_category"}
    printable["by_category"] = {k: f"{m['correct']}/{m['n']} div{m['divergente']} op{m['wrong_direction']}"
                                for k, m in s["by_category"].items()}
    print(json.dumps(printable, ensure_ascii=False))
    print("report:", out)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect"); c.add_argument("--max-queries", type=int, default=1)
    c.add_argument("--force-expand", action="store_true", help="always run the complementary queries")
    c.add_argument("--app-parity", action="store_true", help="the app's expansion schedule (default suffix .app)")
    c.add_argument("--dry-run", action="store_true", help="offline: count uncached queries, spend nothing")
    c.add_argument("--suffix", default="", help="collected file suffix, keeps the default collection intact")
    c.add_argument("--force", action="store_true"); c.add_argument("--only", nargs="*")
    a = sub.add_parser("analyze"); a.add_argument("--mode", default="baseline"); a.add_argument("--run", required=True)
    a.add_argument("--only", nargs="*"); a.add_argument("--with-wiki", action="store_true"); a.add_argument("--wiki-lead", type=int, default=0)
    a.add_argument("--suffix", default="", help="read collected files with this suffix when present")
    a.add_argument("--strict-suffix", action="store_true", help="skip cases without the suffixed collection")
    a.add_argument("--with-factcheck", action="store_true", help="add cached Google Fact Check ClaimReview pairs")
    a.add_argument("--wiki-intro", action="store_true", help="Wikipedia lead section only, like the v4 /wiki route")
    a.add_argument("--snippets", type=int, default=8, help="add up to N Tavily snippets of unread results as partial, support-only sources (app v4 default 8; 0 = ablation without snippets)")
    w = sub.add_parser("collect-wiki"); w.add_argument("--only", nargs="*"); w.add_argument("--force", action="store_true")
    f = sub.add_parser("collect-factcheck"); f.add_argument("--only", nargs="*")
    r = sub.add_parser("report"); r.add_argument("--run", required=True); r.add_argument("--aggregator", default="baseline")
    r.add_argument("--policy"); r.add_argument("--only", nargs="*")
    r.add_argument("--baseline", help="another run to compare against, case by case")
    r.add_argument("--baseline-aggregator")
    r.add_argument("--set", nargs="*", help="policy overrides key=json (applied to both runs)")
    r.add_argument("--baseline-set", nargs="*", help="policy overrides for the baseline run only")
    for sp in (c, a, w, f, r):
        sp.add_argument("--split", choices=sorted(SPLITS), default="dev")
    for sp in (a, r):
        sp.add_argument("--final", action="store_true", help="required for the frozen test split")
    args = ap.parse_args()
    {"collect": cmd_collect, "collect-wiki": cmd_collect_wiki, "collect-factcheck": cmd_collect_factcheck,
     "analyze": cmd_analyze, "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    main()
