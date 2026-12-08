#!/usr/bin/env python3
"""Corpus do domínio e utilidades comuns aos geradores de dados do NLI v2.

Usado por ``build_augmentations.py`` (aumento "fora do tema") e por
``teacher_silver.py``. Não roda sozinho.

- Fonte: respostas Tavily em cache, ``snapshots/search/*.json``, campo
  ``response.json.results[]`` (``url``, ``title``, ``content``; modo ``basic``,
  sem resposta LLM). Esses snapshots são as coletas do conjunto **dev**: o que
  for treinado a partir deles deixa o dev de ser cego para o NLI (ver README).
- Premissas: frases completas de ``content``; hipóteses: títulos limpos.
- Embeddings: ``sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2``
  (média dos tokens + L2, como a ``1_Pooling`` do modelo), carregado com
  ``transformers`` do cache local do HF numa revisão fixa, sem rede.
- Exclusões: snapshots inteiros cuja consulta corresponde a uma afirmação de
  ``--exclude-claims`` (JSONL com ``claim``/``text``..., ex.: o teste congelado),
  URLs de ``--exclude-urls`` (texto, uma por linha, ou JSONL; vale qualquer
  string ``http(s)://`` do JSON), textos protegidos (igualdade,
  substring longa e frase de >= 3 palavras, as mesmas regras do treino) e textos
  semanticamente próximos de um texto protegido (cosseno >= limiar).

PyTorch/transformers só são importados dentro de ``Embedder``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

NLI_V2_DIR = Path(__file__).resolve().parent
EVAL_DIR = NLI_V2_DIR.parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from train_nli_v2 import (  # noqa: E402
    PROTECTED_KEYS,
    TEST_CLAIMS,
    file_digest,
    normalize,
    normalize_url,
    phrase_form,
)

SEARCH_DIR = EVAL_DIR / "snapshots" / "search"
EMBEDDER_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
# Snapshot presente no cache HF local (o mesmo modelo que o app usa em Core ML).
EMBEDDER_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
EMBEDDER_MAX_LENGTH = 128  # max_seq_length do sentence_bert_config.json


def offline_hub() -> None:
    """Todos os modelos usados estão no cache; impede downloads e a conversão automática."""

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------

def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def read_url_list(path: Path) -> set[str]:
    """URLs a excluir: texto (uma por linha, ``#`` comenta) ou JSONL (qualquer string http(s))."""

    urls: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("{", "[")):
            for value in _strings(json.loads(line)):
                if value.startswith(("http://", "https://")):
                    urls.add(normalize_url(value))
        elif line.startswith(("http://", "https://")):
            urls.add(normalize_url(line))
        else:
            raise ValueError(f"{path}: linha não é URL nem JSON: {line[:80]!r}")
    return urls


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchResult:
    url: str
    url_key: str
    title: str
    content: str
    snapshot: str
    query: str


_QUERY_NOISE = re.compile(r"\b(checagem|verificação|fato|fake|news|falso|verdade|é verdade que)\b")


def _content_tokens(text: str) -> set[str]:
    return {token for token in phrase_form(text).split() if len(token) >= 4}


def claim_matcher(claims: Iterable[str]):
    """``match(query)``: a consulta corresponde a uma das afirmações?

    Verdadeiro se, sem palavras de checagem ("checagem", "falso"...), uma contém a
    outra por palavras inteiras, ou se as palavras de conteúdo (>= 4 letras) têm
    Jaccard >= 0,6. Serve para tirar do corpus todas as buscas feitas para o
    teste congelado, mesmo sem lista de URLs.
    """

    forms = []
    for claim in claims:
        form = " " + " ".join(phrase_form(claim).split()) + " "
        if form.strip():
            forms.append((form, _content_tokens(claim)))

    def match(query: str) -> bool:
        cleaned = " " + " ".join(_QUERY_NOISE.sub(" ", phrase_form(query)).split()) + " "
        tokens = _content_tokens(cleaned)
        for form, claim_tokens in forms:
            if cleaned.strip() and (form in cleaned or cleaned in form):
                return True
            union = tokens | claim_tokens
            if union and len(tokens & claim_tokens) / len(union) >= 0.6:
                return True
        return False

    return match


