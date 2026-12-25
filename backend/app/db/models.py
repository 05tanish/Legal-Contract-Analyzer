from sqlalchemy import Column, String, Integer, Float, Text, Boolean, DateTime, Date, ForeignKey, JSON
from sqlalchemy.orm import relationship
from datetime import datetime
import uuid
from app.db.session import Base

def generate_uuid():
    return str(uuid.uuid4())

def utc_now():
    """Return timezone-naive UTC datetime for PostgreSQL compatibility"""
    return datetime.utcnow()

class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    email = Column(String(255), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=True) # nullable for Google OAuth users
    full_name = Column(String(255), nullable=True)
    avatar_url = Column(String(512), nullable=True)
    google_id = Column(String(128), unique=True, index=True, nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    contracts = relationship("Contract", back_populates="user", cascade="all, delete-orphan")

class Contract(Base):
    __tablename__ = "contracts"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    filename = Column(String(255), nullable=False)
    file_path = Column(String(512), nullable=False)
    file_hash = Column(String(64), index=True, nullable=False)
    file_size_bytes = Column(Integer, nullable=False)
    total_pages = Column(Integer, default=0)
    contract_type = Column(String(50), default="UNCLASSIFIED") # NDA, MSA, SAAS, EMPLOYMENT
    status = Column(String(30), default="PENDING") # PENDING, UPLOADING, PROCESSING, INDEXING, READY, FAILED
    cloudinary_url = Column(String(1024), nullable=True)
    cloudinary_public_id = Column(String(255), nullable=True) # Cloudinary public asset ID for deletion
    is_guest = Column(Boolean, default=False, index=True)      # True if uploaded in guest session
    guest_session_id = Column(String(64), nullable=True, index=True) # Session token for guest isolation
    expires_at = Column(DateTime, nullable=True, index=True)   # TTL timestamp for guest contracts
    cleanup_status = Column(String(30), default="NONE")        # NONE, PENDING, CLEANED, FAILED_QDRANT, FAILED_CLOUDINARY
    cleanup_retries = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)
    audit_lease_owner = Column(String(36), nullable=True, index=True)
    audit_lease_expires_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    user = relationship("User", back_populates="contracts")
    chunks = relationship("ContractChunk", back_populates="contract", cascade="all, delete-orphan")
    audits = relationship("AuditReport", back_populates="contract", cascade="all, delete-orphan")
    indexing_job = relationship("IndexingJob", back_populates="contract", uselist=False, cascade="all, delete-orphan")


class IndexingJob(Base):
    """Durable database-backed queue entry for contract indexing."""
    __tablename__ = "indexing_jobs"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    contract_id = Column(String(36), ForeignKey("contracts.id", ondelete="CASCADE"),
                         nullable=False, unique=True, index=True)
    status = Column(String(24), nullable=False, default="PENDING", index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    available_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    lease_owner = Column(String(128), nullable=True, index=True)
    lease_expires_at = Column(DateTime, nullable=True, index=True)
    request_id = Column(String(128), nullable=True)
    last_error = Column(String(100), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    completed_at = Column(DateTime, nullable=True)

    contract = relationship("Contract", back_populates="indexing_job")

class ContractChunk(Base):
    __tablename__ = "contract_chunks"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    contract_id = Column(String(36), ForeignKey("contracts.id", ondelete="CASCADE"), index=True, nullable=False)
    chunk_index = Column(Integer, nullable=False)
    page_number = Column(Integer, nullable=False)
    section_title = Column(String(255), nullable=True)
    content = Column(Text, nullable=False)
    parent_id = Column(String(36), nullable=True) # ID of enclosing parent section
    is_parent = Column(Boolean, default=False)
    qdrant_point_id = Column(String(36), nullable=True)
    metadata_json = Column(JSON, default=dict)

    contract = relationship("Contract", back_populates="chunks")

class Playbook(Base):
    __tablename__ = "playbooks"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text, nullable=True)
    rules_json = Column(JSON, nullable=False) # List of audit criteria rules
    is_default = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utc_now)

    audits = relationship("AuditReport", back_populates="playbook")

class AuditReport(Base):
    __tablename__ = "audit_reports"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    contract_id = Column(String(36), ForeignKey("contracts.id", ondelete="CASCADE"), index=True, nullable=False)
    playbook_id = Column(String(36), ForeignKey("playbooks.id"), nullable=True)
    overall_risk_score = Column(Float, default=0.0) # 0.0 to 100.0
    risk_level = Column(String(20), default="LOW") # LOW, MEDIUM, HIGH, CRITICAL
    executive_summary = Column(Text, nullable=True)
    status = Column(String(30), default="IN_PROGRESS") # IN_PROGRESS, COMPLETED, FAILED
    latency_ms = Column(Float, nullable=True)
    cost_usd = Column(Float, nullable=True)
    coverage_json = Column(JSON, nullable=True)
    potential_risk_score = Column(Float, default=0.0)
    potential_risk_count = Column(Integer, default=0)
    review_complete = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utc_now)

    contract = relationship("Contract", back_populates="audits")
    playbook = relationship("Playbook", back_populates="audits")
    findings = relationship("RiskFinding", back_populates="audit", cascade="all, delete-orphan")

