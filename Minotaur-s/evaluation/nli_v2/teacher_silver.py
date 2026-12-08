#!/usr/bin/env python3
"""Silver do domínio destilado de três modelos-professores de NLI (nenhum LLM).

Pares do domínio: premissa = frase completa de ``content`` das respostas Tavily
em cache (``snapshots/search``); hipótese = título limpo de **outro** resultado
relacionado (cosseno MiniLM entre ``--min-cos`` 0,35 e ``--max-cos`` 0,80, URL
diferente). Cada par é rotulado por:

- ``MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7``;
- ``giotvr/bertimbau_large_plue_mnli_fine_tuned``;
- ``symanto/xlm-roberta-base-snli-mnli-anli-xnli``.

O ``id2label`` de cada um é conferido contra o config e por sondas antes de
qualquer rótulo (``teachers.py``; falha fechada). Fica só o par em que os três
concordam no argmax **e** cada um dá p >= ``--min-prob`` (0,9). Teto de
``--max-pairs`` (15 mil) pares mantidos; ``--max-candidates`` limita quantos pares
são rotulados (use <= 500 para validar).

Exclusões: o teste congelado (``data/test_claims.jsonl``) sai sempre: resultados
das páginas citadas nele (``evidence_url``, ``perturbation.source_url``, URL
normalizada) e buscas inteiras feitas para as suas afirmações; o script falha se
o arquivo faltar. ``--exclude-claims`` e ``--exclude-urls`` somam outros
arquivos. Saem também os textos protegidos (``--protected`` soma arquivos aos
padrões, que incluem o teste; mesmas regras do treino) e frases/títulos com
cosseno >= ``--protected-max-cos`` contra algum texto protegido. Os snapshots são as coletas do dev: treinar com este silver tira a
cegueira do dev para o NLI (ver README).

Saída: ``teacher_silver.jsonl`` (``premise``, ``hypothesis``, ``label``,
``kind``, ``teachers`` com as três probabilidades de cada professor na ordem do
app, ``min_prob``, ``cosine``, URLs de origem) e ``teacher_silver_stats.json``.

Uso (a partir de ``evaluation/``)::

    uv run --project nli_v2 python nli_v2/teacher_silver.py --max-candidates 500 \
        --output-dir nli_v2/build/silver/sample
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

NLI_V2_DIR = Path(__file__).resolve().parent
EVAL_DIR = NLI_V2_DIR.parent
for _path in (EVAL_DIR, NLI_V2_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import domain_pairs as dp  # noqa: E402
import train_nli_v2 as nli  # noqa: E402
from train_nli_v2 import LABELS, file_digest, save_json  # noqa: E402

DEFAULT_OUTPUT_DIR = NLI_V2_DIR / "build" / "silver"
FULL_RUN_MAX_CANDIDATES = 120_000


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--search-dir", type=Path, default=dp.SEARCH_DIR)
    parser.add_argument(
        "--exclude-urls",
        type=Path,
        help="URLs (texto ou JSONL) cujos resultados ficam fora, além das do teste congelado",
    )
    parser.add_argument(
        "--exclude-claims",
        type=Path,
        nargs="+",
        action="extend",
        default=None,
        help="JSONL de afirmações: snapshots cuja consulta corresponde a uma delas ficam fora "
        "(as do teste congelado saem sempre)",
    )
    parser.add_argument("--protected", type=Path, nargs="+", action="extend", default=None)
    parser.add_argument("--min-cos", type=float, default=0.35)
    parser.add_argument("--max-cos", type=float, default=0.80)
    parser.add_argument("--min-prob", type=float, default=0.9)
    parser.add_argument("--max-pairs", type=int, default=15_000, help="Teto de pares mantidos")
    parser.add_argument("--max-candidates", type=int, default=FULL_RUN_MAX_CANDIDATES, help="Teto de pares rotulados")
    parser.add_argument("--per-premise", type=int, default=3, help="Máximo de candidatos por frase-premissa")
    parser.add_argument("--per-title", type=int, default=25, help="Máximo de candidatos por título")
    parser.add_argument("--protected-max-cos", type=float, default=0.80)
    parser.add_argument("--batch-size", type=int, default=64, help="Lote de rotulação (pares por chamada a cada professor)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--device", default="auto")
    parser.add_argument(
        "--dump-candidates",
        action="store_true",
        help="Grava todos os pares rotulados (mantidos ou não) com as probabilidades em labeled_candidates.jsonl",
    )
    args = parser.parse_args(argv)
    for path in [*(args.protected or []), *(args.exclude_claims or []), *([args.exclude_urls] if args.exclude_urls else [])]:
        if not path.is_file():
            parser.error(f"arquivo inexistente: {path}")
    if not 0 <= args.min_cos < args.max_cos <= 1:
        parser.error("exige 0 <= --min-cos < --max-cos <= 1")
    return args


def candidate_pairs(sentences, titles, similarity, args, rng: random.Random) -> list[tuple[int, int, float]]:
    """Pares (frase, título) relacionados, em ordem aleatória fixa, com tetos por texto."""

    import numpy as np

    rows, columns = np.nonzero((similarity >= args.min_cos) & (similarity <= args.max_cos))
    order = list(range(len(rows)))
    rng.shuffle(order)
    per_premise: Counter[int] = Counter()
    per_title: Counter[int] = Counter()
    chosen: list[tuple[int, int, float]] = []
    for index in order:
        row, column = int(rows[index]), int(columns[index])
        if per_premise[row] >= args.per_premise or per_title[column] >= args.per_title:
            continue
        if sentences[row].urls & titles[column].urls:
            continue  # mesmo artigo: título e frase seriam trivialmente ligados
        per_premise[row] += 1
        per_title[column] += 1
        chosen.append((row, column, float(similarity[row, column])))
        if len(chosen) >= args.max_candidates:
            break
    return chosen


def reachable_candidates(sentences, titles, similarity, args) -> int:
    """Quantos candidatos os tetos por frase/título permitem, sem ``--max-candidates``.

    RNG próprio: não mexe na sequência que escolhe os candidatos de fato.
    """

    unlimited = argparse.Namespace(**{**vars(args), "max_candidates": float("inf")})
    return len(candidate_pairs(sentences, titles, similarity, unlimited, random.Random(args.seed + 1)))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dp.offline_hub()
    import numpy as np

    from teachers import TEACHERS, Teacher, probe

    started = time.perf_counter()
    rng = random.Random(args.seed)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    protected_paths = list(dict.fromkeys([path.resolve() for path in nli.DEFAULT_PROTECTED] + [path.resolve() for path in args.protected or []]))
    exact, long_texts, protected_report = nli.load_protected(protected_paths)
    phrases = nli.protected_phrase_pattern(exact)
    # Teste congelado: páginas citadas (evidence_url, perturbation.source_url) e buscas
    # das afirmações dele ficam sempre fora; --exclude-urls/--exclude-claims somam.
    test_urls, test_claims, test_exclusion_report = dp.test_exclusions()
    protected_urls, _ = nli.load_protected_urls(protected_paths)
    exclude = set(protected_urls) | test_urls | (dp.read_url_list(args.exclude_urls) if args.exclude_urls else set())
    claims = test_claims + dp.claim_texts(args.exclude_claims or [])
    results, corpus = dp.load_search_results(args.search_dir, exclude, claims)
    sentences, titles, pool_stats = dp.build_pools(results)
    excluded_texts = dp.excluded_page_texts(args.search_dir, exclude, claims)
    sentences, sentences_from_excluded_pages = dp.drop_texts(sentences, excluded_texts)
    titles, titles_from_excluded_pages = dp.drop_texts(titles, excluded_texts)
    sentences, dropped_sentences = dp.drop_protected_items(sentences, exact, long_texts, phrases)
    titles, dropped_titles = dp.drop_protected_items(titles, exact, long_texts, phrases)

    embedder = dp.Embedder(args.device)
    sentence_vectors = embedder.encode([item.text for item in sentences])
    title_vectors = embedder.encode([item.text for item in titles])
    protected_vectors = embedder.encode(dp.protected_texts(protected_paths))
    keep_s = np.flatnonzero(dp.max_similarity(sentence_vectors, protected_vectors) < args.protected_max_cos)
    keep_t = np.flatnonzero(dp.max_similarity(title_vectors, protected_vectors) < args.protected_max_cos)
    sentences = [sentences[index] for index in keep_s]
    titles = [titles[index] for index in keep_t]
    similarity = dp.cosine_matrix(sentence_vectors[keep_s], title_vectors[keep_t])
    in_range = int(((similarity >= args.min_cos) & (similarity <= args.max_cos)).sum())
    candidates = candidate_pairs(sentences, titles, similarity, args, rng)
    reachable = reachable_candidates(sentences, titles, similarity, args)
    del embedder
    print(
        f"frases={len(sentences)} títulos={len(titles)} pares no intervalo={in_range} "
        f"alcançáveis com os tetos={reachable} candidatos={len(candidates)}",
        flush=True,
    )

    loaded = []
    probes = []
    for spec in TEACHERS:
        teacher = Teacher(spec, args.device)
        probes.append(probe(teacher.predict, spec.name))  # aborta se a ordem não confirmar
        loaded.append(teacher)
        print(f"{spec.name}: sondas {probes[-1]['hits']}/{probes[-1]['total']} ({teacher.device})", flush=True)

    kept: list[dict[str, Any]] = []
    dumped: list[dict[str, Any]] = []
    labeled = 0
    agreement = Counter()
    disagreement = 0
    low_confidence = 0
    labeling_seconds = 0.0
    for start in range(0, len(candidates), args.batch_size):
        if len(kept) >= args.max_pairs:
            break
        batch = candidates[start : start + args.batch_size]
        pairs = [(sentences[row].text, titles[column].text) for row, column, _ in batch]
        tic = time.perf_counter()
        probabilities = [teacher.predict(pairs) for teacher in loaded]
        labeling_seconds += time.perf_counter() - tic
        labeled += len(batch)
        for position, (row, column, cosine) in enumerate(batch):
            rows = [probability[position] for probability in probabilities]
            if args.dump_candidates:
                dumped.append(
                    {
                        "premise": sentences[row].text,
                        "hypothesis": titles[column].text,
                        "cosine": round(cosine, 4),
                        "teachers": {
                            teacher.spec.name: [round(float(value), 4) for value in values]
                            for teacher, values in zip(loaded, rows)
                        },
                    }
                )
            votes = {int(np.argmax(values)) for values in rows}
            if len(votes) != 1:
                disagreement += 1
                continue
            label = votes.pop()
            agreement[LABELS[label]] += 1
            minimum = min(float(values[label]) for values in rows)
            if minimum < args.min_prob:
                low_confidence += 1
                continue
            if len(kept) >= args.max_pairs:
                break
            kept.append(
                {
                    "premise": sentences[row].text,
                    "hypothesis": titles[column].text,
                    "label": LABELS[label],
                    "kind": "teacher_silver",
                    "min_prob": round(minimum, 4),
                    "teachers": {
                        teacher.spec.name: {name: round(float(values[index]), 4) for index, name in enumerate(LABELS)}
                        for teacher, values in zip(loaded, rows)
                    },
                    "cosine": round(cosine, 4),
                    "premise_urls": sorted(sentences[row].urls),
                    "hypothesis_urls": sorted(titles[column].urls),
                }
            )

    output = output_dir / "teacher_silver.jsonl"
    with output.open("w", encoding="utf-8") as handle:
        for row in kept:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    if args.dump_candidates:
        with (output_dir / "labeled_candidates.jsonl").open("w", encoding="utf-8") as handle:
            for row in dumped:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    pairs_per_second = labeled / labeling_seconds if labeling_seconds else None
    keep_rate = len(kept) / labeled if labeled else 0.0
    needed = args.max_pairs / keep_rate if keep_rate else None
    # Projeção da execução completa (sem o ``--max-candidates`` da amostra): rotula até
    # manter ``--max-pairs`` ou esgotar os candidatos alcançáveis com os tetos.
    full_max_candidates = max(args.max_candidates, FULL_RUN_MAX_CANDIDATES)
    to_label = None if needed is None else min(needed, reachable, full_max_candidates)
    report = {
        "parameters": json.loads(json.dumps(vars(args), default=str)),
        "label_order": list(LABELS),
        "corpus": corpus,
        "pools": pool_stats,
        "protected": protected_report,
        "test_set": {**nli.test_set_report(protected_report), "exclusions": test_exclusion_report},
        "excluded_urls": len(exclude),
        "excluded_same_text_as_excluded_pages": {
            "sentences": sentences_from_excluded_pages,
            "titles": titles_from_excluded_pages,
        },
        "excluded_protected_exact_or_phrase": {"sentences": dropped_sentences, "titles": dropped_titles},
        "excluded_protected_similarity": {
            "threshold": args.protected_max_cos,
            "sentences": int(len(sentence_vectors) - len(keep_s)),
            "titles": int(len(title_vectors) - len(keep_t)),
        },
        "embedder": {"id": dp.EMBEDDER_ID, "revision": dp.EMBEDDER_REVISION},
        "teachers": [teacher.describe() for teacher in loaded],
        "probes": probes,
        "candidate_space": {
            "premises": len(sentences),
            "titles": len(titles),
            "pairs_in_cos_range": in_range,
            "reachable_with_caps": reachable,
        },
        "candidates_selected": len(candidates),
        "labeled": labeled,
        "all_agree": sum(agreement.values()),
        "all_agree_by_label": dict(sorted(agreement.items())),
        "disagreement": disagreement,
        "agree_but_below_min_prob": low_confidence,
        "kept": len(kept),
        "kept_by_label": dict(sorted(Counter(row["label"] for row in kept).items())),
        "keep_rate": keep_rate,
        "labeling_seconds": round(labeling_seconds, 1),
        "pairs_per_second_all_teachers": pairs_per_second,
        "full_run_estimate": None
        if needed is None or pairs_per_second is None
        else {
            "max_pairs": args.max_pairs,
            "candidates_needed": round(needed),
            "candidates_reachable": reachable,
            "max_candidates": full_max_candidates,
            "candidates_to_label": round(to_label),
            "expected_kept": min(args.max_pairs, round(to_label * keep_rate)),
            "labeling_minutes": round(to_label / pairs_per_second / 60, 1),
        },
        "output": {"path": str(output), "sha256": file_digest(output), "rows": len(kept)},
        "elapsed_seconds": round(time.perf_counter() - started, 1),
    }
    save_json(output_dir / "teacher_silver_stats.json", report)
    summary = {key: report[key] for key in ("labeled", "all_agree", "disagreement", "agree_but_below_min_prob", "kept", "kept_by_label", "keep_rate", "full_run_estimate", "elapsed_seconds")}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
