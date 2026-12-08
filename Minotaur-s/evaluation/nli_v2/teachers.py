#!/usr/bin/env python3
"""Modelos-professores de NLI (maiores que o app comporta) e a sondagem de rótulos.

Usado por ``teacher_silver.py`` e ``evaluate_teachers.py``. Não roda sozinho.

Todos estão no cache local do HF; as revisões são fixas. ``index_to_label`` diz
qual rótulo do app cada saída do modelo representa e **nunca é presumido**:

- ``config_labels`` confere o ``id2label`` do ``config.json`` quando ele tem
  nomes (mDeBERTa 2mil7 e symanto). O do ``giotvr`` é genérico (``0/1/2``) e a
  ordem vem da convenção MNLI herdada pelo PLUE, já confirmada no Spike 7;
- ``probe`` roda sondas inequívocas e **aborta** se o mapa declarado errar
  qualquer uma (trocar entailment por contradiction inverteria o silver sem erro
  visível). Com rótulos 3 classes distintos nas sondas, nenhuma outra permutação
  acerta todas.

PyTorch/transformers só são importados dentro das funções.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NLI_V2_DIR = Path(__file__).resolve().parent
EVAL_DIR = NLI_V2_DIR.parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from train_nli_v2 import LABEL2ID, LABELS, file_digest  # noqa: E402


@dataclass(frozen=True)
class TeacherSpec:
    name: str
    model_id: str
    revision: str
    index_to_label: tuple[str, str, str]
    config_labels: tuple[str, str, str] | None
    label_source: str


TEACHERS: tuple[TeacherSpec, ...] = (
    TeacherSpec(
        name="mdeberta_2mil7",
        model_id="MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7",
        revision="b5113eb38ab63efdd7f280f8c144ea8b13f978ce",
        index_to_label=("entailment", "neutral", "contradiction"),
        config_labels=("entailment", "neutral", "contradiction"),
        label_source="config.json id2label com nomes; confirmado pelas sondas",
    ),
    TeacherSpec(
        name="bertimbau_large_plue",
        model_id="giotvr/bertimbau_large_plue_mnli_fine_tuned",
        revision="39d51069ab66b500e64d7ed689ac8186d53bb624",
        index_to_label=("entailment", "neutral", "contradiction"),
        config_labels=None,
        label_source="config.json genérico (0/1/2); convenção MNLI/PLUE, Spike 7 (4/4) e as sondas abaixo",
    ),
    TeacherSpec(
        name="xlmr_symanto",
        model_id="symanto/xlm-roberta-base-snli-mnli-anli-xnli",
        revision="d3e3fd247745cb7f47d411b824f14acb9431efc1",
        index_to_label=("entailment", "neutral", "contradiction"),
        config_labels=("entailment", "neutral", "contradiction"),
        label_source="config.json id2label com nomes (ENTAILMENT/NEUTRAL/CONTRADICTION); confirmado pelas sondas",
    ),
)

# (premissa, hipótese, rótulo esperado). As quatro primeiras são as do Spike 7
# (probe_labels.py); as outras acrescentam um par de cada classe sem relação com
# Terra plana. Casos de laboratório: identificam qual saída é qual, não medem
# qualidade.
PROBES: tuple[tuple[str, str, str], ...] = (
    ("A Terra é plana.", "A Terra é plana.", "entailment"),
    ("A Terra é plana.", "A Terra não é plana.", "contradiction"),
    ("A Terra não é plana, e sim aproximadamente esférica.", "A Terra é plana.", "contradiction"),
    ("O gato dormiu no sofá.", "A inflação subiu no trimestre.", "neutral"),
    ("O homem está tocando violão no palco.", "Um homem está tocando um instrumento.", "entailment"),
    ("O homem está tocando violão no palco.", "O homem não está tocando violão.", "contradiction"),
)


def _config_names(config: Any) -> tuple[str, ...] | None:
    names = []
    for index in range(int(config.num_labels)):
        value = config.id2label.get(index, config.id2label.get(str(index)))
        names.append(str(value).strip().lower())
    if all(name in LABEL2ID for name in names):
        return tuple(names)
    return None  # genérico: 0/1/2 ou label_0...


def weight_files(model_id: str, revision: str) -> dict[str, str]:
    """SHA-256 dos pesos no cache (o nome do blob LFS também é o SHA-256)."""

    from huggingface_hub import try_to_load_from_cache

    hashes: dict[str, str] = {}
    for filename in ("model.safetensors", "pytorch_model.bin"):
        path = try_to_load_from_cache(model_id, filename, revision=revision)
        if isinstance(path, str):
            hashes[filename] = file_digest(Path(path))
    return hashes


class Teacher:
    """Modelo carregado; ``predict`` devolve probabilidades na ordem do app."""

    def __init__(self, spec: TeacherSpec, device: str = "auto"):
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self.torch = torch
        self.spec = spec
        if device == "auto":
            device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.device = torch.device(device)
        started = time.perf_counter()
        self.tokenizer = AutoTokenizer.from_pretrained(spec.model_id, revision=spec.revision, use_fast=True)
        self.model = AutoModelForSequenceClassification.from_pretrained(spec.model_id, revision=spec.revision)
        self.model = self.model.float().eval().to(self.device)
        self.load_seconds = time.perf_counter() - started
        if int(self.model.config.num_labels) != 3:
            raise RuntimeError(f"{spec.name}: num_labels={self.model.config.num_labels}, esperado 3")
        names = _config_names(self.model.config)
        if spec.config_labels is not None and names != spec.config_labels:
            raise RuntimeError(f"{spec.name}: id2label do config {names} != declarado {spec.config_labels}")
        if spec.config_labels is None and names is not None and names != spec.index_to_label:
            raise RuntimeError(f"{spec.name}: config nomeia {names}, diverge do mapa declarado {spec.index_to_label}")
        if sorted(spec.index_to_label) != sorted(LABELS):
            raise RuntimeError(f"{spec.name}: mapa {spec.index_to_label} não é permutação de {LABELS}")
        self.config_id2label = {str(key): str(value) for key, value in self.model.config.id2label.items()}
        # coluna do modelo -> coluna do app
        self.columns = [LABEL2ID[label] for label in spec.index_to_label]

    def predict(self, pairs: list[tuple[str, str]], batch_size: int = 32, max_length: int = 512):
        """Probabilidades ``(n, 3)`` na ordem do app (entailment, neutral, contradiction)."""

        import numpy as np

        torch = self.torch
        output = np.zeros((len(pairs), 3), dtype=np.float32)
        order = sorted(range(len(pairs)), key=lambda index: len(pairs[index][0]) + len(pairs[index][1]))
        with torch.inference_mode():
            for start in range(0, len(order), batch_size):
                indices = order[start : start + batch_size]
                encoded = self.tokenizer(
                    [pairs[index][0] for index in indices],
                    [pairs[index][1] for index in indices],
                    padding=True,
                    truncation=True,
                    max_length=max_length,
                    return_tensors="pt",
                ).to(self.device)
                logits = self.model(**encoded).logits.float()
                probabilities = torch.softmax(logits, dim=-1).cpu().numpy()
                reordered = np.zeros_like(probabilities)
                reordered[:, self.columns] = probabilities
                output[indices] = reordered
        return output

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "model_id": self.spec.model_id,
            "revision": self.spec.revision,
            "weights_sha256": weight_files(self.spec.model_id, self.spec.revision),
            "config_id2label": self.config_id2label,
            "index_to_app_label": list(self.spec.index_to_label),
            "label_source": self.spec.label_source,
            "device": str(self.device),
            "load_seconds": round(self.load_seconds, 2),
        }


def probe(predict, name: str, strict: bool = True) -> dict[str, Any]:
    """Roda ``PROBES`` com ``predict(pairs) -> (n, 3)`` na ordem do app.

    ``strict`` (padrão) aborta se o mapa declarado errar qualquer sonda.
    """

    probabilities = predict([(premise, hypothesis) for premise, hypothesis, _ in PROBES])
    details = []
    for (premise, hypothesis, expected), row in zip(PROBES, probabilities):
        obtained = LABELS[int(max(range(3), key=lambda index: row[index]))]
        details.append(
            {
                "premise": premise,
                "hypothesis": hypothesis,
                "expected": expected,
                "obtained": obtained,
                "probabilities": {label: round(float(row[index]), 4) for index, label in enumerate(LABELS)},
            }
        )
    hits = sum(item["expected"] == item["obtained"] for item in details)
    result = {"model": name, "hits": hits, "total": len(PROBES), "confirmed": hits == len(PROBES), "details": details}
    if strict and not result["confirmed"]:
        failed = [f"{item['hypothesis']!r}: esperado {item['expected']}, obtido {item['obtained']}" for item in details if item["expected"] != item["obtained"]]
        raise RuntimeError(f"{name}: ordem de rótulos NÃO confirmada ({hits}/{len(PROBES)}): " + "; ".join(failed))
    return result
