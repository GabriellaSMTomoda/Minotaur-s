import Foundation
import Testing
@testable import Minotaur_s

/// `VerdictAggregator.swift` must give the same verdict as `evidence.aggregate` on the sources of real
/// harness runs (`v4-cr`, `v4-snip`). Regenerate with `evaluation/harness/export_aggregate_fixture.py`.
struct AggregateParityTests {
    private struct Case: Decodable {
        struct Passage: Decodable { let text: String; let similarity: Double; let e, n, c: Double }
        struct Review: Decodable {
            let claimReviewed: String; let rating: String; let value, best, worst: Double?; let cosine: Double; let e, n, c: Double
        }
        struct Source: Decodable {
            let url, domain, title, kind, origin, provenance, alignment: String
            let partial: Bool
            let duplicateOf: String?
            let passages: [Passage]
            let reviews: [Review]
        }
        let run, id, claim, ctxKind, verdict: String
        let sources: [Source]
    }

    private static let cases: [Case] = try! JSONDecoder().decode([Case].self, from: Data(AggregateParityFixtures.json.utf8))

    private static func sourceResults(_ item: Case) -> [SourceResult] {
        item.sources.map { source in
            SourceResult(url: source.url, domain: source.domain, title: source.title, label: .neutral, confidence: 0, similarity: 0,
                         excerpt: "", stance: .insufficient, provenance: TextProvenance(rawValue: source.provenance) ?? .articleBody,
                         isPartial: source.partial, temporalAlignment: TemporalAlignment(rawValue: source.alignment) ?? .compatible,
                         originGroup: source.origin, duplicateOf: source.duplicateOf,
                         evidence: source.passages.map {
                             EvidencePassage(text: $0.text, probabilities: .init(entailment: $0.e, neutral: $0.n, contradiction: $0.c),
                                             similarity: $0.similarity)
                         },
                         claimReviews: source.reviews.map {
                             ReviewEvidence(claimReviewed: $0.claimReviewed, rating: $0.rating, value: $0.value, best: $0.best,
                                            worst: $0.worst, cosine: $0.cosine,
                                            probabilities: .init(entailment: $0.e, neutral: $0.n, contradiction: $0.c))
                         })
        }
    }

    @Test("Veredito Swift reproduz run_dev.decide(v3) do Python nas fontes reais (v4-cr e v4-snip)")
    func verdictsMatchHarness() throws {
        let embeddings = try EmbeddingService.loadFromBundle()
        var mismatches: [String] = [], kindMismatches: [String] = []
        for item in Self.cases {
            let features = ClaimFeatures(claim: item.claim, rarity: embeddings.termRarity)
            let sources = Self.sourceResults(item)
            for (source, raw) in zip(sources, item.sources) where TrustedDomain.profile(for: source.domain).kind.rawValue != raw.kind {
                kindMismatches.append("\(item.id) \(raw.domain): \(TrustedDomain.profile(for: source.domain).kind.rawValue) ≠ \(raw.kind)")
            }
            let decision = VerdictAggregator.decide(sources, features: features,
                                                    temporalKind: .init(rawValue: item.ctxKind) ?? .timeless)
            if decision.verdict.rawValue != item.verdict { mismatches.append("\(item.run)/\(item.id): \(decision.verdict.rawValue) ≠ \(item.verdict)") }
        }
        let report = "\(mismatches.count) of \(Self.cases.count) verdicts differ:\n" + mismatches.joined(separator: "\n")
            + "\nkind mismatches (\(kindMismatches.count)): " + Set(kindMismatches).sorted().prefix(10).joined(separator: "; ")
        #expect(mismatches.isEmpty, Comment(rawValue: report))
    }

    @Test("Fontes searchSnippet nunca refutam (dev-true-33, 05, 26 e 38 do v4-snip)")
    func snippetsNeverRefute() throws {
        let embeddings = try EmbeddingService.loadFromBundle()
        let ids: Set = ["dev-true-33", "dev-true-05", "dev-true-26", "dev-true-38"]
        let selected = Self.cases.filter { $0.run == "v4-snip" && ids.contains($0.id) }
        #expect(selected.count == ids.count)
        for item in selected {
            let features = ClaimFeatures(claim: item.claim, rarity: embeddings.termRarity)
            for source in Self.sourceResults(item) where source.provenance == .searchSnippet {
                #expect(VerdictAggregator.scores(of: source, features: features, rules: .default).refute == 0, Comment(rawValue: item.id))
            }
        }
    }

