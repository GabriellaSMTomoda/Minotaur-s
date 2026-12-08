"""Testes offline dos dados do NLI v2: sem PyTorch, sem rede, sem os arquivos baixados.

Cobrem o remapeamento do InferBR (e a falha fechada quando o card diverge), o
leitor de aumentos, o filtro de textos protegidos (inclusive JSONL com
``claim``, ``evidence_quote`` e ``perturbation.from``, e o teste congelado como
padrão obrigatório), os rótulos das molduras de boato, a troca de número, a
limpeza do corpus do domínio e a exclusão das páginas do teste. Rodar com::

    python3 -m unittest discover -s evaluation -p 'test_*.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EVAL_DIR = Path(__file__).resolve().parent
for _path in (EVAL_DIR, EVAL_DIR / "nli_v2"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import build_augmentations as aug  # noqa: E402
import domain_pairs as dp  # noqa: E402
import teachers  # noqa: E402
import train_nli_v2 as nli  # noqa: E402

ENTAILMENT, NEUTRAL, CONTRADICTION = (nli.LABEL2ID[name] for name in ("entailment", "neutral", "contradiction"))

# Cópia estrutural do card do InferBR na revisão fixa (front matter + lista do README).
INFERBR_CARD = """---
license: mit
dataset_info:
  features:
  - name: sentence_pair_id
    dtype: int64
  - name: premise
    dtype: string
  - name: hypothesis
    dtype: string
  - name: label
    dtype:
      class_label:
        names:
          '0': CONTRADICTION
          '1': ENTAILMENT
          '2': NEUTRAL
---

# InferBR

**label**: The generated label for the hypothesis considering the premise.

    0 – Contradiction
    1 – Entailment
    2 – Neutral
