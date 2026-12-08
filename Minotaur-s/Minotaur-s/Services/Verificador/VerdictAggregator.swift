import Foundation

/// Evidence v3: weighs relevant, independent evidence per editorial origin.
///
/// v0.5 declared DIVERGENTE whenever any single passage among ~24 NLI pairs crossed 0.50 in each
/// direction; spurious contradictions from off-topic passages made that the most common verdict
/// even for trivial facts. Now each passage must pass `EvidenceScorer`'s relevance gates, each
/// origin contributes once, republications and incompatible periods never vote, partial content
/// only reinforces a complete source, and DIVERGENTE requires a real opposing side: at least two
/// independent origins carrying a comparable share of the evidence.
enum VerdictAggregator {
    struct Vote: Equatable {
        let label: NLILabel
        let score: Double
        let origin: String
        let url: String
        let complete: Bool
    }
    struct Decision {
        let verdict: Verdict
        let votes: [Vote]
        let support: Double
        let refute: Double
        /// Matched ClaimReviews (by source URL) that decided the verdict; empty otherwise.
        var decidingReviews: [String: ReviewEvidence] = [:]
    }

    enum ReviewSide: Equatable { case support, refute }

    // MARK: - ClaimReview (v4)
    private static let ratingNone = try! NSRegularExpression(pattern: #"sem contexto|contextualizando|exagerad|imprecis|contraditori|subestimad|insustentavel|nao e bem assim|discutivel|cedo para|em analise|satira|opiniao|verdadeiro,? mas|de olho"#)
    private static let ratingWeakFalse = try! NSRegularExpression(pattern: #"enganos|distorcid|fora de contexto|parcialmente falso|descontextualizad"#)
    private static let ratingFalse = try! NSRegularExpression(pattern: #"falso|fake|montagem|mentir|boato|golpe|inventad|fabricad|manipulad|nao e verdade|errad|incorret"#)
    private static let ratingTrue = try! NSRegularExpression(pattern: #"verdadeir|\bfato\b|correto|\bverdade\b|confirmad|comprovad"#)
    private static func matches(_ regex: NSRegularExpression, _ text: String) -> Bool {
        regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil
    }

    /// Maps a fact-checker's rating (PT taxonomies of Aos Fatos, Lupa, g1, Estadão, Comprova) to a vote.
    /// Same regexes, same order as `evidence.review_stance`.
    static func reviewStance(_ review: ReviewEvidence, rules: ClaimReviewRules = EvidenceRules.default.claimReview) -> (side: ReviewSide, score: Double)? {
        let rating = ClaimAnalyzer.folded(review.rating)
        if !rating.isEmpty {
            if matches(ratingNone, rating) { return nil }
            if matches(ratingWeakFalse, rating) { return (.refute, rules.refuteWeak) }
            if matches(ratingFalse, rating) { return (.refute, rules.refute) }
            if matches(ratingTrue, rating) { return (.support, rules.support) }
            return nil
        }
        guard let value = review.value, let best = review.best, let worst = review.worst, best != worst else { return nil }
        let fraction = (value - worst) / (best - worst)
        return fraction <= 0.2 ? (.refute, rules.refute) : fraction >= 0.8 ? (.support, rules.support) : nil
    }

    /// The reviewed claim must be the user's claim, not a neighbouring hoax: close embeddings and either NLI
    /// entailment (reviewed ⇒ claim) or very close embeddings with no contradiction and the same polarity.
    static func reviewMatches(claim: String, review: ReviewEvidence, rules: ClaimReviewRules = EvidenceRules.default.claimReview) -> Bool {
        let probabilities = review.probabilities
        if review.cosine >= rules.minimumCosine && probabilities.entailment >= rules.minimumEntailment { return true }
        let samePolarity = EvidenceScorer.negates(claim) == EvidenceScorer.negates(review.claimReviewed)
        return review.cosine >= rules.minimumCosineLexical && probabilities.contradiction < rules.maximumContradiction && samePolarity
    }

    /// Strongest matched ClaimReview of a source.
    static func claimReviewVote(claim: String, source: SourceResult, rules: ClaimReviewRules = EvidenceRules.default.claimReview)
        -> (side: ReviewSide, score: Double, review: ReviewEvidence)? {
        guard rules.enabled else { return nil }
        var best: (side: ReviewSide, score: Double, review: ReviewEvidence)?
        for review in source.claimReviews {
            guard let stance = reviewStance(review, rules: rules), reviewMatches(claim: claim, review: review, rules: rules) else { continue }
            if best == nil || stance.score > best!.score { best = (stance.side, stance.score, review) }
        }
        return best
    }

    /// "Checagem: <rating> — <claimReviewed>" (≤ 300 characters), shown as the source excerpt when a review decides.
    static func reviewExcerpt(_ review: ReviewEvidence) -> String {
        let rating = review.rating.isEmpty ? "" : review.rating + " — "
        return String("Checagem: \(rating)\(review.claimReviewed)".prefix(300))
    }

    /// Sources whose excerpt shows the fact-checker's verdict when a ClaimReview decided.
    static func applyingReviewExcerpts(_ sources: [SourceResult], decision: Decision) -> [SourceResult] {
        guard !decision.decidingReviews.isEmpty else { return sources }
        return sources.map { source in
            guard let review = decision.decidingReviews[source.url] else { return source }
            var copy = source
            copy.excerpt = reviewExcerpt(review)
            return copy
        }
    }

    static func verdict(for sources: [SourceResult], features: ClaimFeatures? = nil,
                        temporalKind: ClaimContext.TemporalKind = .timeless, rules: EvidenceRules = .default) -> Verdict {
        decide(sources, features: features, temporalKind: temporalKind, rules: rules).verdict
    }

    static func contributingURLs(_ sources: [SourceResult], features: ClaimFeatures? = nil,
                                 temporalKind: ClaimContext.TemporalKind = .timeless, rules: EvidenceRules = .default) -> Set<String> {
        contributingURLs(decide(sources, features: features, temporalKind: temporalKind, rules: rules))
    }

    static func contributingURLs(_ decision: Decision) -> Set<String> {
        let winning: NLILabel? = decision.verdict == .confirmado ? .entailment : decision.verdict == .contradito ? .contradiction : nil
        return Set(decision.votes.filter { decision.verdict == .divergente || $0.label == winning }.map(\.url))
    }

    /// Strongest support/refutation of one source, before weighting.
    static func scores(of source: SourceResult, features: ClaimFeatures?, rules: EvidenceRules) -> (support: Double, refute: Double) {
        let scored = scoredSource(source, features: features, rules: rules)
        return (scored.support, scored.refute)
    }

    /// Passage scores of one source plus its matched ClaimReview, which replaces the opposing side
    /// (the agency's rating is the published verdict on this very claim).
    static func scoredSource(_ source: SourceResult, features: ClaimFeatures?, rules: EvidenceRules)
        -> (support: Double, refute: Double, review: (side: ReviewSide, score: Double, review: ReviewEvidence)?) {
        var support = 0.0, refute = 0.0
        // Search snippets (chunks Tavily returned for pages that were not read) only support.
        let noRefute = source.provenance == .searchSnippet && !rules.snippetRefute
        if source.evidence.isEmpty {
            // Legacy/aggregate-only sources: the article label is the only signal.
            if source.confidence >= 0.5 {
                if source.stance == .supports || source.stance == .mixed { support = source.confidence }
                if (source.stance == .refutes || source.stance == .mixed) && !noRefute { refute = source.confidence }
            }
        } else {
            for passage in source.evidence {
                if let features {
                    let score = EvidenceScorer.score(passage, features: features, rules: rules)
                    support = max(support, score.support); refute = max(refute, noRefute ? 0 : score.refute)
                } else {
                    let label = passage.probabilities.bestLabel
                    let probability = passage.probabilities.probability(of: label)
                    guard probability >= 0.5 else { continue }
                    if label == .entailment { support = max(support, probability) }
                    if label == .contradiction && !noRefute { refute = max(refute, probability) }
                }
            }
        }
        if features != nil, rules.discreditPage, TrustedDomain.profile(for: source.domain).kind == .encyclopedia,
           source.evidence.contains(where: { EvidenceScorer.discredits($0.text) }) {
            support = 0
        }
        // Fact-check titles state the verdict; their "support" for the claim is the quoted hoax.
        // A fact-check that quotes the circulating claim and labels it false refutes it.
        if let features, !source.evidence.isEmpty {
            let factCheck = TrustedDomain.profile(for: source.domain).kind == .factCheck
            let debunks = EvidenceScorer.debunks(source.title) || source.evidence.contains { EvidenceScorer.debunks($0.text) }
                || (factCheck && EvidenceScorer.negates(source.title) && !EvidenceScorer.negates(features.text))
            if factCheck && debunks { support = 0 }
            if debunks && support == 0 && !noRefute, source.evidence.contains(where: {
                let score = EvidenceScorer.score($0, features: features, rules: rules)
                return (score.reported || factCheck) && score.names == 1 && score.coverage >= 0.6
            }) {
                refute = max(refute, rules.debunkedReportScore)
            }
        }
        var matched: (side: ReviewSide, score: Double, review: ReviewEvidence)?
        if let features, let review = claimReviewVote(claim: features.text, source: source, rules: rules.claimReview) {
            matched = review
            if review.side == .refute { (support, refute) = (0, max(refute, review.score)) }
            else { (support, refute) = (max(support, review.score), 0) }
        }
        // One article rarely asserts both; the weaker side is usually NLI noise.
        if support > 0, refute > 0, min(support, refute) < rules.mixedMinimum {
            if support >= refute { refute = 0 } else { support = 0 }
        }
        return (support, refute, matched)
    }

    static func decide(_ sources: [SourceResult], features: ClaimFeatures?, temporalKind: ClaimContext.TemporalKind,
                       rules: EvidenceRules = .default) -> Decision {
        guard !sources.isEmpty else { return Decision(verdict: .naoEncontrado, votes: [], support: 0, refute: 0) }
        struct Origin { var support = 0.0, refute = 0.0, completeSupport = false, completeRefute = false }
        var origins: [String: Origin] = [:]
        var votes: [Vote] = []
        var reviewSides = Set<ReviewSide>()
        var reviewsBySide: [ReviewSide: [String: ReviewEvidence]] = [:]
        for source in sources where source.duplicateOf == nil && source.temporalAlignment != .incompatible {
            let kind = TrustedDomain.profile(for: source.domain).kind
            var complete = source.isEligible
            if kind == .encyclopedia && (temporalKind == .current || temporalKind == .recent) { complete = false }
            var weight = rules.weight(for: kind) * (complete ? 1 : rules.partialWeight)
            let (support, refute, review) = scoredSource(source, features: features, rules: rules)
            if let review {
                // The rating is structured data, readable even when the body is paywalled: the page counts as a
                // complete fact-check for this vote when its period is compatible.
                complete = complete || source.temporalAlignment == .compatible
                weight = rules.weight(for: .factCheck) * (complete ? 1 : rules.partialWeight)
                if complete {
                    reviewSides.insert(review.side)
                    reviewsBySide[review.side, default: [:]][source.url] = review.review
                }
            }
            if support > 0 { votes.append(Vote(label: .entailment, score: support, origin: source.originGroup, url: source.url, complete: complete)) }
            if refute > 0 { votes.append(Vote(label: .contradiction, score: refute, origin: source.originGroup, url: source.url, complete: complete)) }
            var origin = origins[source.originGroup, default: Origin()]
            origin.support = max(origin.support, support * weight)
            origin.refute = max(origin.refute, refute * weight)
            origin.completeSupport = origin.completeSupport || (complete && support > 0)
            origin.completeRefute = origin.completeRefute || (complete && refute > 0)
            origins[source.originGroup] = origin
        }
        let support = origins.values.reduce(0) { $0 + $1.support }
        let refute = origins.values.reduce(0) { $0 + $1.refute }
        let supportOrigins = origins.values.filter { $0.support > 0 }.count
        let refuteOrigins = origins.values.filter { $0.refute > 0 }.count
        func result(_ verdict: Verdict, reviews: [String: ReviewEvidence] = [:]) -> Decision {
            Decision(verdict: verdict, votes: votes.sorted { $0.score > $1.score }, support: support, refute: refute,
                     decidingReviews: reviews)
        }
        // A fact-checker's verdict on this very claim decides, unless fact-checkers disagree among themselves:
        // NLI "support" from news that merely repeats the hoax's words is not a real opposing side.
        if rules.claimReview.dominates, reviewSides.count == 1, let side = reviewSides.first {
            return result(side == .refute ? .contradito : .confirmado, reviews: reviewsBySide[side] ?? [:])
        }
        if support < rules.decideMinimum / 2 && refute < rules.decideMinimum / 2 { return result(.semInformacao) }
        let high = max(support, refute), low = min(support, refute)
        let weakerOrigins = support >= refute ? refuteOrigins : supportOrigins
        if low >= rules.divergenceMinimumSide && low >= rules.divergenceRatio * high && weakerOrigins >= rules.divergenceMinimumOrigins {
            return result(.divergente)
        }
        // A near tie between complete sources is a real conflict even with one origin per side.
        let completeBoth = origins.values.contains { $0.completeSupport } && origins.values.contains { $0.completeRefute }
        if completeBoth && low >= rules.decideMinimum && low >= rules.balancedRatio * high { return result(.divergente) }
        let supports = support >= refute
        let score = supports ? support : refute
        let count = supports ? supportOrigins : refuteOrigins
        // Snippets/partial reads decide only with `partialMinimumOrigins` independent origins.
        let complete = origins.values.contains { supports ? $0.completeSupport : $0.completeRefute }
        guard score >= rules.decideMinimum, complete || count >= rules.partialMinimumOrigins else { return result(.semInformacao) }
        if count == 1 && score < rules.singleOriginMinimum * rules.weight(for: .journalism) { return result(.semInformacao) }
        return result(supports ? .confirmado : .contradito)
    }
}
