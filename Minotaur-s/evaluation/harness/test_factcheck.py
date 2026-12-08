"""Run with the harness venv: `cd evaluation/harness && .venv/bin/python -m unittest test_factcheck`."""
import unittest

import evidence
import factcheck


def pair(**kw):
    base = {"claim": "Vacina causa autismo", "rating": "Falso", "url": "https://www.aosfatos.org/noticias/x/",
            "title": "É falso que vacina causa autismo", "publisher": "Aos Fatos", "publisher_site": "aosfatos.org",
            "review_date": "2025-03-01T00:00:00.000Z", "claim_date": None}
    return {**base, **kw}


class FactCheckArticles(unittest.TestCase):
    def test_pair_becomes_textless_fact_check_source(self):
        [a] = factcheck.to_articles([pair()])
        self.assertEqual(a["kind"], "factCheck")
        self.assertEqual(a["provenance"], "claimReview")
        self.assertEqual(a["domain"], "aosfatos.org")
        self.assertEqual(a["text"], "")
        self.assertFalse(a["partial"])
        self.assertEqual(a["claim_reviews"][0]["claim_reviewed"], "Vacina causa autismo")
        self.assertEqual(a["published"].year, 2025)

    def test_drops_non_https_missing_rating_or_claim_and_duplicates(self):
        arts = factcheck.to_articles([pair(url="http://x.org/a"), pair(rating=None), pair(claim=""),
                                      pair(), pair(url="https://www.aosfatos.org/noticias/x")])
        self.assertEqual(len(arts), 1)

    def test_query_strips_final_punctuation(self):
        self.assertEqual(factcheck.query_for(" A Terra é plana. "), "A Terra é plana")


class GoogleRatings(unittest.TestCase):
    """Google's `textualRating` is the publisher's own label: it uses the same PT table as the JSON-LD."""
    def stance(self, rating):
        got = evidence.review_stance({"rating": rating})
        return got[0] if got else None

    def test_false_family_refutes(self):
        for rating in ("Falso", "FALSO", "Fake", "Montagem", "É falso", "Enganoso", "Distorcido"):
            self.assertEqual(self.stance(rating), "refute", rating)

    def test_true_supports(self):
        for rating in ("Verdadeiro", "Verdade", "Fato"):
            self.assertEqual(self.stance(rating), "support", rating)

    def test_no_vote_for_nuanced_labels(self):
        for rating in ("Sem contexto", "Exagerado", "Impreciso", "Insustentável", "Verdadeiro, mas"):
            self.assertIsNone(self.stance(rating), rating)


if __name__ == "__main__":
    unittest.main()