def load_search_results(
    search_dir: Path, exclude_urls: set[str], exclude_claims: Iterable[str] = ()
) -> tuple[list[SearchResult], dict[str, Any]]:
    files = sorted(search_dir.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"nenhum snapshot em {search_dir}")
    claims = list(exclude_claims)
    matches_claim = claim_matcher(claims) if claims else None
    results: list[SearchResult] = []
    corpus = hashlib.sha256()
    without_results = excluded = excluded_snapshots = 0
    for path in files:
        corpus.update(f"{path.name}:{file_digest(path)}\n".encode())
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        body = (snapshot.get("response") or {}).get("json")
        items = body.get("results") if isinstance(body, dict) else None
        if not items:
            without_results += 1
            continue
        query = str((snapshot.get("request") or {}).get("query") or "")
        if matches_claim is not None and matches_claim(query):
            excluded_snapshots += 1
            continue
        for item in items:
            url = str(item.get("url") or "")
            key = normalize_url(url) if url else ""
            if key in exclude_urls:
                excluded += 1
                continue
            results.append(
                SearchResult(url, key, str(item.get("title") or ""), str(item.get("content") or ""), path.name, query)
            )
    return results, {
        "search_dir": str(search_dir),
        "files": len(files),
        "files_without_results": without_results,
        "corpus_sha256": corpus.hexdigest(),
        "results": len(results),
        "excluded_by_url": excluded,
        "excluded_snapshots_by_claim": excluded_snapshots,
        "exclude_claims": len(claims),
        "unique_urls": len({item.url_key for item in results}),
    }


# ---------------------------------------------------------------------------
# Frases e títulos
# ---------------------------------------------------------------------------

_ABBREVIATIONS = {
    "sr", "sra", "srta", "dr", "dra", "prof", "profa", "eng", "gen", "cel", "cap", "ten", "sgt", "dep", "sen",
    "gov", "pres", "av", "jr", "st", "nº", "art", "arts", "p", "pp", "vol", "ed", "ex", "aprox", "máx", "mín",
    "tel", "fig", "inc", "ltda", "obs", "pág", "cia", "vs", "op", "cit", "al", "et", "séc", "sto", "sta",
}
_BOUNDARY = re.compile(r"([.!?…]+)([\"”’»)\]]*)\s+(?=[\"“«(\[]?[A-ZÁÀÂÃÉÊÍÓÔÕÚÜÇ0-9])")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+|www\.\S+")
_DROP_LINE = re.compile(r"^(title|url source|published time|markdown content|source|fonte|foto|imagem|crédito)\s*:", re.I)
_BOILERPLATE = re.compile(
    r"leia (mais|também)|clique|assine|inscreva|compartilhe|publicidade|cookies?|javascript|newsletter|"
    r"foto:|imagem:|crédito|reprodução|atualizado em|publicado em|min de leitura|todos os direitos|"
    r"siga o|baixe o app|ative o|navegador",
    re.I,
)
_UPPER_START = re.compile(r"^[\"“«(]?[A-ZÁÀÂÃÉÊÍÓÔÕÚÜÇ0-9]")


def _clean_line(line: str) -> str:
    line = _MD_LINK.sub(r"\1", line)
    line = re.sub(r"^\s*(#+|[*•>-]+)\s*", "", line)
    line = line.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", line).strip()


