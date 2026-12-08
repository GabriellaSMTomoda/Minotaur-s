-- v4: the monthly lanes may be rebalanced with the PRODUCTION_CAP / EVALUATION_CAP Worker vars (defaults
-- 800 + 200). The provider's free plan stays the hard ceiling: production + evaluation <= 1000.
-- SQLite cannot alter CHECK constraints in place, so the table is rebuilt; every counter row is preserved.
CREATE TABLE search_budget_v2 (
  period TEXT PRIMARY KEY,
  production INTEGER NOT NULL DEFAULT 0 CHECK(production BETWEEN 0 AND 1000),
  evaluation INTEGER NOT NULL DEFAULT 0 CHECK(evaluation BETWEEN 0 AND 1000),
  minute INTEGER NOT NULL,
  burst INTEGER NOT NULL DEFAULT 0,
  CHECK(production + evaluation <= 1000)
);
INSERT INTO search_budget_v2 (period, production, evaluation, minute, burst)
  SELECT period, production, evaluation, minute, burst FROM search_budget;
DROP TABLE search_budget;
ALTER TABLE search_budget_v2 RENAME TO search_budget;
