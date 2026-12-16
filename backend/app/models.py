# app/models.py
from beanie import Document
from pydantic import BaseModel, Field, EmailStr, field_validator
from bson.decimal128 import Decimal128
import uuid
import datetime
from decimal import Decimal
from typing import List, Dict, Any, Literal, Optional

# --- Beanie Document Models (for MongoDB) ---

class User(Document):
    """Represents a user account in the database."""
    model_config = {"arbitrary_types_allowed": True}
    user_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    
    # User credentials
    email: EmailStr
    hashed_password: Optional[str] = None
    full_name: str
    
    # Account status
    is_active: bool = True
    is_verified: bool = False
    # Incremented on logout so previously issued access/refresh tokens stop working.
    token_version: int = 0
    
    # Timestamps
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    last_login: Optional[datetime.datetime] = None
    
    class Settings:
        name = "users"
        indexes = ["email", "user_id"]

class Transaction(Document):
    """Represents a single transaction document in the database."""
    model_config = {"arbitrary_types_allowed": True}
    transaction_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    
    # Core transaction fields
    date: datetime.date
    description: str
    amount: Decimal
    category: str
    upload_id: str
    user_id: Optional[str] = None  # Link to user who uploaded this transaction

    # --- FIX IMPLEMENTED HERE ---
    # Add explicit fields for debit and credit to enable precise filtering.
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    # --- END OF FIX ---

    # Quarantine flag: set when OCR produces an absurd amount (e.g. merged
    # columns). Flagged rows stay visible in the table but are excluded from
    # dashboard/analytics aggregates so one bad row can't poison all totals.
    needs_review: bool = False

    @field_validator("amount", "debit", "credit", mode="before")
    @classmethod
    def normalize_decimal_values(cls, value):
        """Normalize MongoDB Decimal128 values before Pydantic validation."""
        if isinstance(value, Decimal128):
            return value.to_decimal()
        if value is None:
            return Decimal("0.00")
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))
    
    # Encrypted fields for sensitive data
    description_encrypted: Optional[str] = None  # Encrypted version of description
    reference_encrypted: Optional[str] = None  # Encrypted transaction reference
    narration_encrypted: Optional[str] = None  # Encrypted narration field

    class Settings:
        name = "transactions" # MongoDB collection name
        indexes = ["transaction_id", "user_id", "upload_id", "date", "category"]

class Upload(Document):
    """Represents a record of a file upload with comprehensive metadata."""
    model_config = {"arbitrary_types_allowed": True}
    
    # Basic info
    # Stable application-level identifier shared by the API, job queue, and UI.
    upload_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    file_hash: Optional[str] = None
    filename: str
    timestamp: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    user_id: Optional[str] = None  # Link to user who uploaded this statement
    
    # Processing metadata
    bank_name: Optional[str] = None
    extraction_method: Optional[str] = None  # PDFPLUMBER, GEMINI_TEXT, GEMINI_VISION
    processing_time_seconds: Optional[float] = None
    total_transactions: int = 0
    
    # File metadata
    file_size_bytes: Optional[int] = None
    page_count: Optional[int] = None
    
    # Status
    status: str = "processing"  # processing, completed, completed_with_warnings, failed
    error_message: Optional[str] = None
    
    # AI Insights
    insights: Optional[List[str]] = None
    
    # Background task status
    db_save_completed: bool = False
    vector_index_completed: bool = False
    insights_completed: bool = False
    enrichment_error: Optional[str] = None
    extraction_review: Optional[Dict[str, Any]] = None
    
    # Timestamps
    processed_at: Optional[datetime.datetime] = None
    
    class Settings:
        name = "uploads"
        indexes = ["upload_id", "user_id", "timestamp"]

class Correction(Document):
    """Represents a user-defined rule for correcting categories."""
    model_config = {"arbitrary_types_allowed": True}
    transaction_description_keyword: str
    correct_category: str
    user_id: Optional[str] = None # Personalized learning

    class Settings:
        name = "corrections"
        indexes = ["transaction_description_keyword", "user_id"]


class ProcessingJob(Document):
    """Durable, lease-based processing state shared by web and worker processes."""
    job_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    upload_id: str
    user_id: str
    parent_trace_id: Optional[str] = None
    trace_context: Dict[str, str] = Field(default_factory=dict)
    status: str = "queued"  # queued, running, completed, completed_with_warnings, failed, interrupted
    stage: str = "post_processing"
    error_message: Optional[str] = None
    # Per-stage outcomes, e.g. {"insights": "ok", "db": "ok", "vectors": "failed"}.
    # A job is only "completed" when persistence succeeded; anything else is
    # "completed_with_warnings" or "failed" — never silently completed.
    stages: Dict[str, str] = {}
    warnings: List[str] = []
    attempts: int = 0
    max_attempts: int = 5
    locked_by: Optional[str] = None
    lease_expires_at: Optional[datetime.datetime] = None
    next_attempt_at: Optional[datetime.datetime] = None
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    updated_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    started_at: Optional[datetime.datetime] = None
    completed_at: Optional[datetime.datetime] = None

    class Settings:
        name = "processing_jobs"
        indexes = ["job_id", "upload_id", "user_id", "status", "created_at", "lease_expires_at", "next_attempt_at"]