    // MARK: - ClaimReview

    private func review(_ rating: String, value: Double? = nil, best: Double? = nil, worst: Double? = nil,
                        claim: String = "A Terra é plana", cosine: Double = 0.9, e: Double = 0.8, c: Double = 0.05) -> ReviewEvidence {
        ReviewEvidence(claimReviewed: claim, rating: rating, value: value, best: best, worst: worst, cosine: cosine,
                       probabilities: .init(entailment: e, neutral: 1 - e - c, contradiction: c))
    }

    @Test("review_stance: taxonomias de rating em português")
    func reviewStance() {
        let rules = EvidenceRules.default.claimReview
        func stance(_ rating: String) -> (VerdictAggregator.ReviewSide, Double)? {
            VerdictAggregator.reviewStance(review(rating)).map { ($0.side, $0.score) }
        }
        #expect(stance("falso")?.0 == .refute && stance("falso")?.1 == rules.refute)
        #expect(stance("Falso")?.0 == .refute)
        #expect(stance("Enganoso")?.0 == .refute && stance("enganoso")?.1 == rules.refuteWeak)
        #expect(stance("Fora de contexto")?.1 == rules.refuteWeak)
        #expect(stance("Verdadeiro")?.0 == .support && stance("Verdadeiro")?.1 == rules.support)
        #expect(stance("#FATO")?.0 == .support)
        #expect(stance("Verdadeiro, mas") == nil)
        #expect(stance("Sem contexto") == nil)
        #expect(stance("Exagerado") == nil)
        #expect(stance("#FAKE")?.0 == .refute)
        #expect(stance("Não é verdade")?.0 == .refute)
        #expect(stance("???") == nil)
        // numeric ratings, only without text
        #expect(VerdictAggregator.reviewStance(review("", value: 1, best: 5, worst: 1))?.side == .refute)
        #expect(VerdictAggregator.reviewStance(review("", value: 5, best: 5, worst: 1))?.side == .support)
        #expect(VerdictAggregator.reviewStance(review("", value: 3, best: 5, worst: 1)) == nil)
        #expect(VerdictAggregator.reviewStance(review("", value: 3, best: 3, worst: 3)) == nil)
        #expect(VerdictAggregator.reviewStance(review("")) == nil)
    }

    @Test("review_matches: cosseno + entailment, ou cosseno altíssimo sem contradição e mesma polaridade")
    func reviewMatches() {
        let claim = "A Terra é plana"
        #expect(VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", cosine: 0.80, e: 0.6)))
        #expect(!VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", cosine: 0.70, e: 0.9)))
        #expect(!VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", cosine: 0.78, e: 0.2)))
        #expect(VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", cosine: 0.85, e: 0.2, c: 0.1)))
        #expect(!VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", cosine: 0.85, e: 0.2, c: 0.4)))
        #expect(!VerdictAggregator.reviewMatches(claim: claim, review: review("Falso", claim: "A Terra não é plana", cosine: 0.9, e: 0.3)))
    }

    @Test("Um ClaimReview casado decide e o trecho vira a checagem")
    func reviewDecides() throws {
        let features = ClaimFeatures(claim: "A Terra é plana")
        let source = SourceResult(url: "https://www.aosfatos.org/x", domain: "aosfatos.org", title: "Checagem", label: .neutral,
                                  confidence: 0, similarity: 0.9, excerpt: "", stance: .insufficient,
                                  claimReviews: [review("Falso")])
        let decision = VerdictAggregator.decide([source], features: features, temporalKind: .timeless)
        #expect(decision.verdict == .contradito)
        let shown = VerdictAggregator.applyingReviewExcerpts([source], decision: decision)
        #expect(shown[0].excerpt == "Checagem: Falso — A Terra é plana")
    }
}
