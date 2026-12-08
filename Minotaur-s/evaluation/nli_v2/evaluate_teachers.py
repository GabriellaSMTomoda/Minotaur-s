#!/usr/bin/env python3
"""Compara os modelos-professores do silver com o NLI atual do app.

Modelos: os três professores de ``teachers.py`` (PyTorch, revisões fixas do cache
HF) e o NLI atual (BERTimbau-base do Spike 9, o ``NLI.mlmodelc`` empacotado no
app, rodado em Core ML CPU pelo mesmo código do harness offline,
``harness/models.py``, sem alterá-lo: premissa truncada primeiro, hipótese
reservada, limite 512).

Conjuntos:

- ``data/known_regressions.jsonl`` (15 pares): acerto se o argmax está em
  ``allowed_labels``; probabilidades por item. Não é teste cego;
- amostra fixa do PLUE ``dev_matched`` (``--plue-sample``, seed 43, a mesma do
  ``evaluate_nli_v2.py --max-dev-samples``);
- amostra fixa do hold-out InferBR test (``--inferbr-sample``, seed 44), PT-BR
  nativo, fora do treino do NLI v2.

Antes, cada modelo passa pelas sondas de ordem de rótulos (registradas; aqui não
abortam, mas ``order_confirmed: false`` invalida as métricas do modelo).

``teacher_consensus`` mede a regra do silver (três professores concordam e cada
um dá p >= limiar) nesses mesmos dados gold: cobertura e acerto do rótulo.

Saída: ``nli_v2/build/teachers/teacher_eval.json``.

Uso (a partir de ``evaluation/``)::

    uv run --project nli_v2 --extra convert python nli_v2/evaluate_teachers.py
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
import time
from pathlib import Path
from typing import Any, Callable

NLI_V2_DIR = Path(__file__).resolve().parent
EVAL_DIR = NLI_V2_DIR.parent
for _path in (EVAL_DIR, NLI_V2_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import domain_pairs as dp  # noqa: E402
import train_nli_v2 as nli  # noqa: E402
from train_nli_v2 import LABEL2ID, LABELS, Example, file_digest, format_confusion, metrics_from_confusion, save_json  # noqa: E402

DEFAULT_OUTPUT = NLI_V2_DIR / "build" / "teachers" / "teacher_eval.json"
HARNESS_MODELS = EVAL_DIR / "harness" / "models.py"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--regressions", type=Path, default=EVAL_DIR / "data" / "known_regressions.jsonl")
    parser.add_argument("--data-dir", type=Path, default=nli.DEFAULT_DATA_DIR)
    parser.add_argument("--plue-sample", type=int, default=1000)
    parser.add_argument("--inferbr-sample", type=int, default=500)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--skip-current", action="store_true", help="Não avaliar o NLI atual (Core ML)")
    return parser.parse_args(argv)


class CurrentNLI:
    """NLI atual do app via ``harness/models.py`` (Core ML, CPU)."""

    name = "nli_atual_spike9_coreml"

    def __init__(self):
        spec = importlib.util.spec_from_file_location("harness_models", HARNESS_MODELS)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module  # dataclasses do módulo exigem o registro
        spec.loader.exec_module(module)
        started = time.perf_counter()
        self.model = module.NLIModel()
        self.load_seconds = time.perf_counter() - started
        self.module = module
        if tuple(self.model.labels) != LABELS:
            raise RuntimeError(f"NLILabels.json {self.model.labels} != {LABELS}")

    def predict(self, pairs: list[tuple[str, str]]):
        import numpy as np

        output = np.zeros((len(pairs), 3), dtype=np.float32)
        for index, (premise, hypothesis) in enumerate(pairs):
            _, probabilities = self.model.predict(premise, hypothesis)
            output[index] = [probabilities.entailment, probabilities.neutral, probabilities.contradiction]
        return output

    def describe(self) -> dict[str, Any]:
        model_dir = self.module.MODELS / "NLI.mlmodelc"
        weights = model_dir / "weights" / "weight.bin"
        return {
            "name": self.name,
            "model": str(model_dir),
            "weight_bin_sha256": file_digest(weights) if weights.exists() else None,
            "labels_file": str(self.module.TOKENIZERS / "NLILabels.json"),
            "compute_units": "CPU_ONLY",
            "load_seconds": round(self.load_seconds, 2),
        }


def sample(examples: list[Example], size: int, seed: int) -> list[Example]:
    if size <= 0 or size >= len(examples):
        return examples
    chosen = sorted(random.Random(seed).sample(range(len(examples)), size))
    return [examples[index] for index in chosen]


def argmax(row) -> int:
    return int(max(range(3), key=lambda index: row[index]))


def score(predict: Callable, examples: list[Example]) -> tuple[dict[str, Any], Any]:
    started = time.perf_counter()
    probabilities = predict([(item.premise, item.hypothesis) for item in examples])
    seconds = time.perf_counter() - started
    confusion = [[0, 0, 0] for _ in range(3)]
    for item, row in zip(examples, probabilities):
        confusion[item.label][argmax(row)] += 1
    result = metrics_from_confusion(confusion, None)
    result["seconds"] = round(seconds, 2)
    return result, probabilities


def consensus(probability_sets: list[Any], gold: list[set[int]], thresholds=(0.0, 0.8, 0.9, 0.95)) -> dict[str, Any]:
    """A regra do silver (todos concordam no argmax e cada um dá p >= limiar) medida em dados gold."""

    report: dict[str, Any] = {}
    for threshold in thresholds:
        confusion = [[0, 0, 0] for _ in range(3)]
        covered = correct = 0
        for index, allowed in enumerate(gold):
            votes = {argmax(probabilities[index]) for probabilities in probability_sets}
            if len(votes) != 1:
                continue
            label = votes.pop()
            if min(float(probabilities[index][label]) for probabilities in probability_sets) < threshold:
                continue
            covered += 1
            correct += label in allowed
            confusion[min(allowed)][label] += 1
        report[f"min_prob_{threshold}"] = {
            "covered": covered,
            "coverage": covered / len(gold) if gold else 0.0,
            "accuracy": correct / covered if covered else None,
            "errors": covered - correct,
            "confusion_rows_true_columns_predicted": confusion,
        }
    return report


def regressions(predict: Callable, rows: list[dict[str, Any]]) -> dict[str, Any]:
    probabilities = predict([(row["premise"], row["hypothesis"]) for row in rows])
    items = []
    for row, values in zip(rows, probabilities):
        predicted = LABELS[int(max(range(3), key=lambda index: values[index]))]
        items.append(
            {
                "id": row["id"],
                "allowed_labels": row["allowed_labels"],
                "predicted": predicted,
                "passed": predicted in row["allowed_labels"],
                "probabilities": {label: round(float(values[index]), 4) for index, label in enumerate(LABELS)},
            }
        )
    return {"passed": sum(item["passed"] for item in items), "total": len(items), "items": items}, probabilities


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dp.offline_hub()
    from teachers import TEACHERS, Teacher, probe

    started = time.perf_counter()
    rows = [json.loads(line) for line in args.regressions.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        unknown = set(row["allowed_labels"]) - set(LABEL2ID)
        if unknown:
            raise RuntimeError(f"{row['id']}: rótulos inválidos {unknown}")
    data_dir = args.data_dir.resolve()
    plue_report = nli.prepare_plue(data_dir)
    dev, _ = nli.read_plue(data_dir / "plue" / "dev_matched.tsv", "plue_dev_matched")
    dev = sample(dev, args.plue_sample, 43)
    inferbr_report = nli.prepare_inferbr(data_dir)
    mapping = nli.inferbr_label_map(inferbr_report["card"])
    inferbr, _ = nli.read_inferbr(data_dir / "inferbr" / f"{nli.INFERBR_HELDOUT_SPLIT}.csv", "inferbr_test", mapping)
    inferbr = sample(inferbr, args.inferbr_sample, 44)

    loaders: list[Callable[[], Any]] = [lambda spec=spec: Teacher(spec, args.device) for spec in TEACHERS]
    if not args.skip_current:
        loaders.append(CurrentNLI)

    models = []
    teacher_probabilities: dict[str, list[Any]] = {"known_regressions": [], "plue_dev_sample": [], "inferbr_test_sample": []}
    for load in loaders:
        model = load()
        name = model.spec.name if hasattr(model, "spec") else model.name
        probes = probe(model.predict, name, strict=False)
        regression_result, regression_probabilities = regressions(model.predict, rows)
        plue_result, plue_probabilities = score(model.predict, dev)
        inferbr_result, inferbr_probabilities = score(model.predict, inferbr)
        entry = {
            "model": model.describe(),
            "probes": probes,
            "order_confirmed": probes["confirmed"],
            "known_regressions": regression_result,
            "plue_dev_sample": plue_result,
            "inferbr_test_sample": inferbr_result,
        }
        models.append(entry)
        if hasattr(model, "spec") and probes["confirmed"]:
            teacher_probabilities["known_regressions"].append(regression_probabilities)
            teacher_probabilities["plue_dev_sample"].append(plue_probabilities)
            teacher_probabilities["inferbr_test_sample"].append(inferbr_probabilities)
        print(
            f"\n{name}: sondas {probes['hits']}/{probes['total']} | regressões "
            f"{entry['known_regressions']['passed']}/{entry['known_regressions']['total']} | PLUE dev macro-F1 "
            f"{entry['plue_dev_sample']['macro_f1']:.3f} acc {entry['plue_dev_sample']['accuracy']:.3f} | InferBR "
            f"macro-F1 {entry['inferbr_test_sample']['macro_f1']:.3f}\n"
            + format_confusion(entry["plue_dev_sample"]["confusion_rows_true_columns_predicted"]),
            flush=True,
        )
        del model

    report = {
        "label_order": list(LABELS),
        "known_regressions": {"path": str(args.regressions.resolve()), "sha256": file_digest(args.regressions)},
        "plue_dev_sample": {"source": plue_report["dev_matched.tsv"], "size": len(dev), "seed": 43},
        "inferbr_test_sample": {
            "revision": nli.INFERBR_REVISION,
            "sha256": inferbr_report["files"]["test.csv"]["sha256"],
            "size": len(inferbr),
            "seed": 44,
        },
        "regression_agreement": {
            row["id"]: {entry["model"]["name"]: entry["known_regressions"]["items"][index]["predicted"] for entry in models}
            for index, row in enumerate(rows)
        },
        "models": models,
        "teacher_consensus": {
            "rule": "os três professores concordam no argmax e cada um dá p >= limiar (regra do teacher_silver.py)",
            "teachers": len(teacher_probabilities["plue_dev_sample"]),
            "known_regressions": consensus(
                teacher_probabilities["known_regressions"], [{LABEL2ID[label] for label in row["allowed_labels"]} for row in rows]
            ),
            "plue_dev_sample": consensus(teacher_probabilities["plue_dev_sample"], [{item.label} for item in dev]),
            "inferbr_test_sample": consensus(teacher_probabilities["inferbr_test_sample"], [{item.label} for item in inferbr]),
        },
        "elapsed_seconds": round(time.perf_counter() - started, 1),
    }
    for dataset in ("known_regressions", "plue_dev_sample", "inferbr_test_sample"):
        rule = report["teacher_consensus"][dataset]["min_prob_0.9"]
        print(f"consenso p>=0,9 em {dataset}: cobertura {rule['coverage']:.3f}, acerto {rule['accuracy']}", flush=True)
    save_json(args.output.resolve(), report)
    print(f"\nRelatório: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