class ObservabilityTrace(Document):
    """Safe, user-scoped execution telemetry for the in-app dashboard."""
    trace_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    request_id: str
    otel_trace_id: Optional[str] = None
    parent_trace_id: Optional[str] = None
    score_export_status: str = "disabled"
    user_id: Optional[str] = None
    route: str
    operation: str
    status: str = "running"
    started_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    ended_at: Optional[datetime.datetime] = None
    duration_ms: float = 0.0
    events: List[Dict[str, Any]] = Field(default_factory=list)
    llm_calls: List[Dict[str, Any]] = Field(default_factory=list)
    evaluation_scores: List[Dict[str, Any]] = Field(default_factory=list)
    metrics: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)

    class Settings:
        name = "observability_traces"
        indexes = ["trace_id", "request_id", "user_id", "route", "status", "started_at"]


class ChatConversation(Document):
    """A durable, tenant-scoped financial chat conversation."""

    conversation_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    title: str = "New conversation"
    message_count: int = 0
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)
    updated_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)

    class Settings:
        name = "chat_conversations"
        indexes = ["conversation_id", "user_id", "updated_at"]


class ChatMessage(Document):
    """One server-owned message in a financial chat conversation."""

    message_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    conversation_id: str
    user_id: str
    sequence: int
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=12000)
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.utcnow)

    class Settings:
        name = "chat_messages"
        indexes = ["message_id", "conversation_id", "user_id", "sequence", "created_at"]

# --- Pydantic Models (for API request/response validation) ---

class CorrectionCreate(BaseModel):
    """Model for creating a new correction rule."""
    transaction_description_keyword: str
    correct_category: str
    user_id: Optional[str] = None

class Analysis(BaseModel):
    """Model for the financial analysis part of the report."""
    summary: Dict[str, Any]
    category_wise_split: Dict[str, float]
    insights: List[str]

class FullReport(BaseModel):
    """The final, complete report returned after processing a statement."""
    upload_id: str
    transactions: List[Dict[str, Any]]
    analysis: Analysis
    model_config = {"arbitrary_types_allowed": True}

class ChatQuery(BaseModel):
    """The request model for the chat endpoint."""
    query: str = Field(min_length=1, max_length=12000)
    conversation_id: Optional[str] = Field(default=None, max_length=64)
    # Kept for clients using the investment endpoint. Financial chat ignores it
    # and retrieves server-owned context from MongoDB instead.
    chat_history: Optional[List[Dict[str, str]]] = None
    page: int = 1  
    page_size: int = 50 

class ChatResponse(BaseModel):
    """The response model for the chat endpoint."""
    answer: str

class SingleStatementReport(BaseModel):
    """A report for a single statement within a batch."""
    filename: str
    upload_id: str
    transactions: List[Dict[str, Any]]
    analysis: Analysis
    model_config = {"arbitrary_types_allowed": True}

class BatchProcessRequest(BaseModel):
    """Model for the incoming batch request."""
    statements: List[Dict[str, str]] # Expects [{"filename": "doc1.pdf", "password": "pwd1"}, ...]

class BatchReport(BaseModel):
    """The final aggregated report for the entire batch."""
    total_statements_processed: int
    total_transactions_recorded: int
    statement_reports: List[SingleStatementReport]
    overall_analysis_summary: Dict[str, Any] # Aggregated summary from all analyses
    model_config = {"arbitrary_types_allowed": True}




# Add these new models to app/models.py

class MultiStatementRequest(BaseModel):
    """Request model for initiating multi-statement upload"""
    statement_count: int = Field(..., ge=1, le=10, description="Number of statements to process (1-10)")

class StatementFile(BaseModel):
    """Individual statement file info"""
    filename: str
    upload_id: str
    transaction_count: int
    status: str

class MultiStatementResponse(BaseModel):
    """Response for multi-statement processing"""
    total_statements: int
    processed_successfully: int
    failed_statements: int
    statements: List[StatementFile]
    combined_analysis: Analysis
    total_transactions: int
    message: str

# --- Authentication Models ---

def _normalize_email(value: EmailStr) -> str:
    """Store and look up emails case-insensitively."""
    return str(value).strip().lower()


class UserSignup(BaseModel):
    """Model for user signup request"""
    email: EmailStr
    password: str = Field(..., min_length=8, description="Password must be at least 8 characters")
    full_name: str = Field(..., min_length=2, description="Full name is required")

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr) -> str:
        return _normalize_email(value)

    @field_validator("password")
    @classmethod
    def password_within_bcrypt_limit(cls, value: str) -> str:
        # bcrypt only accepts up to 72 bytes; reject longer passphrases with 422
        # instead of letting hashing fail with a 500.
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes long")
        return value


class UserLogin(BaseModel):
    """Model for user login request"""
    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr) -> str:
        return _normalize_email(value)


class RefreshRequest(BaseModel):
    """Model for refresh-token request body"""
    refresh_token: str = Field(..., min_length=1)


class TokenResponse(BaseModel):
    """Model for token response"""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]

class UserResponse(BaseModel):
    """Model for user data response"""
    user_id: str
    email: str
    full_name: str
    is_verified: bool
    created_at: datetime.datetime