"""


def write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


class InferBRTests(unittest.TestCase):
    def test_card_maps_dataset_order_to_app_order(self):
        card = nli.parse_inferbr_card(INFERBR_CARD)
        self.assertEqual(card["features"], list(nli.INFERBR_COLUMNS))
        self.assertEqual(card["class_label_names"], {0: "contradiction", 1: "entailment", 2: "neutral"})
        self.assertEqual(nli.inferbr_label_map(card), {0: CONTRADICTION, 1: ENTAILMENT, 2: NEUTRAL})
        self.assertEqual(nli.INFERBR_TO_APP, {0: 2, 1: 0, 2: 1})

    def test_divergent_class_label_fails_closed(self):
        swapped = INFERBR_CARD.replace("'0': CONTRADICTION", "'0': ENTAILMENT").replace("'1': ENTAILMENT", "'1': CONTRADICTION")
        with self.assertRaises(ValueError):
            nli.inferbr_label_map(nli.parse_inferbr_card(swapped))

    def test_divergent_readme_text_fails_closed(self):
        prose = INFERBR_CARD.replace("0 – Contradiction", "0 – Entailment").replace("1 – Entailment", "1 – Contradiction")
        with self.assertRaises(ValueError):
            nli.inferbr_label_map(nli.parse_inferbr_card(prose))

    def test_missing_class_label_or_new_feature_fails_closed(self):
        with self.assertRaises(ValueError):
            nli.parse_inferbr_card(INFERBR_CARD.replace("class_label:", "string_label:"))
        extra = INFERBR_CARD.replace("  - name: label\n", "  - name: source\n    dtype: string\n  - name: label\n")
        with self.assertRaises(ValueError):
            nli.inferbr_label_map(nli.parse_inferbr_card(extra))
        with self.assertRaises(ValueError):
            nli.parse_inferbr_card(INFERBR_CARD.replace("---\n", "", 1))

    def test_read_inferbr_remaps_every_row(self):
        mapping = nli.inferbr_label_map(nli.parse_inferbr_card(INFERBR_CARD))
        with tempfile.TemporaryDirectory() as tmp:
            path = write(
                Path(tmp),
                "train.csv",
                "sentence_pair_id,premise,hypothesis,label\n"
                "1,Há uma fila no banco,O banco está vazio,0\n"
                "2,A barragem rompeu,A barragem se rompeu,1\n"
                "3,Um homem dirige,O homem ouve música,2\n"
                "4,,Sem premissa,1\n",
            )
            examples, skipped = nli.read_inferbr(path, "inferbr", mapping)
        self.assertEqual([item.label for item in examples], [CONTRADICTION, ENTAILMENT, NEUTRAL])
        self.assertEqual({item.source for item in examples}, {"inferbr"})
        self.assertEqual(skipped, {"empty_text": 1})

    def test_read_inferbr_rejects_unexpected_format(self):
        mapping = nli.INFERBR_TO_APP
        with tempfile.TemporaryDirectory() as tmp:
            names = write(Path(tmp), "a.csv", "sentence_pair_id,premise,hypothesis,label\n1,A,B,ENTAILMENT\n")
            columns = write(Path(tmp), "b.csv", "id,premise,hypothesis,label\n1,A,B,1\n")
            with self.assertRaises(ValueError):
                nli.read_inferbr(names, "inferbr", mapping)
            with self.assertRaises(ValueError):
                nli.read_inferbr(columns, "inferbr", mapping)

    def test_pinned_digests_and_git_blob_hash(self):
        for name, (sha256, blob) in nli.INFERBR_FILES.items():
            self.assertRegex(sha256, r"^[0-9a-f]{64}$", name)
            self.assertRegex(blob, r"^[0-9a-f]{40}$", name)
        self.assertRegex(nli.INFERBR_REVISION, r"^[0-9a-f]{40}$")
        with tempfile.TemporaryDirectory() as tmp:
            path = write(Path(tmp), "hello.txt", "hello\n")
            # `printf 'hello\n' | git hash-object --stdin`
            self.assertEqual(nli.git_blob_sha1(path), "ce013625030ba8dba906f756967f9e9ca394464a")


class AugmentReaderTests(unittest.TestCase):
    def test_kind_becomes_source_and_weight_is_one(self):
        rows = [
            {"premise": "É falso que o gato dorme.", "hypothesis": "O gato dorme.", "label": "contradiction", "kind": "rumor"},
            {"premise": "P", "hypothesis": "H", "label": 1, "kind": "offtopic"},
            {"premise": "P2", "hypothesis": "H2", "label": True, "kind": "rumor"},
            {"premise": "P3", "hypothesis": "H3", "label": "talvez", "kind": "rumor"},
            {"premise": "", "hypothesis": "H4", "label": "neutral"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write(Path(tmp), "augment.jsonl", "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n{ruim\n")
            examples, skipped = nli.read_augment(path)
        self.assertEqual([(item.source, item.label, item.weight) for item in examples], [("aug_rumor", CONTRADICTION, 1.0), ("aug_offtopic", NEUTRAL, 1.0)])
        self.assertEqual(skipped, {"invalid_label": 2, "empty_text": 1, "invalid_json": 1})

    def test_silver_keeps_its_source_and_weight(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(Path(tmp), "silver.jsonl", json.dumps({"premise": "P", "hypothesis": "H", "label": "entailment", "kind": "teacher_silver"}) + "\n")
            examples, _ = nli.read_silver(path, 0.5)
        self.assertEqual([(item.source, item.label, item.weight) for item in examples], [(nli.SILVER_SOURCE, ENTAILMENT, 0.5)])


class ProtectedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.claims = write(
            self.dir,
            "test_claims.jsonl",
            json.dumps({"id": "t1", "claim": "Vacinas causam autismo."}, ensure_ascii=False)
            + "\n"
            + json.dumps({"id": "t2", "claim": "O governo federal aprovou o novo marco do saneamento básico em 2020."}, ensure_ascii=False)
            + "\n",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def protected(self):
        exact, long_texts, report = nli.load_protected([self.claims])
        return exact, long_texts, nli.protected_phrase_pattern(exact), report

    def test_claim_field_is_loaded(self):
        exact, long_texts, _, report = self.protected()
        self.assertIn("vacinas causam autismo", exact)
        self.assertEqual(report[str(self.claims)]["texts"], 2)
        self.assertEqual(len(long_texts), 1)

    def test_exact_long_substring_and_embedded_phrase(self):
        exact, long_texts, phrases, _ = self.protected()

        def blocked(premise: str, hypothesis: str, with_phrases: bool = True) -> bool:
            return nli.is_protected(nli.Example(premise, hypothesis, 0, "x"), exact, long_texts, phrases if with_phrases else None)

        self.assertTrue(blocked("Uma premissa qualquer.", "  VACINAS causam autismo!  "))
        self.assertTrue(blocked("Segundo o texto, o governo federal aprovou o novo marco do saneamento básico em 2020, diz.", "H"))
        self.assertTrue(blocked("É falso que vacinas causam autismo.", "H"))
        self.assertFalse(blocked("É falso que vacinas causam autismo.", "H", with_phrases=False))
        self.assertFalse(blocked("Vacinas causam febre leve.", "As vacinas são seguras."))
        self.assertFalse(blocked("Pesquisas sobre vacinas e autismo continuam.", "H"))

    def test_protected_is_additive_and_fails_closed(self):
        args = nli.parse_args(["--protected", str(self.claims)])
        self.assertEqual(args.protected[: len(nli.DEFAULT_PROTECTED)], [path.resolve() for path in nli.DEFAULT_PROTECTED])
        self.assertIn(self.claims.resolve(), args.protected)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            nli.parse_args(["--protected", str(self.dir / "nao_existe.jsonl")])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            nli.parse_args(["--augment", str(self.dir / "nao_existe.jsonl")])
        self.assertFalse(nli.parse_args([]).no_inferbr)
        self.assertTrue(nli.parse_args(["--no-inferbr"]).no_inferbr)

    def test_test_neighbors_are_protected_by_default_and_required(self):
        """Paráfrases do teste no gold público (decisão de 07/12/2026) ficam fora por padrão."""
        self.assertIn(nli.TEST_NEIGHBORS, nli.DEFAULT_PROTECTED)
        self.assertIn(nli.TEST_NEIGHBORS.resolve(), nli.parse_args([]).protected)
        rows = [json.loads(line) for line in nli.TEST_NEIGHBORS.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreater(len(rows), 0)
        exact, long_texts, report = nli.load_protected(list(nli.DEFAULT_PROTECTED))
        self.assertEqual(report[str(nli.TEST_NEIGHBORS)]["texts"], len(rows))
        phrases = nli.protected_phrase_pattern(exact)
        for row in rows:
            self.assertGreaterEqual(row["cos"], 0.80)
            for premise, hypothesis in ((row["text"], "Uma hipótese neutra qualquer."), ("Uma premissa neutra qualquer.", row["text"])):
                self.assertTrue(nli.is_protected(nli.Example(premise, hypothesis, 0, "x"), exact, long_texts, phrases), row["text"])
        with mock.patch.object(nli, "TEST_NEIGHBORS", self.dir / "nao_existe.jsonl"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                nli.parse_args([])

    def test_frozen_test_set_is_protected_by_default_and_required(self):
        self.assertIn(nli.TEST_CLAIMS, nli.DEFAULT_PROTECTED)
        self.assertIn(nli.TEST_CLAIMS.resolve(), nli.parse_args([]).protected)
        with mock.patch.object(nli, "TEST_CLAIMS", self.dir / "nao_existe.jsonl"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                nli.parse_args([])

    def test_evidence_quote_and_perturbation_from_are_protected(self):
        row = {
            "id": "t3",
            "claim": "O Pampa é o único bioma brasileiro exclusivamente dentro do território nacional.",
            "evidence_url": "https://pt.wikipedia.org/wiki/Caatinga",
            "evidence_quote": "é o único bioma brasileiro exclusivamente dentro do território nacional",
            "perturbation": {
                "from": "A Caatinga é o único bioma brasileiro exclusivamente dentro do território nacional.",
                "changed": "Caatinga→Pampa",
                "source_url": "https://pt.wikipedia.org/wiki/Caatinga",
            },
        }
        path = write(self.dir, "test_perturbed.jsonl", json.dumps(row, ensure_ascii=False) + "\n")
        exact, long_texts, report = nli.load_protected([path])
        self.assertEqual(report[str(path)]["texts"], 3)
        self.assertIn("a caatinga é o único bioma brasileiro exclusivamente dentro do território nacional", exact)
        self.assertIn("é o único bioma brasileiro exclusivamente dentro do território nacional", exact)
        self.assertNotIn("caatinga→pampa", exact)
        phrases = nli.protected_phrase_pattern(exact)
        source_sentence = nli.Example("A Caatinga é o único bioma brasileiro exclusivamente dentro do território nacional.", "H", 0, "x")
        self.assertTrue(nli.is_protected(source_sentence, exact, long_texts, phrases))
        self.assertEqual(len(dp.protected_texts([path])), 3)
        self.assertEqual(
            sorted(dp.claim_texts([path])),
            sorted([row["claim"], row["perturbation"]["from"]]),
        )

    def test_test_set_report_records_sha256_and_manifest(self):
        directory = self.dir / "frozen"
        directory.mkdir()
        path = write(directory, "test_claims.jsonl", json.dumps({"id": "t1", "claim": "Vacinas causam autismo."}) + "\n")
        digest = nli.file_digest(path)
        write(directory, "test_manifest.json", json.dumps({"sha256": digest, "frozen_at": "2026-12-07", "n": 1}))
        _, _, report = nli.load_protected([path])
        test_set = nli.test_set_report(report, path)
        self.assertTrue(test_set["protected"])
        self.assertEqual(test_set["sha256"], digest)
        self.assertTrue(test_set["matches_manifest"])
        write(directory, "test_manifest.json", json.dumps({"sha256": "0" * 64}))
        self.assertFalse(nli.test_set_report(report, path)["matches_manifest"])
        self.assertFalse(nli.test_set_report({}, path)["protected"])

    def test_domain_text_filter_uses_same_rules(self):
        exact, long_texts, phrases, _ = self.protected()
        self.assertTrue(dp.text_is_protected("Circula nas redes que vacinas causam autismo", exact, long_texts, phrases))
        self.assertFalse(dp.text_is_protected("Vacina contra HPV reduz câncer", exact, long_texts, phrases))
        self.assertEqual(dp.protected_texts([self.claims])[0], "O governo federal aprovou o novo marco do saneamento básico em 2020.")


class FrozenTestLeakTests(unittest.TestCase):
    """Nenhum par de treino, aumento ou silver pode vir das afirmações, trechos ou páginas do teste congelado."""

    @classmethod
    def setUpClass(cls):
        if not nli.TEST_CLAIMS.is_file():
            raise unittest.SkipTest("data/test_claims.jsonl ausente")
        cls.rows = [json.loads(line) for line in nli.TEST_CLAIMS.read_text(encoding="utf-8").splitlines() if line.strip()]
        cls.texts = dp.protected_texts([nli.TEST_CLAIMS])
        cls.test_urls, _ = nli.load_protected_urls([nli.TEST_CLAIMS])
        cls.exact, cls.long_texts, _ = nli.load_protected([nli.TEST_CLAIMS])
        cls.phrases = nli.protected_phrase_pattern(cls.exact)

    def blocked(self, premise: str, hypothesis: str = "Uma hipótese neutra qualquer.") -> bool:
        return nli.is_protected(nli.Example(premise, hypothesis, 0, "x"), self.exact, self.long_texts, self.phrases)

    def test_every_claim_quote_and_source_sentence_is_protected_by_default(self):
        self.assertIn(nli.TEST_CLAIMS, nli.DEFAULT_PROTECTED)
        for row in self.rows:
            fields = [row["claim"], row.get("evidence_quote") or ""]
            if row.get("perturbation"):
                fields.append(row["perturbation"]["from"])
            for text in filter(None, fields):
                self.assertTrue(self.blocked(text), text)
                self.assertTrue(self.blocked("Uma hipótese neutra qualquer.", text), text)
                if len(text.split()) >= nli.PROTECTED_PHRASE_MIN_WORDS:
                    self.assertTrue(self.blocked(f"Circula nas redes que {text[0].lower()}{text[1:]}"), text)

    def test_every_evidence_and_source_url_is_protected(self):
        urls = [row["evidence_url"] for row in self.rows if row.get("evidence_url")]
        urls += [row["perturbation"]["source_url"] for row in self.rows if (row.get("perturbation") or {}).get("source_url")]
        self.assertGreater(len(urls), 0)
        for url in urls:
            self.assertIn(nli.normalize_url(url), self.test_urls)
            self.assertIn(dp.normalize_url(url + "?utm_source=x#topo"), self.test_urls)

    def test_training_readers_drop_augment_and_silver_rows_from_test(self):
        row = next(item for item in self.rows if item.get("perturbation"))
        claim, quote = row["claim"], row["evidence_quote"]
        source_sentence, source_url = row["perturbation"]["from"], row["perturbation"]["source_url"]
        evidence_url = row["evidence_url"].replace("https://pt.wikipedia.org", "https://pt.m.wikipedia.org")
        clean = {"premise": "O festival de inverno reuniu bandas locais na praça.", "hypothesis": "Houve shows na praça."}
        lines = [
            {"premise": claim, "hypothesis": "Algo aconteceu.", "label": "neutral", "kind": "rumor"},
            {"premise": f"É falso que {claim[0].lower()}{claim[1:]}", "hypothesis": "Algo.", "label": "neutral", "kind": "rumor"},
            {"premise": f"Segundo a fonte, {quote}.", "hypothesis": "Algo.", "label": "neutral", "kind": "offtopic"},
            {"premise": source_sentence, "hypothesis": "Algo.", "label": "neutral", "kind": "offtopic"},
            {**clean, "label": "entailment", "kind": "offtopic", "origin": {"premise_urls": [evidence_url]}},
            {**clean, "label": "entailment", "premise_urls": [], "hypothesis_urls": [source_url + "?utm_medium=y"]},
            {**clean, "label": "entailment", "kind": "offtopic", "origin": {"premise_urls": ["https://exemplo.com.br/x"]}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = write(Path(tmp), "aug.jsonl", "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines))
            protected_urls, _ = nli.load_protected_urls(list(nli.DEFAULT_PROTECTED))
            for reader in (lambda: nli.read_augment(path, protected_urls), lambda: nli.read_silver(path, 0.5, protected_urls)):
                examples, skipped = reader()
                self.assertEqual(skipped.get("protected_url"), 2)
                exact, long_texts, _ = nli.load_protected(list(nli.DEFAULT_PROTECTED))
                phrases = nli.protected_phrase_pattern(exact)
                kept = [item for item in examples if not nli.is_protected(item, exact, long_texts, phrases)]
                self.assertEqual([(item.premise, item.hypothesis) for item in kept], [(clean["premise"], clean["hypothesis"])])

    def test_build_datasets_trains_on_nothing_from_test(self):
        """Ponta a ponta: gold, aumentos e silver semeados pelo teste não chegam ao treino."""

        import csv

        row = next(item for item in self.rows if item.get("perturbation"))
        claim, quote = row["claim"], row["evidence_quote"]
        source_sentence, source_url = row["perturbation"]["from"], row["perturbation"]["source_url"]
        evidence_url = row["evidence_url"]
        clean_gold = [
            ("O festival de inverno reuniu bandas locais na praça.", "Houve shows na praça.", "entailment"),
            ("A feira de livros abriu no sábado de manhã.", "A feira abriu no domingo.", "contradiction"),
        ]
        gold = clean_gold + [
            (claim, "Algo aconteceu.", "neutral"),
            ("Uma frase qualquer sobre o clima da serra.", quote, "neutral"),
            (f"Dizem que {source_sentence[0].lower()}{source_sentence[1:]}", "Algo.", "neutral"),
        ]
        clean_aug = {"premise": "A ponte nova liga os dois bairros do centro.", "hypothesis": "Há uma ponte no centro.", "label": "entailment", "kind": "offtopic", "origin": {"premise_urls": ["https://exemplo.com.br/x"]}}
        augment = [
            clean_aug,
            {"premise": f"É falso que {claim[0].lower()}{claim[1:]}", "hypothesis": "Algo.", "label": "contradiction", "kind": "rumor"},
            {"premise": "O mercado municipal reabriu ontem.", "hypothesis": "O mercado reabriu.", "label": "entailment", "kind": "offtopic", "origin": {"premise_urls": [evidence_url]}},
        ]
        clean_silver = {"premise": "O trem chegou atrasado à estação central.", "hypothesis": "Choveu no litoral.", "label": "neutral"}
        silver = [
            clean_silver,
            {"premise": "O ônibus saiu cedo da rodoviária.", "hypothesis": "Nevou na serra.", "label": "neutral", "hypothesis_urls": [source_url + "?utm_source=x"]},
            {"premise": f"Segundo a reportagem, {quote}", "hypothesis": "Algo.", "label": "neutral"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            (data_dir / "plue").mkdir(parents=True)

            def tsv(name: str, rows) -> None:
                with (data_dir / "plue" / name).open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle, delimiter="\t")
                    writer.writerow(["index", "sentence1", "sentence2", "gold_label"])
                    for index, (premise, hypothesis, label) in enumerate(rows):
                        writer.writerow([index, premise, hypothesis, label])

            tsv("train.tsv", gold)
            tsv("dev_matched.tsv", [("O museu ficou fechado durante a reforma.", "O museu fechou.", "entailment")])
            aug_path = write(Path(tmp), "augment.jsonl", "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in augment))
            silver_path = write(Path(tmp), "silver.jsonl", "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in silver))
            args = nli.parse_args(
                ["--data-dir", str(data_dir), "--m2-subsets", "--no-inferbr", "--augment", str(aug_path), "--silver", str(silver_path)]
            )
            with mock.patch.object(nli, "prepare_plue", return_value={}), contextlib.redirect_stdout(io.StringIO()):
                data = nli.build_datasets(args)

        train = {(item.premise, item.hypothesis) for item in data["train"]}
        expected = {(premise, hypothesis) for premise, hypothesis, _ in clean_gold}
        expected |= {(clean_aug["premise"], clean_aug["hypothesis"]), (clean_silver["premise"], clean_silver["hypothesis"])}
        self.assertEqual(train, expected)
        for item in data["train"]:
            self.assertFalse(self.blocked(item.premise, item.hypothesis), item)
            self.assertNotEqual(item.premise, claim)
        report = data["report"]
        self.assertTrue(report["test_set"]["protected"])
        self.assertEqual(report["test_set"]["sha256"], nli.file_digest(nli.TEST_CLAIMS))
        self.assertEqual(
            report["filters"]["excluded_protected"], {"train:aug_rumor": 1, "train:plue_mnli": 3, "train:silver": 1}
        )
        self.assertEqual(report["filters"]["skipped"]["augment:augment.jsonl"], {"protected_url": 1})
        self.assertEqual(report["filters"]["skipped"]["silver"], {"protected_url": 1})

    def test_generated_augment_and_silver_files_have_nothing_from_test(self):
        build = EVAL_DIR / "nli_v2" / "build"
        files = [build / "augment" / "augment.jsonl", *sorted((build / "silver").glob("*/teacher_silver.jsonl"))]
        files = [path for path in files if path.is_file()]
        if not files:
            self.skipTest("nenhum augment.jsonl/teacher_silver.jsonl gerado")
        for path in files:
            with path.open(encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    row = json.loads(line)
                    where = f"{path.name}:{number}"
                    self.assertFalse(set(nli.json_urls(row)) & self.test_urls, where)
                    self.assertFalse(self.blocked(row["premise"], row["hypothesis"]), where)


class RumorTemplateTests(unittest.TestCase):
    STATS = aug.case_stats(
        [
            "Ontem a Maria saiu de casa cedo.",
            "Depois disso Maria voltou.",
            "Segundo ele, o gato dorme.",
            "Ele disse que os EUA anunciam tarifas.",
        ]
    )

    def test_template_labels_are_fixed_by_construction(self):
        for template in aug.CONTRADICTION_TEMPLATES:
            self.assertEqual(aug.rumor_example(template, "O gato dorme no sofá.", self.STATS)[2], "contradiction")
        for template in aug.NEUTRAL_TEMPLATES:
            self.assertEqual(aug.rumor_example(template, "O gato dorme no sofá.", self.STATS)[2], "neutral")
        for template in aug.ENTAILMENT_CONTROL_TEMPLATES:
            self.assertEqual(aug.rumor_example(template, "O gato dorme no sofá.", self.STATS)[2], "entailment")
        self.assertEqual(
            set(aug.TEMPLATE_LABELS),
            set(aug.CONTRADICTION_TEMPLATES)
        | set(aug.NEUTRAL_TEMPLATES)
        | set(aug.ENTAILMENT_CONTROL_TEMPLATES)
        | set(aug.DISCUSSION_TEMPLATES),
        )

    def test_rendering_and_initial_case(self):
        premise, hypothesis, _ = aug.rumor_example("É falso que {h}", "O gato dorme no sofá.", self.STATS)
        self.assertEqual((premise, hypothesis), ("É falso que o gato dorme no sofá.", "O gato dorme no sofá."))
        self.assertEqual(
            aug.rumor_example("Segundo publicações nas redes sociais, {h}", "Há fila no banco", self.STATS)[0],
            "Segundo publicações nas redes sociais, há fila no banco.",
        )
        self.assertEqual(aug.render_template("Circula nas redes que {h}", "Maria saiu de casa.", self.STATS), "Circula nas redes que Maria saiu de casa.")
        self.assertEqual(aug.render_template("Um vídeo afirma que {h}", "EUA anunciam tarifas!", self.STATS), "Um vídeo afirma que EUA anunciam tarifas.")
        self.assertEqual(aug.decapitalize("Ele dorme.", {}), "ele dorme.")
        self.assertEqual(aug.decapitalize("McDonald abriu loja.", {}), "McDonald abriu loja.")

    def test_short_declarative_filter(self):
        self.assertTrue(aug.is_short_declarative("O gato dorme no sofá."))
        for text in (
            "O gato dorme no sofá?",
            "Eu acho que o gato dorme.",
            "Não há gato no sofá.",
            "gato dorme no sofá.",
            "Dois.",
            "Ele disse: o gato dorme.",
            "Um " + "texto " * 15 + "longo.",
        ):
            self.assertFalse(aug.is_short_declarative(text), text)


class DiscussionAndRoleSwapTests(unittest.TestCase):
    def test_discussion_templates_are_neutral(self):
        for template in aug.DISCUSSION_TEMPLATES:
            self.assertEqual(aug.TEMPLATE_LABELS[template], "neutral")
        premise, hypothesis, label = aug.rumor_example("Há quem diga que {h}", "O carro é vermelho.", {})
        self.assertEqual((premise, hypothesis, label), ("Há quem diga que o carro é vermelho.", "O carro é vermelho.", "neutral"))

    def test_appearance_needs_a_single_simple_copula(self):
        self.assertEqual(aug.appearance_example("O carro é vermelho."), ("O carro parece vermelho.", "O carro é vermelho.", "neutral"))
        self.assertEqual(aug.appearance_example("As crianças estão cansadas.")[0], "As crianças parecem estar cansadas.")
        self.assertIsNone(aug.appearance_example("Ele é um médico que é famoso."))
        self.assertIsNone(aug.appearance_example("Não é verdade."))
        self.assertIsNone(aug.appearance_example("O homem correu."))

    def test_event_swap_is_neutral_and_passive_keeping_roles_is_entailment(self):
        team_a, team_b = ("o Flamengo", "m", "team"), ("a Chapecoense", "f", "team")
        examples = aug.role_swap_examples(team_a, team_b, aug.EVENT_VERBS[0], " ontem")
        self.assertEqual(
            examples,
            [
                ("O Flamengo venceu a Chapecoense ontem.", "A Chapecoense venceu o Flamengo.", "neutral", "role_swap"),
                ("O Flamengo venceu a Chapecoense ontem.", "O Flamengo foi vencido pela Chapecoense.", "neutral", "role_swap"),
                ("O Flamengo venceu a Chapecoense ontem.", "A Chapecoense foi vencida pelo Flamengo.", "entailment", "role_swap_control_passive"),
            ],
        )

    def test_strict_order_swap_is_contradiction_and_converse_is_entailment(self):
        ana, bruno = ("Ana", "f", "person"), ("Bruno", "m", "person")
        self.assertEqual(
            aug.role_order_examples(ana, bruno, aug.ORDER_RELATIONS[0]),
            [
                ("Ana é mais velha que Bruno.", "Bruno é mais velho que Ana.", "contradiction", "role_order_swap"),
                ("Ana é mais velha que Bruno.", "Bruno é mais novo que Ana.", "entailment", "role_order_converse"),
            ],
        )

    def test_entities_are_generic_and_not_from_protected_files(self):
        exact, long_texts, _ = nli.load_protected(list(nli.DEFAULT_PROTECTED))
        phrases = nli.protected_phrase_pattern(exact)
        for entity, _, _ in aug.ENTITIES:
            self.assertNotIn(nli.normalize(entity), exact)
        sample = aug.role_swap_examples(("Ana", "f", "person"), ("Bruno", "m", "person"), aug.EVENT_VERBS[1], "")
        for premise, hypothesis, _, _ in sample:
            self.assertFalse(nli.is_protected(nli.Example(premise, hypothesis, 0, "x"), exact, long_texts, phrases))


class NumberSwapTests(unittest.TestCase):
    def swap(self, premise: str, hypothesis: str, seed: int = 0):
        return aug.swap_number(premise, hypothesis, random.Random(seed))

    def test_swaps_to_different_number_of_same_format(self):
        premise = "O evento reuniu 300 pessoas na praça central."
        result = self.swap(premise, "300 pessoas foram ao evento.")
        self.assertIsNotNone(result)
        hypothesis, change = result
        self.assertEqual(change["original"], "300")
        self.assertRegex(change["replacement"], r"^[1-9]\d\d$")
        self.assertNotIn(change["replacement"], premise)
        self.assertEqual(hypothesis, f"{change['replacement']} pessoas foram ao evento.")

    def test_formats_years_and_dates(self):
        for _ in range(20):
            hypothesis, change = self.swap("A ponte foi inaugurada em 1990 pelo prefeito.", "A ponte foi inaugurada em 1990.", seed=_)
            self.assertTrue(1950 <= int(change["replacement"]) <= 2030 and change["replacement"] != "1990")
        _, change = self.swap("O estádio tem capacidade para 1.500 torcedores.", "O estádio comporta 1.500 torcedores.")
        self.assertRegex(change["replacement"], r"^[1-9]\.\d{3}$")
        _, change = self.swap("A inflação foi de 3,5 pontos no mês.", "A inflação chegou a 3,5 pontos.")
        self.assertRegex(change["replacement"], r"^[1-9],\d$")
        _, change = self.swap("A festa é em 5 de setembro.", "A festa acontece em 5 de setembro.")
        self.assertTrue(2 <= int(change["replacement"]) <= 28)

    def test_skips_when_label_is_not_guaranteed(self):
        unsafe = [
            ("Mais de 300 pessoas foram ao evento.", "Mais de 300 pessoas foram ao evento."),  # monótono
            ("Ele pode receber até US$ 400 em créditos.", "Ele recebe até US$ 400."),  # monótono atrás da moeda
            ("Cerca de 300 pessoas foram ao evento.", "300 pessoas foram ao evento."),  # premissa aproximada
            ("A primária de 2000 será um confronto.", "A primária de 2000 foi disputada."),  # ano identifica a entidade
            ("Os impostos recaem sobre os 40 por cento mais ricos.", "Os 40 por cento mais ricos pagam."),  # identifica o grupo
            ("O Boeing 737 caiu ontem.", "Um Boeing 737 caiu."),  # nome
            ("A temperatura fica entre 280 e 300 graus.", "A temperatura chega a 300 graus."),  # faixa
            ("Havia 1 homem na sala.", "Havia 1 homem."),  # concordância
            ("Foram 3 gols e 3 cartões.", "Foram 3 gols."),  # número repetido na premissa
            ("O time fez 3 gols em 90 minutos.", "O time fez 3 gols em 90 minutos."),  # dois números na hipótese
            ("O time fez 3 gols.", "O time fez 4 gols."),  # número da hipótese ausente da premissa
        ]
        for premise, hypothesis in unsafe:
            self.assertIsNone(self.swap(premise, hypothesis), hypothesis)

    def test_is_deterministic_for_a_seed(self):
        pair = ("O hospital atendeu 4.250 pacientes em 2019.", "O hospital atendeu 4.250 pacientes.")
        self.assertEqual(self.swap(*pair, seed=7), self.swap(*pair, seed=7))


class DomainCorpusTests(unittest.TestCase):
    def test_sentence_split_respects_abbreviations_and_markdown(self):
        content = "# Manchete do dia\nO Dr. Roberto Kalil disse que a vacina reduz o risco. Ela foi aprovada em 2020 pela Anvisa. E depois"
        sentences = dp.split_sentences(content)
        self.assertIn("O Dr. Roberto Kalil disse que a vacina reduz o risco.", sentences)
        good = [sentence for sentence in sentences if dp.is_good_sentence(sentence)]
        self.assertEqual(good, ["O Dr. Roberto Kalil disse que a vacina reduz o risco.", "Ela foi aprovada em 2020 pela Anvisa."])

    def test_sentence_filter_rejects_fragments_questions_and_menus(self):
        for sentence in (
            "Em seguida vinham o Norte, com 63,4",
            "A vacina causa câncer de verdade?",
            "Leia também: o que se sabe sobre a vacina da dengue.",
            "É falso que vacina altera DNA ... vacina contra a dengue.",
        ):
            self.assertFalse(dp.is_good_sentence(sentence), sentence)

    def test_title_cleaning(self):
        self.assertEqual(dp.clean_title("Brasil não perdoou dívida bilionária da Venezuela - Estadão"), "Brasil não perdoou dívida bilionária da Venezuela")
        self.assertEqual(dp.clean_title("Orcas afundam veleiro na costa de Portugal; veja"), "Orcas afundam veleiro na costa de Portugal")
        for title in (
            "Lula diz que cobrou Maduro para Venezuela quitar dívida bilionária ...",
            "Por que o Oceano Pacífico é mais alto que o Atlântico?",
            "Página 12 de 725",
            "Matérias publicadas em 17/06/2021 • Lupa",
        ):
            self.assertIsNone(dp.clean_title(title), title)

    def test_claim_matcher_catches_searches_made_for_a_claim(self):
        match = dp.claim_matcher(["Brasil perdoou dívida bilionária da Venezuela.", "Vacinas causam autismo."])
        self.assertTrue(match("Brasil perdoou dívida bilionária da Venezuela"))
        self.assertTrue(match("Brasil perdoou dívida bilionária da Venezuela checagem"))
        self.assertTrue(match("dívida bilionária Venezuela perdoou Brasil"))
        self.assertTrue(match("vacinas causam autismo"))
        self.assertFalse(match("Vacina contra HPV reduz câncer"))
        self.assertFalse(match("Dívida pública do Brasil cresce"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name, query in (("a.json", "Vacinas causam autismo checagem"), ("b.json", "Selic cai para 10%")):
                write(
                    directory,
                    name,
                    json.dumps(
                        {
                            "request": {"query": query},
                            "response": {"json": {"results": [{"url": f"https://ex.com/{name}", "title": "T", "content": "C"}]}},
                        }
                    ),
                )
            results, report = dp.load_search_results(directory, set(), ["Vacinas causam autismo."])
            self.assertEqual([item.query for item in results], ["Selic cai para 10%"])
            self.assertEqual(report["excluded_snapshots_by_claim"], 1)
            results, report = dp.load_search_results(directory, {"ex.com/b.json"})
            self.assertEqual([item.query for item in results], ["Vacinas causam autismo checagem"])
            self.assertEqual(report["excluded_by_url"], 1)

    def test_test_set_exclusions_cover_evidence_and_source_urls(self):
        self.assertEqual(dp.normalize_url("https://pt.m.wikipedia.org/wiki/S%C3%A3o_Paulo"), "pt.wikipedia.org/wiki/São_Paulo")
        self.assertEqual(dp.normalize_url("http://www.g1.globo.com/x/amp/"), "g1.globo.com/x")
        self.assertEqual(dp.normalize_url("https://am.example.com/x"), "am.example.com/x")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            test_file = write(
                directory,
                "test_claims.jsonl",
                json.dumps(
                    {
                        "claim": "O Pampa é exclusivo do Brasil.",
                        "evidence_url": "https://pt.m.wikipedia.org/wiki/S%C3%A3o_Paulo",
                        "evidence_quote": "trecho",
                        "perturbation": {"from": "A Caatinga é exclusiva do Brasil.", "source_url": "https://www.g1.globo.com/x/amp/"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
            )
            urls, claims, report = dp.test_exclusions(test_file)
            self.assertEqual(urls, {"pt.wikipedia.org/wiki/São_Paulo", "g1.globo.com/x"})
            self.assertEqual(sorted(claims), ["A Caatinga é exclusiva do Brasil.", "O Pampa é exclusivo do Brasil."])
            self.assertEqual(report["sha256"], nli.file_digest(test_file))
            search = directory / "search"
            search.mkdir()
            items = [
                {"url": "https://pt.wikipedia.org/wiki/São_Paulo", "title": "São Paulo", "content": "C"},
                {"url": "https://g1.globo.com/x", "title": "X", "content": "C"},
                {"url": "https://g1.globo.com/y", "title": "Y", "content": "C"},
            ]
            write(search, "a.json", json.dumps({"request": {"query": "Selic"}, "response": {"json": {"results": items}}}))
            results, corpus = dp.load_search_results(search, urls, claims)
            self.assertEqual([item.url for item in results], ["https://g1.globo.com/y"])
            self.assertEqual(corpus["excluded_by_url"], 2)
            with self.assertRaises(FileNotFoundError):
                dp.test_exclusions(directory / "nao_existe.jsonl")

    def test_url_exclusion_list(self):
        self.assertEqual(dp.normalize_url("https://www.g1.globo.com/a/b/?utm_source=x&id=3#top"), "g1.globo.com/a/b?id=3")
        with tempfile.TemporaryDirectory() as tmp:
            path = write(
                Path(tmp),
                "urls.txt",
                "# teste congelado\nhttp://g1.globo.com/a/b/\n"
                + json.dumps({"claim": "X", "evidence": [{"url": "https://www.bbc.com/x?utm_medium=y"}]})
                + "\n",
            )
            self.assertEqual(dp.read_url_list(path), {"g1.globo.com/a/b", "bbc.com/x"})
            bad = write(Path(tmp), "bad.txt", "não é url\n")
            with self.assertRaises(ValueError):
                dp.read_url_list(bad)


class TeacherOrderTests(unittest.TestCase):
    def test_specs_are_permutations_and_probes_cover_all_labels(self):
        self.assertEqual({label for _, _, label in teachers.PROBES}, set(nli.LABELS))
        for spec in teachers.TEACHERS:
            self.assertEqual(sorted(spec.index_to_label), sorted(nli.LABELS), spec.name)
            self.assertRegex(spec.revision, r"^[0-9a-f]{40}$", spec.name)

    def test_probe_fails_closed_on_swapped_order(self):
        def oracle(pairs):
            expected = {(premise, hypothesis): label for premise, hypothesis, label in teachers.PROBES}
            return [[0.98 if nli.LABELS[index] == expected[pair] else 0.01 for index in range(3)] for pair in pairs]

        def swapped(pairs):  # entailment <-> contradiction trocados
            return [[row[2], row[1], row[0]] for row in oracle(pairs)]

        self.assertTrue(teachers.probe(oracle, "oráculo")["confirmed"])
        with self.assertRaises(RuntimeError):
            teachers.probe(swapped, "trocado")
        self.assertFalse(teachers.probe(swapped, "trocado", strict=False)["confirmed"])


if __name__ == "__main__":
    unittest.main()