class RiskFinding(Base):
    __tablename__ = "risk_findings"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    audit_id = Column(String(36), ForeignKey("audit_reports.id", ondelete="CASCADE"), index=True, nullable=False)
    clause_category = Column(String(100), nullable=False)
    severity = Column(String(20), nullable=False) # CRITICAL, HIGH, MEDIUM, LOW, ACCEPTABLE
    original_text = Column(Text, nullable=False)
    page_number = Column(Integer, nullable=False)
    section_reference = Column(String(100), nullable=True)
    playbook_rule = Column(Text, nullable=True)
    deviation_explanation = Column(Text, nullable=True)
    proposed_redline = Column(Text, nullable=True)
    is_verified = Column(Boolean, default=False)
    confidence_score = Column(Float, default=1.0)
    verification_status = Column(String(32), default="UNVERIFIED")
    verification_method = Column(String(64), nullable=True)
    matched_source_evidence = Column(Text, nullable=True)
    verification_confidence = Column(Float, default=0.0)
    analysis_method = Column(String(32), default="llm")
    document_match_found = Column(Boolean, default=False)
    document_match_pages = Column(JSON, default=list)

    audit = relationship("AuditReport", back_populates="findings")

# ----------------------------------------------------
# Indian Legal Research & Knowledge Models
# ----------------------------------------------------

class LegalStatute(Base):
    """Stores Indian Central and State Acts (Bare Acts)."""
    __tablename__ = "legal_statutes"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    act_name = Column(String(255), nullable=False, index=True) # e.g. "Indian Contract Act"
    act_year = Column(Integer, nullable=False, index=True)     # e.g. 1872
    act_number = Column(String(50), nullable=True)             # e.g. "Act No. 9 of 1872"
    short_title = Column(String(255), nullable=False)
    jurisdiction = Column(String(100), default="Central")      # Central or State name
    enactment_date = Column(Date, nullable=True)
    commencement_date = Column(Date, nullable=True)
    source_url = Column(String(512), nullable=True)
    status = Column(String(30), default="CURRENT")             # CURRENT, AMENDED, REPEALED
    created_at = Column(DateTime, default=utc_now)

    sections = relationship("LegalSection", back_populates="statute", cascade="all, delete-orphan")

class LegalSection(Base):
    """Stores individual sections and articles of Indian Acts and Constitution."""
    __tablename__ = "legal_sections"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    statute_id = Column(String(36), ForeignKey("legal_statutes.id", ondelete="CASCADE"), index=True, nullable=False)
    section_number = Column(String(50), nullable=False, index=True) # e.g. "27", "74", "Article 21"
    section_title = Column(String(255), nullable=True)             # e.g. "Agreement in restraint of trade, void"
    content = Column(Text, nullable=False)                         # Raw Bare Act text
    explanation_text = Column(Text, nullable=True)                 # Plain-language explanation
    illustrations_text = Column(Text, nullable=True)               # Statutory illustrations
    is_amended = Column(Boolean, default=False)
    amendment_year = Column(Integer, nullable=True)
    status = Column(String(30), default="CURRENT")                 # CURRENT, OMITTED, REPEALED
    qdrant_point_id = Column(String(36), nullable=True)

    statute = relationship("LegalStatute", back_populates="sections")

class CourtJudgment(Base):
    """Stores landmark Supreme Court and High Court decisions."""
    __tablename__ = "court_judgments"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    case_title = Column(String(255), nullable=False, index=True)   # e.g. "Percept D'Mark v. Zaheer Khan"
    neutral_citation = Column(String(100), unique=True, index=True) # e.g. "2006 INSC 190"
    standard_citation = Column(String(150), nullable=True)          # e.g. "(2006) 4 SCC 227"
    court_name = Column(String(100), nullable=False, default="Supreme Court of India")
    judgment_date = Column(Date, nullable=False, index=True)
    bench = Column(String(255), nullable=True)                     # Names of judges
    headnote = Column(Text, nullable=True)                         # Summary / subject
    ratio_decidendi = Column(Text, nullable=False)                 # Core legal test / precedent principle
    full_text_path = Column(String(512), nullable=True)
    source_url = Column(String(512), nullable=True)
    qdrant_point_id = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=utc_now)
