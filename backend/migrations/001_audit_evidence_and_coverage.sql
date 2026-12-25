-- Additive migration for explainable evidence verification and audit coverage.
-- Run once against the application database before deploying the matching API.
ALTER TABLE audit_reports
    ADD COLUMN IF NOT EXISTS coverage_json JSONB,
    ADD COLUMN IF NOT EXISTS potential_risk_score DOUBLE PRECISION NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS potential_risk_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS review_complete BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE risk_findings
    ADD COLUMN IF NOT EXISTS verification_status VARCHAR(32) NOT NULL DEFAULT 'UNVERIFIED',
    ADD COLUMN IF NOT EXISTS verification_method VARCHAR(64),
    ADD COLUMN IF NOT EXISTS matched_source_evidence TEXT,
    ADD COLUMN IF NOT EXISTS verification_confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS analysis_method VARCHAR(32) NOT NULL DEFAULT 'llm';

-- Historical reports did not persist rule coverage or full-quote verification.
-- Keep the report and findings intact, but do not describe its coverage as proven.
UPDATE audit_reports
SET review_complete = FALSE
WHERE coverage_json IS NULL;

UPDATE risk_findings
SET is_verified = FALSE,
    verification_status = 'UNVERIFIED',
    verification_method = COALESCE(verification_method, 'legacy_prefix_verification_unknown'),
    verification_confidence = 0
WHERE verification_method IS NULL;