def split_sentences(content: str) -> list[str]:
    """Frases de um trecho; linhas de markdown são fronteiras fortes; abreviações não cortam."""

    text = unicodedata.normalize("NFKC", content or "")
    sentences: list[str] = []
    for raw in re.split(r"[\r\n]+", text):
        if _DROP_LINE.match(raw.strip()):
            continue
        line = _clean_line(raw)
        if not line:
            continue
        start = 0
        for match in _BOUNDARY.finditer(line):
            before = line[start : match.start()].split()
            last = before[-1].lower().strip("\"“'(") if before else ""
            if match.group(1) == "." and (last in _ABBREVIATIONS or re.fullmatch(r"[a-zà-ü]", last, re.I)):
                continue
            sentences.append(line[start : match.end(2)].strip())
            start = match.end()
        sentences.append(line[start:].strip())
    return [sentence for sentence in sentences if sentence]


def is_good_sentence(sentence: str) -> bool:
    """Frase-premissa completa e limpa (descarta trechos cortados, perguntas e menus)."""

    words = sentence.split()
    if not 6 <= len(words) <= 60 or not 30 <= len(sentence) <= 350:
        return False
    if not re.search(r"[.!][\"”’»)]*$", sentence) or "..." in sentence or "…" in sentence:
        return False
    if not _UPPER_START.match(sentence) or _URL.search(sentence) or _BOILERPLATE.search(sentence):
        return False
    if any(mark in sentence for mark in ("|", "©", "@", "#", "{", "}", "=", "<", ">")):
        return False
    visible = sentence.replace(" ", "")
    if sum(char.isalpha() for char in visible) < 0.75 * len(visible):
        return False
    lower_words = sum(1 for word in words if len(word) >= 3 and word.isalpha() and word.islower())
    upper_words = sum(1 for word in words if len(word) >= 3 and word.isupper())
    return lower_words >= 3 and upper_words <= len(words) // 4


_SITE_SPLIT = re.compile(r"\s+[|–—•·-]\s+")
_TITLE_JUNK = re.compile(r"página \d|\d{1,2}/\d{1,2}/\d{2,4}|atualizad[oa] em|publicad[oa]s? em|edição n", re.I)
_TITLE_TAIL = re.compile(
    r"[;,:.]?\s*\b(relembre|veja( (o|os|as|a) .*)?|entenda|assista|confira|saiba mais|leia|fotos?|vídeos?|ouça)\s*$",
    re.I,
)


def clean_title(title: str) -> str | None:
    """Manchete sem nome do site; ``None`` se truncada, pergunta, ambígua ou curta demais."""

    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", title or "")).strip()
    if not text or text.endswith(("...", "…")):
        return None
    text = re.sub(r"\s+-\s+notícias em .*$", "", text)
    parts = _SITE_SPLIT.split(text)
    if len(parts) > 1:
        main = max(parts, key=lambda part: len(part.split()))
        if any(len(part.split()) > 5 for part in parts if part is not main):
            return None  # separador dentro da manchete: não dá para saber o que é site
        text = main.strip()
    text = _TITLE_TAIL.sub("", text).strip(" ;,:-–—")
    words = text.split()
    if not 4 <= len(words) <= 25 or text.endswith(("...", "…")) or "?" in text or "|" in text:
        return None
    if _URL.search(text) or _TITLE_JUNK.search(text):
        return None
    visible = text.replace(" ", "")
    if sum(char.isalpha() for char in visible) < 0.6 * len(visible) or not _UPPER_START.match(text):
        return None
    if sum(1 for word in words if len(word) > 3 and word.isupper()) > len(words) // 2:
        return None
    return text


@dataclass
class TextItem:
    text: str
    urls: set[str] = field(default_factory=set)
    snapshots: set[str] = field(default_factory=set)


