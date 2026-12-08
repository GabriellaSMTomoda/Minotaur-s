#!/usr/bin/env python3
"""Auditoria semântica: vizinhos do teste congelado no treino do NLI v2.

As regras de texto protegido (igualdade, substring, frase inteira) e de URL
garantem que nenhum par de treino vem das afirmações, trechos ou páginas do
teste. Elas não pegam paráfrases: o PLUE e o 2mil7 (FEVER, ANLI...) trazem
fatos enciclopédicos que o teste também usa ("A Revolução Russa teve início em
1917"). Este script mede isso com o mesmo MiniLM dos geradores: maior cosseno
entre cada texto do treino (gold, e ``--augment``/``--silver`` se dados) e os
textos do teste (``claim``, ``evidence_quote``, ``perturbation.from``).

Saídas em ``--output-dir`` (padrão ``nli_v2/build/audit``):

- ``test_overlap.json``: contagens por limiar e fonte, e os pares com cosseno
  >= ``--threshold``;
- ``test_neighbors.jsonl``: um texto de treino por linha (chave ``text``) com
  cosseno >= ``--threshold``. A auditoria de 07/12/2026 virou a lista
  versionada ``nli_v2/test_neighbors.jsonl``, padrão do treino (decisão do
  usuário). Como o treino já sai sem ela, uma auditoria nova só acha vizinhos
  de dados novos, a somar à lista versionada.

Leva cerca de 12 min em MPS (cerca de 690 mil textos). Uso (a partir de
``evaluation/``)::

    uv run --project nli_v2 python nli_v2/audit_test_overlap.py --augment nli_v2/build/augment/augment.jsonl
"""

from __future__ import annotations

import argparse
import json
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

THRESHOLDS = (0.80, 0.85, 0.90, 0.95)


def plain(value: Any) -> Any:
    """Parâmetros do argparse em JSON: ``Path`` vira texto, também dentro de listas."""

    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=nli.DEFAULT_DATA_DIR)
    parser.add_argument("--augment", type=Path, nargs="*", default=[], help="Aumentos a auditar junto do gold")
    parser.add_argument("--silver", type=Path, help="Silver a auditar junto do gold")
    parser.add_argument("--threshold", type=float, default=0.80, help="Cosseno mínimo de um vizinho (o mesmo dos geradores)")
    parser.add_argument("--output-dir", type=Path, default=NLI_V2_DIR / "build" / "audit")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--batch-size", type=int, default=256)
    args = parser.parse_args(argv)
    if not 0 < args.threshold < 1:
        parser.error("--threshold deve estar em (0, 1)")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dp.offline_hub()
    started = time.perf_counter()
    train_argv = ["--data-dir", str(args.data_dir)]
    if args.augment:
        train_argv += ["--augment", *map(str, args.augment)]
    if args.silver:
        train_argv += ["--silver", str(args.silver)]
    data = nli.build_datasets(nli.parse_args(train_argv))
    train = data["train"]
    test_texts = dp.protected_texts([nli.TEST_CLAIMS])
    texts = sorted({text for item in train for text in (item.premise, item.hypothesis)})
    nli.log(f"auditoria: {len(train)} pares, {len(texts)} textos únicos, {len(test_texts)} textos do teste")

    import numpy as np

    embedder = dp.Embedder(args.device, args.batch_size)
    reference = embedder.encode(test_texts)
    vectors = embedder.encode(texts)
    best = np.empty(len(texts), dtype=np.float32)
    nearest = np.empty(len(texts), dtype=np.int64)
    for start in range(0, len(texts), 8192):
        similarity = dp.cosine_matrix(vectors[start : start + 8192], reference)
        best[start : start + 8192] = similarity.max(1)
        nearest[start : start + 8192] = similarity.argmax(1)
    index = {text: position for position, text in enumerate(texts)}

    counts = {threshold: Counter() for threshold in THRESHOLDS}
    test_hits = {threshold: set() for threshold in THRESHOLDS}
    neighbors: list[dict[str, Any]] = []
    for item in train:
        side, text = max((("premise", item.premise), ("hypothesis", item.hypothesis)), key=lambda pair: best[index[pair[1]]])
        score = float(best[index[text]])
        test_text = test_texts[int(nearest[index[text]])]
        for threshold in THRESHOLDS:
            if score >= threshold:
                counts[threshold][item.source] += 1
                test_hits[threshold].add(test_text)
        if score >= args.threshold:
            neighbors.append(
                {
                    "cos": round(score, 4),
                    "source": item.source,
                    "label": nli.ID2LABEL[item.label],
                    "side": side,
                    "premise": item.premise,
                    "hypothesis": item.hypothesis,
                    "test_text": test_text,
                }
            )
    neighbors.sort(key=lambda row: -row["cos"])

    args.output_dir.mkdir(parents=True, exist_ok=True)
    # Só a chave ``text`` é protegida por ``load_protected``; ``cos``/``source`` documentam a linha.
    protected_rows: dict[str, dict[str, Any]] = {}
    for row in neighbors:
        text = row[row["side"]]
        protected_rows.setdefault(text, {"text": text, "cos": row["cos"], "source": row["source"]})
    neighbors_path = args.output_dir / "test_neighbors.jsonl"
    neighbors_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in protected_rows.values()), encoding="utf-8")
    report = {
        "parameters": {key: plain(value) for key, value in vars(args).items()},
        "test_set": data["report"]["test_set"],
        "embedder": {"id": dp.EMBEDDER_ID, "revision": dp.EMBEDDER_REVISION, "device": str(embedder.device)},
        "train_pairs": len(train),
        "unique_texts": len(texts),
        "test_texts": len(test_texts),
        "by_threshold": {
            f"{threshold:.2f}": {
                "pairs": sum(counts[threshold].values()),
                "test_texts_hit": len(test_hits[threshold]),
                "by_source": dict(sorted(counts[threshold].items())),
            }
            for threshold in THRESHOLDS
        },
        "neighbors_file": {"path": str(neighbors_path), "texts": len(protected_rows), "sha256": nli.file_digest(neighbors_path)},
        "neighbors": neighbors,
        "elapsed_seconds": round(time.perf_counter() - started, 1),
    }
    nli.save_json(args.output_dir / "test_overlap.json", report)
    for threshold, entry in report["by_threshold"].items():
        nli.log(f"cosseno >= {threshold}: {entry['pairs']} pares, {entry['test_texts_hit']} textos do teste {entry['by_source']}")
    nli.log(f"{len(protected_rows)} textos em {neighbors_path} ({report['elapsed_seconds']} s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
