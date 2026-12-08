import Foundation
import Testing
@testable import Minotaur_s

/// v4 (spike 16): encyclopedic discredit. Mirrors `DISCREDIT`, `discredit_guard` and `discredit_page` in
/// `evaluation/harness/evidence.py`.
struct EvidenceDiscreditTests {
    private func passage(_ text: String, e: Double) -> EvidencePassage {
        EvidencePassage(text: text, probabilities: .init(entailment: e, neutral: 0.98 - e, contradiction: 0.02), similarity: 0.8)
    }

    @Test("Descrição enciclopédica de uma crença não apoia a crença")
    func discreditedBeliefDoesNotSupport() {
        let features = ClaimFeatures(claim: "A Terra é plana.")
        let score = EvidenceScorer.score(passage("Terra plana é uma concepção arcaica do formato da Terra como um plano ou disco.", e: 0.95),
                                         features: features)
        #expect(score.support == 0)
        #expect(score.reasons.contains("support_blocked_reported"))
    }

    @Test("Página da Wikipédia que desacredita o tema não apoia com nenhuma frase")
    func discreditedPageDoesNotSupport() {
        let features = ClaimFeatures(claim: "A Terra é plana.")
        var source = SourceResult(url: "https://pt.wikipedia.org/wiki/Terra_plana", domain: "pt.wikipedia.org", title: "Terra plana",
                                  label: .entailment, confidence: 0.95, similarity: 0.8, excerpt: "x", originGroup: "pt.wikipedia.org")
        source.evidence = [passage("Terra plana é uma concepção arcaica do formato da Terra como um plano ou disco.", e: 0.95),
                           passage("Muitas culturas antigas concordavam sobre a cosmografia plana da Terra.", e: 0.87)]
        #expect(VerdictAggregator.scores(of: source, features: features, rules: .default).support == 0)
        var pageRuleOff = EvidenceRules.default
        pageRuleOff.discreditPage = false
        #expect(VerdictAggregator.scores(of: source, features: features, rules: pageRuleOff).support > 0)
    }
}
