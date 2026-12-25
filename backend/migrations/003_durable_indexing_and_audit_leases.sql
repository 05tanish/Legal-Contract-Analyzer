-- Run once against the production PostgreSQL database before deploying the
-- database-backed indexing worker and audit lease code.
ALTER TABLE contracts
    ADD COLUMN IF NOT EXISTS audit_lease_owner VARCHAR(36),
    ADD COLUMN IF NOT EXISTS audit_lease_expires_at TIMESTAMP;

CREATE INDEX IF NOT EXISTS ix_contracts_audit_lease_owner ON contracts (audit_lease_owner);
CREATE INDEX IF NOT EXISTS ix_contracts_audit_lease_expires_at ON contracts (audit_lease_expires_at);

CREATE TABLE IF NOT EXISTS indexing_jobs (
    id VARCHAR(36) PRIMARY KEY,
    contract_id VARCHAR(36) NOT NULL UNIQUE REFERENCES contracts(id) ON DELETE CASCADE,
    status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    available_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lease_owner VARCHAR(128),
    lease_expires_at TIMESTAMP,
    request_id VARCHAR(128),
    last_error VARCHAR(100),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_indexing_jobs_status ON indexing_jobs (status);
CREATE INDEX IF NOT EXISTS ix_indexing_jobs_available_at ON indexing_jobs (available_at);
CREATE INDEX IF NOT EXISTS ix_indexing_jobs_lease_owner ON indexing_jobs (lease_owner);
CREATE INDEX IF NOT EXISTS ix_indexing_jobs_lease_expires_at ON indexing_jobs (lease_expires_at);
