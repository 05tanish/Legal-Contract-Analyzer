-- Add document-wide match metadata without modifying an already applied
-- evidence/coverage migration. This does not promote a match to page-verified.
ALTER TABLE risk_findings
    ADD COLUMN IF NOT EXISTS document_match_found BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS document_match_pages JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Legacy headline scores are retained as recorded. Findings are now explicitly
-- represented as potential until a fresh audit verifies their cited pages.
UPDATE audit_reports AS report
SET potential_risk_score = COALESCE((
        SELECT LEAST(100, SUM(CASE UPPER(finding.severity)
            WHEN 'CRITICAL' THEN 35 WHEN 'HIGH' THEN 20 WHEN 'MEDIUM' THEN 10
            WHEN 'LOW' THEN 5 ELSE 0 END))
        FROM risk_findings AS finding
        WHERE finding.audit_id = report.id AND UPPER(finding.severity) <> 'ACCEPTABLE'
    ), 0),
    potential_risk_count = COALESCE((
        SELECT COUNT(*) FROM risk_findings AS finding
        WHERE finding.audit_id = report.id AND UPPER(finding.severity) <> 'ACCEPTABLE'
    ), 0)
WHERE report.coverage_json IS NULL;