def build_pools(results: list[SearchResult]) -> tuple[list[TextItem], list[TextItem], dict[str, int]]:
    """Frases (premissas) e títulos (hipóteses) únicos, com as URLs/consultas de origem."""

    sentences: dict[str, TextItem] = {}
    titles: dict[str, TextItem] = {}
    stats = {"sentences_seen": 0, "sentences_rejected": 0, "titles_seen": 0, "titles_rejected": 0}
    for result in results:
        for sentence in split_sentences(result.content):
            stats["sentences_seen"] += 1
            if not is_good_sentence(sentence):
                stats["sentences_rejected"] += 1
                continue
            item = sentences.setdefault(normalize(sentence), TextItem(sentence))
            item.urls.add(result.url_key)
            item.snapshots.add(result.snapshot)
        stats["titles_seen"] += 1
        title = clean_title(result.title)
        if title is None:
            stats["titles_rejected"] += 1
            continue
        item = titles.setdefault(normalize(title), TextItem(title))
        item.urls.add(result.url_key)
        item.snapshots.add(result.snapshot)
    stats["unique_sentences"] = len(sentences)
    stats["unique_titles"] = len(titles)
    return list(sentences.values()), list(titles.values()), stats


# ---------------------------------------------------------------------------
# Textos protegidos
# ---------------------------------------------------------------------------


def protected_texts(paths: Iterable[Path], keys: Iterable[str] = PROTECTED_KEYS) -> list[str]:
    """Textos protegidos na forma original (para embeddings), com as chaves de ``load_protected``."""

    keys = frozenset(keys)
    found: dict[str, str] = {}

    def walk(value: Any) -> Iterable[str]:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in keys and isinstance(item, str):
                    yield item
                else:
                    yield from walk(item)
        elif isinstance(value, list):
            for item in value:
                yield from walk(item)

    for path in paths:
        if not Path(path).exists():
            continue
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                for text in walk(json.loads(line)):
                    if normalize(text):
                        found.setdefault(normalize(text), text.strip())
    return [found[key] for key in sorted(found)]


# Chaves que identificam a afirmação (e a frase verdadeira de origem de um item falso)
# para reconhecer buscas feitas para ela.
CLAIM_KEYS = frozenset({"claim", "from"})


def claim_texts(paths: Iterable[Path]) -> list[str]:
    """Afirmações (``claim`` e ``perturbation.from``) dos arquivos, para ``load_search_results``."""

    return protected_texts(paths, CLAIM_KEYS)


def test_exclusions(path: Path = TEST_CLAIMS) -> tuple[set[str], list[str], dict[str, Any]]:
    """URLs e afirmações do teste congelado, sempre fora do corpus (falha fechada se faltar o arquivo).

    As URLs são todas as strings http(s) do arquivo, o que inclui ``evidence_url`` e
    ``perturbation.source_url``; resultados dessas páginas não viram premissa nem
    hipótese. As afirmações tiram snapshots inteiros cuja consulta corresponde a
    uma delas.
    """

    if not path.is_file():
        raise FileNotFoundError(f"teste congelado ausente: {path}")
    urls = read_url_list(path)
    claims = claim_texts([path])
    return urls, claims, {"path": str(path), "sha256": file_digest(path), "urls": len(urls), "claims": len(claims)}


def text_is_protected(text: str, exact: set[str], long_texts: list[str], phrases: re.Pattern[str] | None) -> bool:
    """As mesmas regras de ``train_nli_v2.is_protected``, para um texto isolado."""

    normalized = normalize(text)
    if normalized in exact or any(protected in normalized for protected in long_texts):
        return True
    return bool(phrases is not None and phrases.search(phrase_form(text)))


