#!/usr/bin/env python3
"""Aumentos do NLI v2 com rótulo garantido por construção (nenhum LLM, nenhum modelo NLI).

Cinco famílias, cada uma atacando uma falha medida no NLI atual:

(a) ``offtopic`` → neutral ("frase fora do tema vira contradição alta").
    Premissa = frase completa de ``content`` dos snapshots Tavily em cache;
    hipótese = título de **outro** resultado (outra URL e outra consulta) com
    cosseno < ``--offtopic-max-cos`` (0,15) no MiniLM multilíngue. Até 20 mil.

(b) ``rumor`` (boato citado por checagem é lido como apoio). Hipóteses ``h``
    curtas e declarativas dos pares **entailment** do treino (PLUE, 2mil7,
    InferBR, já filtrados como no treino). Premissa = moldura + ``h``;
    hipótese = ``h``:

    - "É falso que h", "Não é verdade que h", "Checadores desmentem que h" →
      contradiction (a premissa afirma que h é falsa);
    - "Circula nas redes que h", "Um vídeo afirma que h", "Segundo publicações
      nas redes sociais, h" → neutral (a premissa só relata quem afirma h).

    Controles contra atalho (``--rumor-control-share``, 20 %): "É verdade que
    h"/"Checadores confirmam que h" → entailment (``rumor_control_entailment``) e
    moldura de desmentido com hipótese de **outro** ``h`` sem palavra de
    conteúdo em comum → neutral (``rumor_control_mismatch``). Sem eles o modelo
    poderia aprender "começa com É falso que → contradiction". Até 10 mil no total.

(c) ``number_swap`` → contradiction (sobreposição lexical vira entailment).
    Pares entailment cujo único número (em algarismos) da hipótese aparece uma
    única vez na premissa: troca-se o número da hipótese por outro do mesmo
    formato que não aparece na premissa. Pula contextos monótonos ("mais de",
    "até", "desde", "cerca de", faixas...) e números de nomes ("Boeing 737",
    "Lei 8.666") ou que identificam a entidade ("a primária de 2000", "os 40 por
    cento mais ricos", "5 U.S.C."), onde a troca muda o referente e não garante
    contradição. Até 5 mil.

(d) ``discussion`` → neutral (frase que discute h sem afirmá-la vira apoio).
    Mesmo conjunto de ``h`` de (b), sem repetir os usados lá: "Tome como exemplo
    a teoria de que h", "Os defensores dessa ideia dizem que h", "Há quem diga
    que h", "Discute-se a hipótese de que h", "À primeira vista, parece que h" e
    aparência ("X é Y" → premissa "X parece Y"; ``discussion_appearance``). Até 2 mil.

(e) ``role_swap`` (troca de papéis, estilo HANS: sobreposição lexical total vira
    entailment). Frases sintéticas com entidades genéricas (pessoas, times,
    países; nunca textos do dev/teste):

    - relação de evento ("X venceu Y", "X criticou Y"...) com os papéis trocados
      ("Y venceu X", ou "X foi vencido por Y") → neutral: as duas podem valer em
      ocasiões diferentes;
    - controle: voz passiva que preserva os papéis ("Y foi vencido por X") →
      entailment (``role_swap_control_passive``);
    - relação de ordem estrita ("X é mais velha que Y", "X terminou à frente de
      Y") com os papéis trocados → contradiction (``role_order_swap``), e a
      relação inversa ("Y é mais novo que X") → entailment
      (``role_order_converse``). Até 3 mil no total.

Garantias: seed fixa; o conjunto de treino gold vem de
``train_nli_v2.build_datasets`` (mesma seed, filtros de protegidos e hold-outs,
então nada de PLUE dev/hold-out entra aqui); deduplicação por par normalizado,
sem colidir com pares gold; textos protegidos (padrões: regressões, dev e o teste
congelado ``data/test_claims.jsonl``, inclusive ``evidence_quote`` e
``perturbation.from``; ``--protected`` soma arquivos) e textos semanticamente
próximos deles ficam fora. Em (a), o teste sai sempre também por URL (páginas de
``evidence_url``/``perturbation.source_url``) e por busca (snapshots feitos para
as suas afirmações); ``--exclude-urls`` e ``--exclude-claims`` somam outros
arquivos.

Saída: ``nli_v2/build/augment/augment.jsonl`` (``premise``, ``hypothesis``,
``label``, ``kind``, ``template``, ``origin``) e ``augment_stats.json``.

Uso (a partir de ``evaluation/``)::

    uv run --project nli_v2 python nli_v2/build_augmentations.py
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

NLI_V2_DIR = Path(__file__).resolve().parent
EVAL_DIR = NLI_V2_DIR.parent
for _path in (EVAL_DIR, NLI_V2_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import train_nli_v2 as nli  # noqa: E402
from train_nli_v2 import ID2LABEL, LABEL2ID, Example, file_digest, normalize, pair_key, save_json  # noqa: E402

DEFAULT_OUTPUT_DIR = NLI_V2_DIR / "build" / "augment"

# ---------------------------------------------------------------------------
# (b) molduras de boato
# ---------------------------------------------------------------------------

CONTRADICTION_TEMPLATES = ("É falso que {h}", "Não é verdade que {h}", "Checadores desmentem que {h}")
NEUTRAL_TEMPLATES = ("Circula nas redes que {h}", "Um vídeo afirma que {h}", "Segundo publicações nas redes sociais, {h}")
ENTAILMENT_CONTROL_TEMPLATES = ("É verdade que {h}", "Checadores confirmam que {h}")
# (d) a frase discute h sem afirmá-la.
DISCUSSION_TEMPLATES = (
    "Tome como exemplo a teoria de que {h}",
    "Os defensores dessa ideia dizem que {h}",
    "Há quem diga que {h}",
    "Discute-se a hipótese de que {h}",
    "À primeira vista, parece que {h}",
)
TEMPLATE_LABELS: dict[str, str] = {
    **{template: "contradiction" for template in CONTRADICTION_TEMPLATES},
    **{template: "neutral" for template in NEUTRAL_TEMPLATES},
    **{template: "entailment" for template in ENTAILMENT_CONTROL_TEMPLATES},
    **{template: "neutral" for template in DISCUSSION_TEMPLATES},
}

# Palavras que, no início de h, quase sempre são minúsculas no meio da frase.
FUNCTION_WORDS = frozenset(
    """
    o a os as um uma uns umas este esta estes estas esse essa esses essas aquele aquela aqueles aquelas
    isto isso aquilo ele ela eles elas alguém ninguém algum alguma alguns algumas nenhum nenhuma todo toda
    todos todas tudo nada cada muitos muitas muito muita poucos poucas vários várias outro outra outros
    outras há houve existe existem existia existiam não nem mais menos quase apenas somente só também ainda
    já sempre nunca lá aqui ali hoje ontem amanhã em no na nos nas de do da dos das para por pelo pela pelos
    pelas com sem sob sobre entre após durante depois antes quando se que como onde seu sua seus suas certo
    certa certos certas ambos ambas qualquer quaisquer
    """.split()
)
# 1ª/2ª pessoa não combinam com "Circula nas redes que ..." e mudam de referente.
PERSONAL_PRONOUNS = frozenset(
    "eu me mim comigo meu minha meus minhas nós conosco nosso nossa nossos nossas você vocês tu te ti contigo teu tua teus tuas vos".split()
)
_WORD = re.compile(r"\w+")


def case_stats(texts: Iterable[str]) -> dict[str, tuple[int, int]]:
    """Para cada palavra, (ocorrências minúsculas, ocorrências capitalizadas) fora do início da frase."""

    lower: Counter[str] = Counter()
    capital: Counter[str] = Counter()
    for text in texts:
        for word in _WORD.findall(text)[1:]:
            if word.islower():
                lower[word] += 1
            elif word[0].isupper() and not word.isupper():
                capital[word.lower()] += 1
    return {word: (lower[word], capital[word]) for word in set(lower) | set(capital)}


def decapitalize(text: str, stats: dict[str, tuple[int, int]]) -> str:
    """Minúscula na primeira palavra de h, exceto nome próprio ou sigla (decidido pelo corpus)."""

    match = re.match(r"^(\W*)(\w+)(.*)$", text, re.S)
    if not match:
        return text
    prefix, word, rest = match.groups()
    if word.islower() or (word.isupper() and len(word) > 1) or word[1:] != word[1:].lower():
        return text  # já minúscula, sigla ("EUA") ou caixa mista ("McDonald")
    lowered = word.lower()
    lower_count, capital_count = stats.get(lowered, (0, 0))
    if lowered in FUNCTION_WORDS or lower_count > capital_count:
        return prefix + word[0].lower() + word[1:] + rest
    return text


def render_template(template: str, hypothesis: str, stats: dict[str, tuple[int, int]]) -> str:
    """Encaixa h na moldura com a caixa certa e um único ponto final."""

    core = hypothesis.strip().rstrip(" .!")
    return template.format(h=decapitalize(core, stats)) + "."


def rumor_example(template: str, hypothesis: str, stats: dict[str, tuple[int, int]]) -> tuple[str, str, str]:
    """(premissa, hipótese, rótulo) de uma moldura; o rótulo vem da moldura, nunca de modelo."""

    return render_template(template, hypothesis, stats), hypothesis.strip(), TEMPLATE_LABELS[template]


def is_short_declarative(hypothesis: str, max_words: int = 14) -> bool:
    text = hypothesis.strip()
    words = text.split()
    if not 3 <= len(words) <= max_words:
        return False
    if not re.match(r"^[A-ZÁÀÂÃÉÊÍÓÔÕÚÜÇ]", text) or re.search(r"[?!:;\"“”«»()\[\]…]|\.\.", text):
        return False
    if not re.search(r"[\w.]$", text) or re.match(r"^(Não|Nem|Sim)\b", text):
        return False
    tokens = [token.lower() for token in _WORD.findall(text)]
    return not any(token in PERSONAL_PRONOUNS for token in tokens) and any(token.isalpha() for token in tokens)


def content_words(text: str) -> set[str]:
    return {token for token in (word.lower() for word in _WORD.findall(text)) if len(token) >= 4}


# ---------------------------------------------------------------------------
# (c) troca de número
# ---------------------------------------------------------------------------

NUMBER = re.compile(r"(?<![\w.,:/$-])(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d+))?(?![\w:/-]|[.,]\d)")
MONTHS = (
    "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()
)
_MONOTONE_BEFORE = re.compile(
    r"(\b(mais|menos)\s+(de|do\s+que|que)|\b(pelo|ao)\s+menos|\bno\s+(mínimo|máximo)|\b(cerca|perto|acima|abaixo|além|"
    r"antes|depois|a\s+partir|por\s+volta|em\s+torno|dentro)\s+de|\b(aproximadamente|quase|até|desde|após|entre|"
    r"apenas|só|somente|ultrapass\w*|exced\w*|superior\s+a|inferior\s+a|uns|umas|mínimo|máximo|aprox\.?|"
    r"n[º°o]\.?|número|nr\.?|lei|artigo|art\.?|capítulo|página|rodovia|versão|modelo|top|sub)|[<>≤≥~+±])\s*$",
    re.I,
)
_MONOTONE_AFTER = re.compile(r"^\s*(ou\s+(mais|menos)|e\s+poucos|a\s+mais|a\s+menos|\+|°|(a|e|-|–|ou)\s*\d)", re.I)


# Número que identifica *qual* entidade ("a primária de 2000", "os 40 por cento
# mais ricos", "5 U.S.C."): trocá-lo muda o referente e o par vira neutral, não
# contradiction. Também faixas ("280-300", "entre 280 e 300") e décadas. "o"/"a"/"à(s)" ficam de
# fora: antes de número são quase sempre preposição ("chegou a 3,5", "às 10").
_IDENTIFIER_BEFORE = re.compile(
    r"(\b(os|as|do|da|dos|das|no|na|nos|nas|aos|pelo|pela|pelos|pelas)|\d\s*(?:[-–]|\be\b|\ba\b|\bou\b|\baté\b)|\bdécadas?\s+de|"
    r"\bfaixa\s+de|\bedição\s+de|\btemporada\s+de|\bturma\s+de|\bcopa\s+de|\bséculo|\bseção|\bparágrafo|"
    r"\binciso|\bitem|\(|\bnúmero)\s*$",
    re.I,
)
_YEAR_OF = re.compile(r"\bde\s*$", re.I)
_CAPITAL_AFTER = re.compile(r"^\s+[A-ZÁÀÂÃÉÊÍÓÔÕÚÜÇ]")


def _is_year(token: str) -> bool:
    return token.isdigit() and len(token) == 4 and 1000 <= int(token) <= 2099


_CURRENCY_BEFORE = re.compile(r"(\b(US|R|U|C|A)\s*\$|\$|€|£|¥)\s*$")


def _before(text: str, match: re.Match[str]) -> str:
    """Até 40 caracteres antes do número, sem a moeda ("até US$ 400" → "até")."""

    return _CURRENCY_BEFORE.sub("", text[max(0, match.start() - 40) : match.start()])


def _identifier(text: str, match: re.Match[str]) -> bool:
    before = _before(text, match)
    if _IDENTIFIER_BEFORE.search(before) or _CAPITAL_AFTER.match(text[match.end() :]):
        return True
    return _is_year(match.group(0)) and bool(_YEAR_OF.search(before))


def _monotone(text: str, match: re.Match[str]) -> bool:
    before = _before(text, match)
    return bool(_MONOTONE_BEFORE.search(before) or _MONOTONE_AFTER.match(text[match.end() :]))


CURRENCY = frozenset({"r$", "us$", "u$", "$", "€", "£", "¥"})


def _name_context(text: str, match: re.Match[str]) -> bool:
    """Número logo após palavra capitalizada que não inicia a frase ("Boeing 737", "Apollo 11")."""

    words = text[: match.start()].split()
    if len(words) < 2:
        return False  # número no início ou depois da 1ª palavra ("Em 1990, ...")
    previous = words[-1].strip("\"“(«")
    return previous.lower() not in CURRENCY and previous[:1].isupper()


def _value(match: re.Match[str]) -> float:
    integer = match.group(1).replace(".", "")
    return float(f"{integer}.{match.group(2)}") if match.group(2) else float(integer)


def _random_like(token: str, rng: random.Random) -> str:
    """Mesmo formato (dígitos, separadores, casas): só os algarismos mudam; o 1º nunca é 0."""

    characters = []
    first = True
    for character in token:
        if character.isdigit():
            characters.append(str(rng.randint(1, 9)) if first else str(rng.randint(0, 9)))
            first = False
        else:
            characters.append(character)
    return "".join(characters)


def new_number(token: str, text: str, match: re.Match[str], rng: random.Random, forbidden: set[str]) -> str | None:
    """Outro número do mesmo formato e plausível (ano, dia do mês, porcentagem)."""

    after = text[match.end() :].lower()
    plain = token.isdigit()
    value = int(token) if plain else None
    candidates: list[str] | None = None
    if _is_year(token):
        candidates = [str(year) for year in range(max(1000, value - 40), min(2030, value + 40) + 1)]
    elif plain and re.match(r"^\s+de\s+(" + "|".join(MONTHS) + r")\b", after):
        candidates = [str(day) for day in range(2, 29)]
    elif plain and after.startswith(("%", " %", " por cento")) and value <= 100:
        candidates = [str(number) for number in range(2, 100)]
    elif plain and len(token) == 1:
        candidates = [str(number) for number in range(2, 10)]
    if candidates is not None:
        candidates = [candidate for candidate in candidates if candidate != token and candidate not in forbidden]
        return rng.choice(candidates) if candidates else None
    for _ in range(50):
        candidate = _random_like(token, rng)
        if candidate != token and candidate not in forbidden and candidate.lstrip("0") not in {"", "1"}:
            return candidate
    return None


def swap_number(premise: str, hypothesis: str, rng: random.Random) -> tuple[str, dict[str, str]] | None:
    """Hipótese com o número trocado (→ contradiction) ou ``None`` se a troca não garante o rótulo."""

    hypothesis_numbers = list(NUMBER.finditer(hypothesis))
    if len(hypothesis_numbers) != 1:
        return None
    match = hypothesis_numbers[0]
    token = match.group(0)
    if token.lstrip("0") in {"", "1"}:
        return None  # "1" mexe na concordância ("1 homem" → "6 homem")
    premise_numbers = list(NUMBER.finditer(premise))
    same = [item for item in premise_numbers if item.group(0) == token]
    if len(same) != 1:
        return None
    if _monotone(hypothesis, match) or _monotone(premise, same[0]):
        return None
    if _name_context(hypothesis, match) or _name_context(premise, same[0]):
        return None
    if _identifier(hypothesis, match) or _identifier(premise, same[0]):
        return None
    forbidden = {item.group(0) for item in premise_numbers}
    replacement = new_number(token, hypothesis, match, rng, forbidden)
    if replacement is None or replacement in premise:
        return None
    swapped = hypothesis[: match.start()] + replacement + hypothesis[match.end() :]
    return swapped, {"original": token, "replacement": replacement}


# ---------------------------------------------------------------------------
# (d) discussão / aparência
# ---------------------------------------------------------------------------

_COPULA = re.compile(r"\b(é|são|está|estão)\b")
APPEARANCE = {"é": "parece", "são": "parecem", "está": "parece estar", "estão": "parecem estar"}


def appearance_example(hypothesis: str) -> tuple[str, str, str] | None:
    """"X é Y" → ("X parece Y.", "X é Y.", neutral); ``None`` sem uma única cópula simples."""

    core = hypothesis.strip().rstrip(" .!")
    copulas = list(_COPULA.finditer(core))
    if len(copulas) != 1:
        return None
    match = copulas[0]
    subject, predicate = core[: match.start()].strip(), core[match.end() :].strip()
    if not subject or not predicate or len(predicate.split()) > 8 or re.search(r"\bnão\b", subject, re.I):
        return None
    return f"{subject} {APPEARANCE[match.group(1)]} {predicate}.", hypothesis.strip(), "neutral"


# ---------------------------------------------------------------------------
# (e) troca de papéis
# ---------------------------------------------------------------------------

# (forma, gênero, tipo). Entidades genéricas: nenhuma vem do dev ou do teste.
ENTITIES = (
    *[(name, gender, "person") for name, gender in (
        ("Ana", "f"), ("Bruno", "m"), ("Carla", "f"), ("Diego", "m"), ("Elisa", "f"), ("Fábio", "m"),
        ("Gabriela", "f"), ("Heitor", "m"), ("Isabel", "f"), ("Joaquim", "m"), ("Larissa", "f"),
        ("Marcos", "m"), ("Natália", "f"), ("Otávio", "m"), ("Paula", "f"), ("Renato", "m"),
        ("Sofia", "f"), ("Tiago", "m"), ("Vanessa", "f"), ("Wagner", "m"),
    )],
    *[(name, gender, "team") for name, gender in (
        ("o Flamengo", "m"), ("o Palmeiras", "m"), ("o Corinthians", "m"), ("o Grêmio", "m"),
        ("o Bahia", "m"), ("o Fortaleza", "m"), ("o Cruzeiro", "m"), ("o Santos", "m"), ("o Vasco", "m"),
        ("o Internacional", "m"), ("a Chapecoense", "f"), ("a Ponte Preta", "f"),
    )],
    *[(name, gender, "country") for name, gender in (
        ("o Brasil", "m"), ("a Argentina", "f"), ("o Chile", "m"), ("o Uruguai", "m"), ("o Peru", "m"),
        ("a Colômbia", "f"), ("o Paraguai", "m"), ("a Bolívia", "f"), ("o Equador", "m"),
        ("a Venezuela", "f"), ("o México", "m"), ("a França", "f"), ("a Alemanha", "f"), ("a Itália", "f"),
        ("o Japão", "m"),
    )],
)
# (verbo no pretérito, radical do particípio, tipos de entidade aceitos)
EVENT_VERBS = (
    ("venceu", "vencid", ("person", "team", "country")),
    ("derrotou", "derrotad", ("person", "team", "country")),
    ("eliminou", "eliminad", ("team", "country")),
    ("superou", "superad", ("person", "team", "country")),
    ("criticou", "criticad", ("person", "country")),
    ("elogiou", "elogiad", ("person",)),
    ("processou", "processad", ("person",)),
    ("contratou", "contratad", ("person",)),
    ("ajudou", "ajudad", ("person", "country")),
    ("visitou", "visitad", ("person",)),
    ("entrevistou", "entrevistad", ("person",)),
    ("convidou", "convidad", ("person",)),
    ("acusou", "acusad", ("person", "country")),
    ("apoiou", "apoiad", ("person", "country")),
)
EVENT_CONTEXTS = ("", " ontem", " na semana passada", " em março", " no ano passado")
# Ordem estrita: (relação, relação inversa, tipos). {g} concorda com o sujeito.
ORDER_RELATIONS = (
    ("é mais velh{g} que {y}", "é mais nov{g} que {y}", ("person",)),
    ("é mais alt{g} que {y}", "é mais baix{g} que {y}", ("person",)),
    ("terminou o campeonato à frente {de_y}", "terminou o campeonato atrás {de_y}", ("team",)),
    ("ficou acima {de_y} no ranking", "ficou abaixo {de_y} no ranking", ("team", "country")),
)


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]


def _contract(preposition: str, entity: str) -> str:
    """"de"/"por" + entidade com artigo: do/da, pelo/pela; nomes sem artigo ficam "de X"/"por X"."""

    article, _, rest = entity.partition(" ")
    if article in ("o", "a") and rest:
        joined = {"de": {"o": "do", "a": "da"}, "por": {"o": "pelo", "a": "pela"}}[preposition][article]
        return f"{joined} {rest}"
    return f"{preposition} {entity}"


def _participle(stem: str, gender: str) -> str:
    return stem + ("a" if gender == "f" else "o")


def role_swap_examples(x: tuple[str, str, str], y: tuple[str, str, str], verb: tuple[str, str, tuple[str, ...]], context: str):
    """Pares (premissa, hipótese, rótulo, kind) de uma relação de evento entre x e y."""

    (x_text, _, _), (y_text, y_gender, _) = x, y
    x_gender = x[1]
    word, stem, _ = verb
    premise = f"{_capitalize(x_text)} {word} {y_text}{context}."
    return [
        (premise, f"{_capitalize(y_text)} {word} {x_text}.", "neutral", "role_swap"),
        (premise, f"{_capitalize(x_text)} foi {_participle(stem, x_gender)} {_contract('por', y_text)}.", "neutral", "role_swap"),
        (premise, f"{_capitalize(y_text)} foi {_participle(stem, y_gender)} {_contract('por', x_text)}.", "entailment", "role_swap_control_passive"),
    ]


def role_order_examples(x: tuple[str, str, str], y: tuple[str, str, str], relation: tuple[str, str, tuple[str, ...]]):
    """Ordem estrita: troca de papéis → contradiction; relação inversa com os papéis trocados → entailment."""

    forward, converse, _ = relation

    def say(subject, other, template):
        gender = "a" if subject[1] == "f" else "o"
        return f"{_capitalize(subject[0])} " + template.format(g=gender, y=other[0], de_y=_contract("de", other[0])) + "."

    premise = say(x, y, forward)
    return [
        (premise, say(y, x, forward), "contradiction", "role_order_swap"),
        (premise, say(y, x, converse), "entailment", "role_order_converse"),
    ]


# ---------------------------------------------------------------------------
# Construção
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--seed", type=int, default=42, help="Também a seed do hold-out do treino (use a mesma do treino)")
    parser.add_argument("--data-dir", type=Path, default=nli.DEFAULT_DATA_DIR)
    parser.add_argument("--search-dir", type=Path, default=None, help="Padrão: evaluation/snapshots/search")
    parser.add_argument("--protected", type=Path, nargs="+", action="extend", default=None)
    parser.add_argument(
        "--exclude-urls",
        type=Path,
        help="URLs (texto ou JSONL) cujos resultados não entram em (a), além das do teste congelado",
    )
    parser.add_argument(
        "--exclude-claims",
        type=Path,
        nargs="+",
        action="extend",
        default=None,
        help="JSONL de afirmações: snapshots cuja consulta corresponde a uma delas ficam fora de (a) "
        "(as do teste congelado saem sempre)",
    )
    parser.add_argument("--no-inferbr", action="store_true", help="Não usar hipóteses do InferBR em (b)/(c)")
    parser.add_argument("--offtopic-max", type=int, default=20_000)
    parser.add_argument("--offtopic-max-cos", type=float, default=0.15)
    parser.add_argument("--offtopic-per-premise", type=int, default=3)
    parser.add_argument("--offtopic-per-title", type=int, default=12)
    parser.add_argument("--rumor-max", type=int, default=10_000)
    parser.add_argument("--rumor-control-share", type=float, default=0.2)
    parser.add_argument("--number-max", type=int, default=5_000)
    parser.add_argument("--discussion-max", type=int, default=2_000, help="(d) discussão/aparência; 0 desliga")
    parser.add_argument("--role-swap-max", type=int, default=3_000, help="(e) troca de papéis; 0 desliga")
    parser.add_argument(
        "--protected-max-cos",
        type=float,
        default=0.80,
        help="Frases/títulos com cosseno >= isto contra algum texto protegido ficam fora de (a)",
    )
    parser.add_argument("--device", default="auto")
    parser.add_argument("--skip-offtopic", action="store_true", help="Só (b) e (c), sem embeddings")
    args = parser.parse_args(argv)
    for path in [*(args.protected or []), *(args.exclude_claims or []), *([args.exclude_urls] if args.exclude_urls else [])]:
        if not path.is_file():
            parser.error(f"arquivo inexistente: {path}")
    if not 0 <= args.rumor_control_share < 1:
        parser.error("--rumor-control-share deve estar em [0, 1)")
    return args


def gold_training_data(args: argparse.Namespace) -> tuple[dict[str, Any], argparse.Namespace]:
    """Treino gold já filtrado, exatamente como ``train_nli_v2`` o monta (sem aumentos/silver)."""

    argv = ["--data-dir", str(args.data_dir), "--seed", str(args.seed)]
    if args.protected:
        argv += ["--protected", *map(str, args.protected)]
    if args.no_inferbr:
        argv.append("--no-inferbr")
    train_args = nli.parse_args(argv)
    return nli.build_datasets(train_args), train_args


class Collector:
    """Deduplica pares, evita colisão com o gold, com dev/hold-outs e com textos protegidos."""

    def __init__(self, gold: list[Example], blocked_premises: set[str], protected: tuple[set[str], list[str], Any]):
        self.seen = {pair_key(item.premise, item.hypothesis) for item in gold}
        self.blocked_premises = blocked_premises
        self.exact, self.long_texts, self.phrases = protected
        self.rows: list[dict[str, Any]] = []
        self.rejected: Counter[str] = Counter()

    def add(self, premise: str, hypothesis: str, label: str, kind: str, **extra: Any) -> bool:
        key = pair_key(premise, hypothesis)
        example = Example(premise, hypothesis, LABEL2ID[label], f"aug_{kind}")
        if key in self.seen:
            self.rejected[f"{kind}:duplicate"] += 1
            return False
        if normalize(premise) in self.blocked_premises:
            self.rejected[f"{kind}:eval_premise"] += 1
            return False
        if nli.is_protected(example, self.exact, self.long_texts, self.phrases):
            self.rejected[f"{kind}:protected"] += 1
            return False
        self.seen.add(key)
        self.rows.append({"premise": premise, "hypothesis": hypothesis, "label": label, "kind": kind, **extra})
        return True


def build_rumor(entailment: list[Example], collector: Collector, args, rng: random.Random, stats: dict[str, tuple[int, int]]):
    pool: dict[str, Example] = {}
    for item in entailment:
        if is_short_declarative(item.hypothesis):
            pool.setdefault(normalize(item.hypothesis), item)
    candidates = list(pool.values())
    rng.shuffle(candidates)
    total = args.rumor_max
    controls = round(total * args.rumor_control_share)
    entail_controls = controls // 2
    mismatch_controls = controls - entail_controls
    core = total - controls
    plan = (
        _take(core // 2, CONTRADICTION_TEMPLATES, "rumor")
        + _take(core - core // 2, NEUTRAL_TEMPLATES, "rumor")
        + _take(entail_controls, ENTAILMENT_CONTROL_TEMPLATES, "rumor_control_entailment")
        + _take(mismatch_controls, CONTRADICTION_TEMPLATES, "rumor_control_mismatch")
    )
    rng.shuffle(plan)
    iterator = iter(candidates)
    added = Counter()
    for template, kind in plan:
        for item in iterator:
            premise, hypothesis, label = rumor_example(template, item.hypothesis, stats)
            origin = {"source": item.source, "original_premise": item.premise}
            if kind == "rumor_control_mismatch":
                other = _unrelated(item, candidates, rng)
                if other is None:
                    continue
                hypothesis, label = other.hypothesis.strip(), "neutral"
                origin["hypothesis_source"] = other.source
            if collector.add(premise, hypothesis, label, kind, template=template, origin=origin):
                added[(kind, template, label)] += 1
                break
        else:
            break
    return {
        "pool_short_declarative_hypotheses": len(candidates),
        "added": {f"{kind}|{template}|{label}": count for (kind, template, label), count in sorted(added.items())},
    }


def _take(count: int, templates: tuple[str, ...], kind: str) -> list[tuple[str, str]]:
    """``count`` moldas distribuídas igualmente entre ``templates``."""

    return [(templates[index % len(templates)], kind) for index in range(count)]


def _unrelated(item: Example, candidates: list[Example], rng: random.Random) -> Example | None:
    words = content_words(item.hypothesis)
    for _ in range(50):
        other = candidates[rng.randrange(len(candidates))]
        if other is not item and not (words & content_words(other.hypothesis)):
            return other
    return None


def build_number_swaps(entailment: list[Example], collector: Collector, args, rng: random.Random) -> dict[str, Any]:
    eligible = [item for item in entailment if NUMBER.search(item.hypothesis)]
    rng.shuffle(eligible)
    added = Counter()
    skipped = 0
    for item in eligible:
        if sum(added.values()) >= args.number_max:
            break
        swapped = swap_number(item.premise, item.hypothesis, rng)
        if swapped is None:
            skipped += 1
            continue
        hypothesis, change = swapped
        if collector.add(item.premise, hypothesis, "contradiction", "number_swap", origin={"source": item.source, **change, "original_hypothesis": item.hypothesis}):
            added[item.source] += 1
    return {"entailment_with_number": len(eligible), "skipped_unsafe": skipped, "added_by_source": dict(sorted(added.items()))}


def build_discussion(entailment: list[Example], collector: Collector, args, rng: random.Random, stats) -> dict[str, Any]:
    """(d): molduras de discussão e aparência com ``h`` que (b) não usou."""

    used = {normalize(row["hypothesis"]) for row in collector.rows if row["kind"].startswith("rumor")}
    pool: dict[str, Example] = {}
    for item in entailment:
        key = normalize(item.hypothesis)
        if key not in used and is_short_declarative(item.hypothesis):
            pool.setdefault(key, item)
    candidates = list(pool.values())
    rng.shuffle(candidates)
    appearance = round(args.discussion_max * 0.25)
    plan = _take(args.discussion_max - appearance, DISCUSSION_TEMPLATES, "discussion") + [("X parece Y", "discussion_appearance")] * appearance
    rng.shuffle(plan)
    iterator = iter(candidates)
    added = Counter()
    for template, kind in plan:
        for item in iterator:
            if kind == "discussion_appearance":
                example = appearance_example(item.hypothesis)
                if example is None:
                    continue
            else:
                example = rumor_example(template, item.hypothesis, stats)
            premise, hypothesis, label = example
            if collector.add(premise, hypothesis, label, kind, template=template, origin={"source": item.source}):
                added[(kind, template, label)] += 1
                break
        else:
            break
    return {
        "pool_unused_short_declaratives": len(candidates),
        "added": {f"{kind}|{template}|{label}": count for (kind, template, label), count in sorted(added.items())},
    }


def build_role_swaps(collector: Collector, args, rng: random.Random) -> dict[str, Any]:
    """(e): metade relação de evento (troca → neutral, passiva → entailment), um quarto ordem estrita."""

    if args.role_swap_max <= 0:
        return {"added": {}}
    by_type: dict[str, list[tuple[str, str, str]]] = {}
    for entity in ENTITIES:
        by_type.setdefault(entity[2], []).append(entity)
    targets = {
        "role_swap": round(args.role_swap_max * 0.5),
        "role_swap_control_passive": round(args.role_swap_max * 0.25),
        "role_order_swap": round(args.role_swap_max * 0.125),
    }
    targets["role_order_converse"] = args.role_swap_max - sum(targets.values())
    added = Counter()
    attempts = 0
    while any(added[kind] < target for kind, target in targets.items()) and attempts < args.role_swap_max * 50:
        attempts += 1
        if added["role_swap"] < targets["role_swap"] or added["role_swap_control_passive"] < targets["role_swap_control_passive"]:
            verb = rng.choice(EVENT_VERBS)
            kind_of = rng.choice(verb[2])
            x, y = rng.sample(by_type[kind_of], 2)
            examples = role_swap_examples(x, y, verb, rng.choice(EVENT_CONTEXTS))
        else:
            relation = rng.choice(ORDER_RELATIONS)
            kind_of = rng.choice(relation[2])
            x, y = rng.sample(by_type[kind_of], 2)
            examples = role_order_examples(x, y, relation)
        rng.shuffle(examples)
        for premise, hypothesis, label, kind in examples:
            if added[kind] >= targets[kind]:
                continue
            if collector.add(premise, hypothesis, label, kind, template=kind, origin={"source": "sintético"}):
                added[kind] += 1
    return {"targets": targets, "added": dict(sorted(added.items())), "attempts": attempts}


def build_offtopic(collector: Collector, args, rng: random.Random, protected) -> dict[str, Any]:
    import numpy as np

    import domain_pairs as dp

    # O teste congelado sai sempre: páginas citadas (evidence_url, perturbation.source_url)
    # e buscas feitas para as afirmações dele; --exclude-urls/--exclude-claims somam.
    test_urls, test_claims, test_report = dp.test_exclusions()
    protected_urls, _ = nli.load_protected_urls(args.protected_paths)
    exclude = set(protected_urls) | test_urls | (dp.read_url_list(args.exclude_urls) if args.exclude_urls else set())
    claims = test_claims + dp.claim_texts(args.exclude_claims or [])
    search_dir = args.search_dir or dp.SEARCH_DIR
    results, corpus = dp.load_search_results(search_dir, exclude, claims)
    sentences, titles, pool_stats = dp.build_pools(results)
    excluded_texts = dp.excluded_page_texts(search_dir, exclude, claims)
    sentences, sentences_from_excluded_pages = dp.drop_texts(sentences, excluded_texts)
    titles, titles_from_excluded_pages = dp.drop_texts(titles, excluded_texts)
    exact, long_texts, phrases = protected
    sentences, dropped_sentences = dp.drop_protected_items(sentences, exact, long_texts, phrases)
    titles, dropped_titles = dp.drop_protected_items(titles, exact, long_texts, phrases)
    embedder = dp.Embedder(args.device)
    sentence_vectors = embedder.encode([item.text for item in sentences])
    title_vectors = embedder.encode([item.text for item in titles])
    protected_vectors = embedder.encode(dp.protected_texts(args.protected_paths))
    near_sentences = dp.max_similarity(sentence_vectors, protected_vectors) >= args.protected_max_cos
    near_titles = dp.max_similarity(title_vectors, protected_vectors) >= args.protected_max_cos
    keep_s = np.flatnonzero(~near_sentences)
    keep_t = np.flatnonzero(~near_titles)
    similarity = dp.cosine_matrix(sentence_vectors[keep_s], title_vectors[keep_t])

    order = list(range(len(keep_s)))
    rng.shuffle(order)
    title_uses: Counter[int] = Counter()
    added = 0
    cosines: list[float] = []
    for row in order:
        if added >= args.offtopic_max:
            break
        sentence = sentences[keep_s[row]]
        candidates = np.flatnonzero(similarity[row] < args.offtopic_max_cos)
        rng.shuffle(candidates := list(candidates))
        taken = 0
        for column in candidates:
            if taken >= args.offtopic_per_premise or added >= args.offtopic_max:
                break
            title = titles[keep_t[column]]
            if title_uses[column] >= args.offtopic_per_title:
                continue
            if title.urls & sentence.urls or title.snapshots & sentence.snapshots:
                continue
            cosine = float(similarity[row, column])
            origin = {
                "premise_urls": sorted(sentence.urls),
                "hypothesis_urls": sorted(title.urls),
                "cosine": round(cosine, 4),
            }
            if collector.add(sentence.text, title.text, "neutral", "offtopic", origin=origin):
                title_uses[column] += 1
                taken += 1
                added += 1
                cosines.append(cosine)
    return {
        "test_set_exclusions": test_report,
        "excluded_urls": len(exclude),
        "excluded_same_text_as_excluded_pages": {
            "sentences": sentences_from_excluded_pages,
            "titles": titles_from_excluded_pages,
        },
        "corpus": corpus,
        "pools": pool_stats,
        "excluded_protected_exact_or_phrase": {"sentences": dropped_sentences, "titles": dropped_titles},
        "excluded_protected_similarity": {
            "threshold": args.protected_max_cos,
            "sentences": int(near_sentences.sum()),
            "titles": int(near_titles.sum()),
        },
        "premises_available": int(len(keep_s)),
        "titles_available": int(len(keep_t)),
        "embedder": {"id": dp.EMBEDDER_ID, "revision": dp.EMBEDDER_REVISION, "device": str(embedder.device)},
        "added": added,
        "cosine_max_observed": max(cosines) if cosines else None,
        "distinct_premises": len({row["premise"] for row in collector.rows if row["kind"] == "offtopic"}),
        "distinct_hypotheses": len({row["hypothesis"] for row in collector.rows if row["kind"] == "offtopic"}),
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.perf_counter()
    args.output_dir = args.output_dir.resolve()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    data, train_args = gold_training_data(args)
    gold = [item for item in data["train"] if not item.source.startswith("aug") and item.source != nli.SILVER_SOURCE]
    entailment = [item for item in gold if item.label == LABEL2ID["entailment"]]
    evaluation_sets = data["dev"] + data["heldout"] + data["heldout_inferbr"]
    exact, long_texts, protected_report = nli.load_protected(train_args.protected)
    args.protected_paths = train_args.protected
    protected = (exact, long_texts, nli.protected_phrase_pattern(exact))
    collector = Collector(gold, {normalize(item.premise) for item in evaluation_sets}, protected)
    stats = case_stats(item.hypothesis for item in gold)

    report: dict[str, Any] = {
        "seed": args.seed,
        "parameters": json.loads(json.dumps(vars(args), default=str)),
        "gold_training_digest": data["report"]["digests"]["train"],
        "gold_training_counts": data["report"]["counts"]["train_by_source"],
        "protected": protected_report,
        "test_set": nli.test_set_report(protected_report),
        "label_order": list(nli.LABELS),
    }
    report["rumor"] = build_rumor(entailment, collector, args, random.Random(args.seed + 1), stats)
    report["number_swap"] = build_number_swaps(entailment, collector, args, random.Random(args.seed + 2))
    report["discussion"] = build_discussion(entailment, collector, args, random.Random(args.seed + 5), stats)
    report["role_swap"] = build_role_swaps(collector, args, random.Random(args.seed + 6))
    if not args.skip_offtopic:
        from domain_pairs import offline_hub

        offline_hub()
        report["offtopic"] = build_offtopic(collector, args, random.Random(args.seed + 3), protected)

    rows = collector.rows
    random.Random(args.seed + 4).shuffle(rows)
    output = args.output_dir / "augment.jsonl"
    with output.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    by_kind = Counter(row["kind"] for row in rows)
    by_kind_label: dict[str, Counter[str]] = {}
    for row in rows:
        by_kind_label.setdefault(row["kind"], Counter())[row["label"]] += 1
    report["output"] = {"path": str(output), "sha256": file_digest(output), "rows": len(rows)}
    report["counts"] = {
        "by_kind": dict(sorted(by_kind.items())),
        "by_kind_label": {kind: dict(sorted(counter.items())) for kind, counter in sorted(by_kind_label.items())},
        "by_label": dict(sorted(Counter(row["label"] for row in rows).items())),
    }
    report["rejected"] = dict(sorted(collector.rejected.items()))
    report["examples"] = {
        kind: [
            {key: row[key] for key in ("premise", "hypothesis", "label")}
            for row in rows
            if row["kind"] == kind
        ][:4]
        for kind in sorted(by_kind)
    }
    report["elapsed_seconds"] = round(time.perf_counter() - started, 1)
    save_json(args.output_dir / "augment_stats.json", report)
    print(json.dumps({"output": str(output), "counts": report["counts"], "elapsed_seconds": report["elapsed_seconds"]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