def excluded_page_texts(
    search_dir: Path, exclude_urls: set[str] | frozenset[str], exclude_claims: Iterable[str] = ()
) -> set[str]:
    """Frases e títulos (normalizados) das páginas excluídas e das buscas excluídas.

    Uma frase ou um título que aparece numa página excluída (ou num snapshot feito
    para uma afirmação excluída) sai do corpus mesmo que se repita em outra página:
    nenhum par pode vir de uma página ou busca protegida.
    """

    claims = list(exclude_claims)
    matches_claim = claim_matcher(claims) if claims else None
    if not exclude_urls and matches_claim is None:
        return set()
    results: list[SearchResult] = []
    for path in sorted(Path(search_dir).glob("*.json")):
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        body = (snapshot.get("response") or {}).get("json")
        items = body.get("results") if isinstance(body, dict) else None
        query = str((snapshot.get("request") or {}).get("query") or "")
        whole_snapshot = matches_claim is not None and matches_claim(query)
        for item in items or []:
            url = str(item.get("url") or "")
            key = normalize_url(url) if url else ""
            if whole_snapshot or key in exclude_urls:
                results.append(
                    SearchResult(url, key, str(item.get("title") or ""), str(item.get("content") or ""), path.name, query)
                )
    sentences, titles, _ = build_pools(results)
    return {normalize(item.text) for item in sentences + titles}


def drop_texts(items: list[TextItem], texts: set[str]) -> tuple[list[TextItem], int]:
    kept = [item for item in items if normalize(item.text) not in texts]
    return kept, len(items) - len(kept)


def drop_protected_items(
    items: list[TextItem],
    exact: set[str],
    long_texts: list[str],
    phrases: re.Pattern[str] | None,
) -> tuple[list[TextItem], int]:
    kept = [item for item in items if not text_is_protected(item.text, exact, long_texts, phrases)]
    return kept, len(items) - len(kept)


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


def pick_device(requested: str = "auto"):
    import torch

    if requested == "auto":
        return torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    return torch.device(requested)


class Embedder:
    """MiniLM multilíngue (média + L2). ``encode`` devolve ``float32`` normalizado."""

    def __init__(self, device: str = "auto", batch_size: int = 64):
        import torch
        from transformers import AutoModel, AutoTokenizer

        self.torch = torch
        self.device = pick_device(device)
        self.batch_size = batch_size
        self.tokenizer = AutoTokenizer.from_pretrained(EMBEDDER_ID, revision=EMBEDDER_REVISION)
        self.model = AutoModel.from_pretrained(EMBEDDER_ID, revision=EMBEDDER_REVISION).eval().to(self.device)

    def encode(self, texts: list[str]):
        import numpy as np

        torch = self.torch
        output = np.zeros((len(texts), self.model.config.hidden_size), dtype=np.float32)
        order = sorted(range(len(texts)), key=lambda index: len(texts[index]))
        with torch.inference_mode():
            for start in range(0, len(order), self.batch_size):
                indices = order[start : start + self.batch_size]
                encoded = self.tokenizer(
                    [texts[index] for index in indices],
                    padding=True,
                    truncation=True,
                    max_length=EMBEDDER_MAX_LENGTH,
                    return_tensors="pt",
                ).to(self.device)
                hidden = self.model(**encoded).last_hidden_state
                mask = encoded["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(1) / mask.sum(1).clamp(min=1e-9)
                output[indices] = torch.nn.functional.normalize(pooled, dim=-1).float().cpu().numpy()
        return output


def cosine_matrix(left, right) -> Any:
    """``left @ right.T`` (vetores L2) que falha fechado se aparecer NaN/inf.

    O numpy 2.x com Accelerate no macOS levanta flags de ponto flutuante espúrias
    no ``matmul`` ("divide by zero", "overflow") mesmo com entradas finitas e
    resultado correto (conferido contra float64: diferença < 1e-5). As flags
    ficam silenciadas; o resultado é verificado explicitamente.
    """

    import numpy as np

    with np.errstate(all="ignore"):
        product = left @ right.T
    if not np.isfinite(product).all():
        raise RuntimeError("similaridade não finita: embeddings inválidos")
    return product


def max_similarity(embeddings, reference) -> Any:
    """Maior cosseno de cada linha de ``embeddings`` contra ``reference`` (ambos L2)."""

    import numpy as np

    if len(reference) == 0 or len(embeddings) == 0:
        return np.full(len(embeddings), -1.0, dtype=np.float32)
    return cosine_matrix(embeddings, reference).max(axis=1)
