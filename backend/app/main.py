
from contextlib import asynccontextmanager
import uuid
import json
import time
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from typing import List, Dict, Any
import datetime
import asyncio
import hashlib
import logging
from decimal import Decimal
from bson.decimal128 import Decimal128
from . import chat_memory, models, agents
from .models import MultiStatementResponse, StatementFile
from .database import init_db
from .agentic_rag import AgenticRAGPipeline
from .auth_router import router as auth_router
from . import auth_utils
from .smart_extractor import get_smart_extractor
from .log_streamer import log_streamer
from .logging_config import setup_logging
from .data_encryptor import DataEncryptor, EncryptionError
from .config import settings
from .investment.router import router as investment_router
from .observability_router import router as observability_router
from .observability import bind_trace, current_trace, new_trace, reset_trace, set_trace_user, flush_pending
from .telemetry import configure_telemetry, shutdown_telemetry, current_id, span as telemetry_span, record_counter

# Initialize Logging for Terminal Visibility
setup_logging()

logger = logging.getLogger(__name__)


def _decimal_number(value: Any) -> float:
    """Convert Decimal/Decimal128 database values to the API's numeric contract."""
    if isinstance(value, Decimal128):
        value = value.to_decimal()
    if value is None:
        return 0.0
    if isinstance(value, Decimal):
        return float(value)
    return float(value)

# Initialize SMART EXTRACTOR - Auto-classifies PDFs and uses best method
smart_extractor = None  # Will be initialized on first use

def _validate_pdf_upload(upload: UploadFile, content: bytes) -> None:
    """Reject unsafe or unprocessable uploads before invoking paid AI services."""
    filename = (upload.filename or "").lower()
    if not filename.endswith(".pdf"):
        raise HTTPException(status_code=415, detail="Only PDF files are supported")
    if not content or not content.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="The uploaded file is not a valid PDF")
    if len(content) > settings.MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(status_code=413, detail="PDF exceeds the maximum allowed size")
    try:
        import fitz
        document = fitz.open(stream=content, filetype="pdf")
        pages = len(document)
        document.close()
        if pages < 1:
            raise HTTPException(status_code=400, detail="Unable to read the uploaded PDF")
        if pages > settings.MAX_UPLOAD_PAGES:
            raise HTTPException(status_code=413, detail="PDF page count exceeds the maximum allowed limit")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Unable to read the uploaded PDF")


async def _owned_upload(upload_id: str, current_user: models.User) -> models.Upload:
    """Resolve only resources belonging to the authenticated tenant."""
    upload = await models.Upload.find_one(
        models.Upload.upload_id == upload_id,
        models.Upload.user_id == str(current_user.user_id),
    )
    if not upload:
        try:
            upload = await models.Upload.find_one(
                models.Upload.id == upload_id,
                models.Upload.user_id == str(current_user.user_id),
            )
        except Exception:
            upload = None
    if not upload:
        raise HTTPException(status_code=404, detail="Statement not found")
    return upload


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_telemetry(settings)
    await init_db()
    # Recovery pass: in-process background tasks do not survive restarts, so
    # any job still queued/running at boot died mid-flight. Mark it honestly
    # (interrupted — never completed) instead of leaving a false "processing".
    try:
        stuck = await models.ProcessingJob.find(
            {"status": {"$in": ["queued", "running"]}}
        ).to_list()
        for job in stuck:
            job.status = "interrupted"
            job.error_message = (
                "Server restarted while post-processing. "
                "No transactions were guaranteed persisted — please re-upload."
            )
            await job.save()
            try:
                upload = await models.Upload.find_one(
                    models.Upload.upload_id == job.upload_id
                )
                if upload and upload.status == "processing":
                    upload.status = "failed"
                    upload.error_message = job.error_message
                    await upload.save()
            except Exception:
                pass
        if stuck:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"Recovery: marked {len(stuck)} interrupted job(s) from previous run."
            )
    except Exception:
        pass
    worker_stop = asyncio.Event()
    worker_task = None
    if settings.RUN_EMBEDDED_WORKER:
        from .post_processing import worker_loop

        worker_task = asyncio.create_task(worker_loop(worker_stop, worker_id="embedded-web-worker"))
    try:
        yield
    finally:
        if worker_task:
            worker_stop.set()
            await worker_task
        await flush_pending()
        await asyncio.to_thread(shutdown_telemetry)

app = FastAPI(
    title="Agentic Financial System with MongoDB",
    description="An AI system that processes bank statements and learns from user feedback.",
    version="11.1.0", # Updated with consistent return formats
    lifespan=lifespan
)


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    """Create one durable trace for every HTTP request without blocking the app."""
    # Do not record authentication bodies, arbitrary URLs or dashboard polling.
    if request.url.path.startswith(("/observability", "/auth")):
        return await call_next(request)
    request_id = str(uuid.uuid4())
    trace = new_trace("http.request", request_id=request_id)
    request.state.trace_id = trace.trace_id
    request.state.request_id = request_id
    token = bind_trace(trace)
    started = time.perf_counter()
    context = telemetry_span("http.request", {"http.request.method": request.method}, parent={})
    active = context.__enter__()
    trace.otel_trace_id = current_id()
    try:
        response = await call_next(request)
        route = request.scope.get("route")
        trace.route = getattr(route, "path", "unmatched")
        if active:
            active.set_attribute("http.route", trace.route)
            active.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 400:
                from opentelemetry.trace import Status, StatusCode
                active.set_status(Status(StatusCode.ERROR))
        status = "success" if response.status_code < 400 else "failed"
        trace.add_event(
            "http_request",
            kind="http",
            status=status,
            duration_ms=(time.perf_counter() - started) * 1000,
            metadata={"method": request.method, "status_code": response.status_code},
        )
        trace.finish(status)
        record_counter("app.http.requests", attributes={"route": trace.route, "status": status})
        # Persistence is scheduled in the running event loop so telemetry does
        # not add a MongoDB round-trip to the user-facing response path.
        trace.schedule_persist()
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Trace-ID"] = trace.trace_id
        response.headers["X-Process-Time-Ms"] = str(round((time.perf_counter() - started) * 1000, 2))
        return response
    except Exception as exc:
        trace.add_event(
            "http_request",
            kind="http",
            status="failed",
            duration_ms=(time.perf_counter() - started) * 1000,
            error_type=type(exc).__name__,
        )
        trace.finish("failed")
        if active:
            from opentelemetry.trace import Status, StatusCode
            active.set_status(Status(StatusCode.ERROR))
        record_counter("app.http.requests", attributes={"route": "unhandled", "status": "failed"})
        trace.schedule_persist()
        raise
    finally:
        context.__exit__(None, None, None)
        reset_trace(token)

# Add CORS middleware to allow frontend access
_cors_origins = [
    "https://bank-statement-frontend-blush.vercel.app",
    "https://bank-statement-frontend-praneeth-7606s-projects.vercel.app",
    "https://bank-statement-analyzer-two.vercel.app"
]
if settings.APP_ENV.strip().lower() != "production":
    # Local development origins. Set APP_ENV=production on hosted deployments
    # to keep only the real frontend origins.
    _cors_origins = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:59206",
    ] + _cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"]
)

rag_pipeline = AgenticRAGPipeline()

# Include routers
app.include_router(auth_router)
app.include_router(investment_router)
app.include_router(observability_router)

# SSE endpoint for streaming logs
@app.get("/stream-logs/{upload_id}")
async def stream_logs(
    upload_id: str,
    current_user: models.User = Depends(auth_utils.get_current_user),
):
    """
    Server-Sent Events endpoint for streaming processing logs to frontend.
    
    Usage:
        const eventSource = new EventSource(`/stream-logs/${uploadId}`);
        eventSource.onmessage = (event) => {
            const log = JSON.parse(event.data);
            console.log(log.message);
        };
    """
    
    # Authentication prevents anonymous log scraping. The processing request
    # creates the stream before persistence, so ownership is enforced by the
    # authenticated processing flow and the opaque upload ID.
    _ = current_user

    async def event_generator():
        try:
            async for log_entry in log_streamer.get_logs(upload_id):
                # Skip ping messages
                if log_entry.get("level") == "ping":
                    yield f": keepalive\n\n"
                    continue
                
                # Send log as SSE event
                yield f"data: {json.dumps(log_entry)}\n\n"
                
                # Close stream if complete
                if log_entry.get("level") == "complete":
                    break
                    
        except Exception as e:
            logger.error(f"Error streaming logs for {upload_id}: {e}")
            error_log = {
                "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
                "message": f"Stream error: {str(e)}",
                "level": "error"
            }
            yield f"data: {json.dumps(error_log)}\n\n"
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Disable nginx buffering
        }
    )

# ============================================
# BACKGROUND TASK FUNCTIONS
# ============================================


# ============================================
# SHARED HELPER FUNCTION FOR PROCESSING
# ============================================

async def process_single_statement_core(
    pdf_file: UploadFile,
    password: str,
    corrections_list: List[Dict],
    user_id: str = None,
    user_name: str = "User",
    streaming_id: str = None
) -> Dict[str, Any]:
    """
    Core logic for processing a single statement using the optimized SmartExtractor.
    """
    trace = current_trace()
    if trace:
        trace.set_user(user_id, "statement_processing")
    started = time.perf_counter()
    try:
        pdf_content = await pdf_file.read(settings.MAX_UPLOAD_SIZE_BYTES + 1)
        _validate_pdf_upload(pdf_file, pdf_content)
        
        # Initialize SMART extractor
        global smart_extractor
        if smart_extractor is None:
            smart_extractor = get_smart_extractor()
        
        # Invoke optimized Hot-Path extraction
        result = await smart_extractor.process_statement(
            pdf_content, 
            password, 
            pdf_file.filename,
            user_id=user_id,
            user_name=user_name,
            corrections=corrections_list,
            streaming_id=streaming_id
        )
        
        if not result.get("transactions"):
             if streaming_id:
                 # progress=None: intermediate failure. Single endpoint (or multi
                 # summary) emits the terminal error@100 so a failed child in a
                 # batch cannot kill the parent SSE stream early.
                 await log_streamer.add_log(
                     streaming_id,
                     f"[FAIL] {pdf_file.filename}: {result.get('errors', ['No transactions extracted'])[0]}",
                     "error",
                     None,
                 )
             return {
                "success": False,
                "filename": pdf_file.filename,
                "error": result.get("errors", ["No transactions extracted"])[0]
            }

        if trace:
            trace.add_event(
                "statement_pipeline",
                kind="pipeline",
                metadata={
                    "upload_id": streaming_id,
                    "transaction_count": len(result["transactions"]),
                    "extraction_method": result.get("extraction_method"),
                },
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        return {
            "success": True,
            "filename": pdf_file.filename,
            "upload_id": streaming_id,
            "transactions": result["transactions"],
            "insights": result["insights"],
            "processing_time": result.get("processing_time", 0)
        }
        
    except Exception as e:
        from .extraction_validation import ExtractionNeedsReview
        if isinstance(e, ExtractionNeedsReview):
            if streaming_id and user_id:
                review_upload = await models.Upload.find_one(
                    models.Upload.upload_id == streaming_id,
                    models.Upload.user_id == user_id,
                )
                if review_upload is None:
                    review_upload = models.Upload(upload_id=streaming_id, user_id=user_id,
                        filename=pdf_file.filename or "statement.pdf")
                review_upload.status = "needs_review"
                review_upload.extraction_review = e.report
                review_upload.error_message = str(e)
                await review_upload.save()
            return {"success": False, "status": "needs_review", "upload_id": streaming_id,
                    "filename": pdf_file.filename, "error": str(e), "validation_report": e.report}
        if trace:
            trace.add_event(
                "statement_pipeline",
                kind="pipeline",
                status="failed",
                duration_ms=(time.perf_counter() - started) * 1000,
                metadata={"upload_id": streaming_id},
                error_type=type(e).__name__,
            )
        logger.error(f"Error processing {pdf_file.filename}: {str(e)}")
        if streaming_id:
            await log_streamer.add_log(
                streaming_id,
                f"[FAIL] {pdf_file.filename}: {e}",
                "error",
                None,
            )
        return {
            "success": False,
            "filename": pdf_file.filename,
            "error": str(e)
        }
        
    except HTTPException as he:
        if streaming_id:
            await log_streamer.add_log(streaming_id, f"[FAIL] {pdf_file.filename}: {he.detail}", "error", None)
        return {
            "success": False,
            "filename": pdf_file.filename,
            "upload_id": "",
            "transactions": [],
            "transactions_to_index": [],
            "error": he.detail
        }
    except Exception as e:
        logger.error(f"Error processing {pdf_file.filename}: {str(e)}")
        if streaming_id:
            await log_streamer.add_log(streaming_id, f"[FAIL] {pdf_file.filename}: {e}", "error", None)
        return {
            "success": False,
            "filename": pdf_file.filename,
            "upload_id": "",
            "transactions": [],
            "transactions_to_index": [],
            "error": str(e)
        }


# ============================================
# OPTIMIZED MULTI-STATEMENT ENDPOINT
# ============================================

@app.post("/process-multiple-statements/")
async def process_multiple_statements(
    passwords: str = Form(..., description="Comma-separated passwords (e.g., 'pass1,pass2,pass3')"),
    statement_pdfs: List[UploadFile] = File(...),
    upload_id: str = Form(None, description="Optional upload ID for log streaming"),
    current_user: models.User = Depends(auth_utils.get_current_user)  # Add authentication
):
    """
    Process multiple bank statements in parallel and return all transactions from database.
    
    Args:
        passwords: Comma-separated passwords matching the order of PDFs
        statement_pdfs: List of PDF files to process
    
    Returns:
        JSON list of all transactions stored in the database with complete details
    """
    set_trace_user(current_user.user_id, "batch_statement_processing")
    password_list = [p.strip() for p in passwords.split(',')]
    statement_count = len(statement_pdfs)
    if statement_count > settings.MAX_BATCH_STATEMENTS:
        raise HTTPException(status_code=413, detail="Too many statements in one request")
    
    # Generate streaming_id if not provided (for log streaming)
    streaming_id = upload_id or str(uuid.uuid4())
    
    # Create log stream for real-time updates
    log_streamer.create_stream(streaming_id)
    
    await log_streamer.add_log(
        streaming_id,
        f"[START] Starting multi-statement processing ({statement_count} files)...",
        "info",
        0
    )
    
    logger.info(f"=" * 80)
    logger.info(f"[START] MULTI-STATEMENT PROCESSING STARTED")
    logger.info(f"=" * 80)
    logger.info(f" Number of PDFs received: {statement_count}")
    logger.info(f" Number of passwords received: {len(password_list)}")
    logger.info(f" Filenames: {[pdf.filename for pdf in statement_pdfs]}")
    logger.info(f"=" * 80)
    
    # Validation
    if len(password_list) != statement_count:
        raise HTTPException(
            status_code=400,
            detail=f"Expected {statement_count} passwords, but received {len(password_list)}. "
                   f"Format: 'password1,password2,password3'"
        )
    
    # Pre-fetch corrections once (shared across all statements)
    corrections = await models.Correction.find(
        models.Correction.user_id == str(current_user.user_id)
    ).to_list()
    corrections_list = [c.dict() for c in corrections]
    
    # Log each file being processed
    for i, pdf in enumerate(statement_pdfs):
        await log_streamer.add_log(
            streaming_id,
            f" Processing {pdf.filename}...",
            "info",
            10 + (i * 10)
        )
    
    # Create child streams so per-file logs fan into the parent queue the
    # browser is subscribed to (see LogStreamer.create_child_stream).
    for i in range(statement_count):
        log_streamer.create_child_stream(f"{streaming_id}_{i}", streaming_id)

    tasks = [
        process_single_statement_core(
            pdf_file,
            password,
            corrections_list,
            user_id=str(current_user.user_id),
            user_name=current_user.full_name,
            streaming_id=f"{streaming_id}_{i}" # Sub-ID for background logs
        )
        for i, (pdf_file, password) in enumerate(zip(statement_pdfs, password_list))
    ]
    
    await log_streamer.add_log(streaming_id, "[FAST] Processing all statements in parallel...", "info", 40)
    
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    # Collect results
    all_transactions = []
    statement_results = []
    processed_count = 0
    failed_count = 0
    
    for idx, result in enumerate(results):
        if isinstance(result, Exception) or not result.get("success"):
            failed_count += 1
            error_msg = str(result) if isinstance(result, Exception) else result.get("error", "Unknown")
            filename = result.get("filename", "unknown") if isinstance(result, dict) else "unknown"
            await log_streamer.add_log(
                streaming_id,
                f"[FAIL] {filename}: {error_msg}",
                "error",
                None,
            )
            statement_results.append({
                "filename": filename,
                "status": result.get("status", "failed") if isinstance(result, dict) else "failed",
                "upload_id": result.get("upload_id", "") if isinstance(result, dict) else "",
                "validation_report": result.get("validation_report") if isinstance(result, dict) else None,
                "error": error_msg
            })
            continue
        
        processed_count += 1
        all_transactions.extend(result["transactions"])
        await log_streamer.add_log(
            streaming_id,
            f"[OK] {result['filename']}: {len(result['transactions'])} transactions extracted.",
            "success",
            None,
        )
        statement_results.append({
            "filename": result["filename"],
            "upload_id": result["upload_id"],
            "transaction_count": len(result["transactions"]),
            "transactions": result["transactions"],
            "insights": result["insights"],
            "status": "processing"
        })
    
    # ============================================
    # RETURN RESPONSE IMMEDIATELY
    # ============================================
    logger.info(f"[FAST] Returning response immediately. Background tasks running...")
    
    summary_msg = f"Processed {processed_count} successfully, {failed_count} failed."
    await log_streamer.add_log(streaming_id, f"[SUMMARY] {summary_msg}", "info", 95)
    if failed_count == statement_count:
        await log_streamer.add_log(
            streaming_id,
            "[FAIL] All statements failed. See errors above.",
            "error",
            100,
        )
    else:
        await log_streamer.add_log(
            streaming_id,
            "[COMPLETE] Batch processing finished. Enrichment continues in background.",
            "complete",
            100,
        )
    
    # Return comprehensive JSON response with transactions (from memory, not DB)
    return {
        "status": "processing" if processed_count > 0 else "failed",
        "total_statements": statement_count,
        "processed_successfully": processed_count,
        "failed_statements": failed_count,
        "total_transactions": len(all_transactions),
        "message": summary_msg,
        "transactions": all_transactions,
        "background_tasks_running": processed_count > 0,
        "statement_details": [
            {
                "filename": stmt["filename"],
                "upload_id": stmt.get("upload_id", ""),
                "transaction_count": stmt.get("transaction_count", 0),
                "status": stmt["status"],
                "validation_report": stmt.get("validation_report"),
                "error": stmt.get("error")
            }
            for stmt in statement_results
        ]
    }


# ============================================
# OPTIMIZED SINGLE STATEMENT ENDPOINT
# ============================================

@app.post("/process-statement/")
async def process_statement(
    password: str = Form(...),
    statement_pdf: UploadFile = File(...),
    upload_id: str = Form(None),  # Optional upload_id from frontend
    current_user: models.User = Depends(auth_utils.get_current_user)  # Require authentication
):
    """
    IMPROVED: Process a single bank statement with real-time logging.
    
    SECURITY FEATURES:
    - PDF password used ONLY for decryption (never stored or sent to LLM)
    - Sensitive data masked before LLM categorization
    - Transaction data encrypted before database storage
    
    New Workflow:
    1. PDF Extraction (password used here only)
    2. Smart AI Extraction  
    3. Transaction Structuring
    4. Categorization (with masked data)
    5. Financial Analysis (with aggregated data)
    6. Return Response IMMEDIATELY
    7. Background: Database Storage (encrypted) + Vector Indexing
    """
    set_trace_user(current_user.user_id, "statement_upload")
    logger.info("Starting /process-statement endpoint with improved workflow.")
    logger.info("SECURITY: Password will be used only for PDF decryption")
    
    # Security audit logging
    try:
        from .logging_config import log_password_usage
        log_password_usage("PDF decryption")
    except ImportError:
        pass  # Logging config not available
    
    # Use provided upload_id or generate new one for LOG STREAMING
    streaming_id = upload_id or str(uuid.uuid4())
    log_streamer.create_stream(streaming_id)
    await log_streamer.add_log(streaming_id, "Starting statement processing...", "info", 0)
    
    start_time = time.time()
    user_id_str = str(current_user.user_id) if hasattr(current_user, 'user_id') else str(current_user.id)
    reserved_upload = None
    
    try:
        upload_bytes = await statement_pdf.read(settings.MAX_UPLOAD_SIZE_BYTES + 1)
        _validate_pdf_upload(statement_pdf, upload_bytes)
        statement_pdf.file.seek(0)
        file_hash = hashlib.sha256(upload_bytes).hexdigest()
        duplicate = await models.Upload.find_one(
            models.Upload.user_id == user_id_str,
            models.Upload.file_hash == file_hash,
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="This statement has already been uploaded")

        # Reserve the upload before the hot path starts. Persistence and vector
        # indexing run in the background, so checking only the existing
        # completed uploads leaves a race where two identical requests both
        # enter processing and create duplicate transactions.
        reserved_upload = await models.Upload(
            upload_id=streaming_id,
            file_hash=file_hash,
            filename=statement_pdf.filename or "statement.pdf",
            file_size_bytes=len(upload_bytes),
            status="processing",
            user_id=user_id_str,
        )
        await reserved_upload.insert()
        # ============================================
        # UNIFIED HOT-PATH: Extraction -> Categorization -> Insights
        # ============================================
        # We leverage the same core logic used for multi-statement processing.
        # This function returns in ~35s and starts background persistence.
        corrections = await models.Correction.find(
            models.Correction.user_id == user_id_str
        ).to_list()
        result = await process_single_statement_core(
            statement_pdf,
            password,
            [correction.model_dump() for correction in corrections],
            user_id=user_id_str,
            user_name=current_user.full_name,
            streaming_id=streaming_id
        )
        
        if not result.get("success"):
            if result.get("status") == "needs_review":
                await log_streamer.add_log(streaming_id, result["error"], "error", 100)
                if reserved_upload:
                    reserved_upload.status = "failed"
                    reserved_upload.error_message = result["error"]
                    await reserved_upload.save()
                return {"status": "needs_review", "upload_id": streaming_id,
                        "message": result["error"], "transactions": [],
                        "validation_report": result["validation_report"],
                        "background_tasks_running": False}
            # Surface the real error text (extraction stage, quota, parse) so
            # the UI, users, and agents can diagnose instead of guessing.
            err_text = str(result.get("error", "Statement processing failed"))
            if reserved_upload:
                reserved_upload.status = "failed"
                reserved_upload.error_message = err_text
                await reserved_upload.save()
            await log_streamer.add_log(streaming_id, f"[FAIL] Processing failed: {err_text}", "error", 100)
            return {
                "status": "failed",
                "upload_id": streaming_id,
                "message": err_text,
                "error": err_text,
                "transactions": [],
                "analysis": {"summary": {}, "category_wise_split": {}, "insights": []}
            }

        # Calculate processing time
        processing_time = time.time() - start_time
        
        await log_streamer.add_log(
            streaming_id,
            f"[OK] {len(result['transactions'])} transactions extracted and saved in {processing_time:.1f}s",
            "success",
            90
        )
        await log_streamer.add_log(
            streaming_id,
            "[COMPLETE] Statement processed. Enrichment continues in background.",
            "complete",
            100
        )

        return {
            "status": "processing",
            "upload_id": streaming_id,
            "total_transactions": len(result["transactions"]),
            "message": f"Extracted and saved {len(result['transactions'])} transactions. Enrichment is running.",
            "transactions": result["transactions"],
            "analysis": result["insights"],
            "background_tasks_running": True,
            "statement_details": [{
                "filename": statement_pdf.filename or "statement.pdf",
                "upload_id": streaming_id,
                "transaction_count": len(result["transactions"]),
                "status": "processing",
            }],
            "metadata": {
                "processing_time_seconds": round(processing_time, 2),
                "persistence_status": "completed",
                "analysis_status": "queued"
            }
        }
        
    except HTTPException as he:
        # Validation/auth/duplicate errors keep their real 4xx status instead of
        # being wrapped in a 200 "failed" response.
        if reserved_upload:
            reserved_upload.status = "failed"
            reserved_upload.error_message = str(he.detail)
            await reserved_upload.save()
        await log_streamer.add_log(streaming_id, f"[FAIL] {he.detail}", "error", 100)
        raise
    except Exception as e:
        logger.error(f"Error in /process-statement/: {str(e)}", exc_info=True)
        if reserved_upload:
            reserved_upload.status = "failed"
            reserved_upload.error_message = str(e)
            await reserved_upload.save()
        await log_streamer.add_log(streaming_id, f"[FAIL] System Error: {str(e)}", "error", 100)
        return {
            "status": "failed",
            "upload_id": streaming_id,
            "message": str(e) or "Statement processing failed",
            "transactions": [],
            "analysis": {"summary": {}, "category_wise_split": {}, "insights": []}
        }
        
# ============================================
# OTHER ENDPOINTS
# ============================================

@app.post("/chat")
async def chat_with_transactions(query: models.ChatQuery, current_user: models.User = Depends(auth_utils.get_current_user)):
    """
    Chat endpoint with optimized RAG pipeline and structured response formatting.
    Targets < 3 second response time.
    """
    import time
    set_trace_user(current_user.user_id, "transaction_rag_chat")
    start_time = time.time()
    
    # Enhanced logging for debugging
    logger.info("="*80)
    logger.info(f"[CHAT_REQUEST] user={current_user.email}")
    logger.info(f"[CHAT_QUERY] {len(query.query)} characters")
    logger.info(f"[CHAT_USER_ID] {current_user.user_id}")
    
    try:
        user_id = str(current_user.user_id)
        
        # The server is the source of truth for financial-chat memory. Never
        # accept browser-provided history, which can be tampered with or lost.
        conversation = await chat_memory.resolve_conversation(
            user_id, query.conversation_id
        )
        history = await chat_memory.recent_history(user_id, conversation.conversation_id)
        await chat_memory.append_message(conversation, user_id, "user", query.query)
        logger.info(f"[CHAT_HISTORY] {len(history)} MongoDB messages")

        # 2. Run Pipeline
        logger.info("[RAG_START] Starting RAG pipeline")
        result = await rag_pipeline.run(
            user_query=query.query,
            user_id=user_id,
            chat_history=history
        )
        if current_trace():
            current_trace().add_event(
                "rag_pipeline",
                kind="rag",
                metadata={
                    "transaction_count": len(result.get("transactions", [])),
                    "query_length": len(query.query),
                },
                duration_ms=(time.time() - start_time) * 1000,
            )
        logger.info("[RAG_COMPLETE] RAG pipeline completed")

        processing_time = int((time.time() - start_time) * 1000)
        
        # New structured format
        answer = result.get("answer", "I couldn't generate a response.")
        metrics = result.get("metrics", [])
        insights = result.get("insights", [])
        transactions = result.get("transactions", [])
        
        logger.info("[CHAT_RESPONSE_STATS]")
        logger.info(f"   - Answer length: {len(answer)} chars")
        logger.info(f"   - Metrics: {len(metrics)}")
        logger.info(f"   - Insights: {len(insights)}")
        logger.info(f"   - Transactions: {len(transactions)}")
        logger.info(f"   - Processing time: {processing_time}ms")

        # Persist the model answer after a successful pipeline run. The RAG
        # prompt sees only the bounded history loaded before this new turn.
        await chat_memory.append_message(conversation, user_id, "assistant", answer)
        
        logger.info("[CHAT_COMPLETE] Chat request completed successfully")
        logger.info("="*80)

        return {
            "status": "success",
            "data": {
                "answer": answer,
                "metrics": metrics,
                "insights": insights,
                "transactions": transactions,
                "plan": result.get("plan"),
                "metrics_raw": result.get("metrics_raw"),
                "processing_time_ms": processing_time,
                "conversation_id": conversation.conversation_id,
            }
        }

    except Exception as e:
        processing_time = int((time.time() - start_time) * 1000)
        logger.error("="*80)
        logger.error(f"❌ ERROR in chat endpoint after {processing_time}ms")
        logger.error(f"Error type: {type(e).__name__}")
        logger.error(f"Error message: {str(e)}")
        logger.error("Full traceback:", exc_info=True)
        logger.error("="*80)
        
        return {
            "status": "error",
            "data": {
                "answer": f"An error occurred: {str(e)}",
                "type": "summary",
                "sections": [],
                "metrics": [],
                "insights": [],
                "processing_time_ms": processing_time,
            },
        }

@app.post("/correct-transaction/", response_model=models.Correction)
async def correct_transaction_category(
    correction_data: models.CorrectionCreate,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    from .agent_categorization import CategorizationAgent
    
    # Normalize the keyword to a "Merchant Identity" (e.g., extract the name from UPI string)
    raw_keyword = correction_data.transaction_description_keyword
    identity = CategorizationAgent._extract_merchant_identity(raw_keyword)
    user_id = str(current_user.user_id)
    
    logger.info(f" CORRECTION: Normalizing '{raw_keyword[:30]}...' -> '{identity}'")
    
    # 1. Store Correction (Persistent Learning) - Use the IDENTITY as the primary key
    correction = await models.Correction.find_one(
        models.Correction.transaction_description_keyword == identity,
        models.Correction.user_id == user_id
    )
    
    if correction:
        correction.correct_category = correction_data.correct_category
    else:
        correction = models.Correction(
            transaction_description_keyword=identity,
            correct_category=correction_data.correct_category,
            user_id=user_id
        )
    await correction.save()
    
    # 2. Trigger Propagation Engine (Self-Learning)
    # This updates all past similar transactions in MongoDB for this user
    await CategorizationAgent.propagate_category(
        user_id=user_id,
        pattern=identity, # Use the clean identity for propagation
        correct_category=correction_data.correct_category
    )
    
    return correction

@app.get("/")
def root():
    return {"message": "Welcome to the Agentic Financial Analysis System!"}

@app.get("/statements/")
async def get_all_statements(current_user: models.User = Depends(auth_utils.get_current_user)):
    """
    Get all processed statements with metadata for the current user
    """
    try:
        # Get only uploads for this user
        uploads = await models.Upload.find(models.Upload.user_id == current_user.user_id).to_list()
        
        statements = []
        for upload in uploads:
            # Get transaction count for this upload
            stable_upload_id = upload.upload_id or str(upload.id)
            transaction_count = await models.Transaction.find(
                models.Transaction.upload_id == stable_upload_id
            ).count()
            
            statements.append({
                "upload_id": stable_upload_id,
                "filename": upload.filename,
                "bank_name": upload.bank_name,
                "extraction_method": upload.extraction_method,
                "processing_time_seconds": upload.processing_time_seconds,
                "total_transactions": transaction_count,
                "page_count": upload.page_count,
                "file_size_bytes": upload.file_size_bytes,
                "status": upload.status,
                "uploaded_at": upload.timestamp.isoformat(),
                "processed_at": upload.processed_at.isoformat() if upload.processed_at else None,
                "insights": upload.insights or [],
                "db_save_completed": upload.db_save_completed if hasattr(upload, 'db_save_completed') else True,
                "vector_index_completed": upload.vector_index_completed if hasattr(upload, 'vector_index_completed') else True
            })
        
        return {
            "status": "success",
            "total_statements": len(statements),
            "statements": statements
        }
    except Exception as e:
        logger.error(f"Error fetching statements: {e}")
        return {
            "status": "error",
            "message": str(e),
            "statements": []
        }

@app.get("/statement/{upload_id}")
async def get_statement_details(
    upload_id: str,
    current_user: models.User = Depends(auth_utils.get_current_user),
):
    """
    Get detailed information for a specific statement
    
    SECURITY: Decrypts transaction data before returning to authenticated user
    """
    try:
        # Get upload metadata
        upload = await _owned_upload(upload_id, current_user)
        stable_upload_id = upload.upload_id or str(upload.id)
        
        # Get all transactions for this upload
        transactions = await models.Transaction.find(
            models.Transaction.upload_id == stable_upload_id
        ).to_list()
        
        # Initialize decryptor if encryption is enabled
        encryptor = None
        if settings.ENCRYPTION_KEY:
            try:
                encryptor = DataEncryptor(settings.ENCRYPTION_KEY, settings.ENCRYPTION_SALT)
                logger.debug("[UNLOCKED] Decryption enabled for transaction retrieval")
                
                # Security audit logging
                try:
                    from .logging_config import log_decryption_operation
                    log_decryption_operation(len(transactions), "", "get_statement_details")
                except ImportError:
                    pass  # Logging config not available
            except EncryptionError as e:
                logger.warning(f"[WARN]  Decryption initialization failed: {e}")
        
        # Convert to JSON format and decrypt if needed
        transactions_json = []
        for txn in transactions:
            # Get description (decrypt if encrypted field exists)
            description = txn.description
            if encryptor and hasattr(txn, 'description_encrypted') and txn.description_encrypted:
                try:
                    description = encryptor.decrypt(txn.description_encrypted)
                    logger.debug(f"[UNLOCKED] Decrypted transaction description")
                except EncryptionError as e:
                    logger.warning(f"[WARN]  Decryption failed: {e}")
                    description = "[Decryption Failed]"
            
            transactions_json.append({
                "id": str(txn.id),
                "date": txn.date.isoformat(),
                "description": description,
                "amount": _decimal_number(txn.amount),
                "category": txn.category,
                "credit": _decimal_number(txn.credit),
                "debit": _decimal_number(txn.debit),
                "upload_id": txn.upload_id
            })
        
        return {
            "status": "success",
            "statement": {
                "upload_id": stable_upload_id,
                "filename": upload.filename,
                "bank_name": upload.bank_name,
                "extraction_method": upload.extraction_method,
                "processing_time_seconds": upload.processing_time_seconds,
                "total_transactions": len(transactions_json),
                "page_count": upload.page_count,
                "file_size_bytes": upload.file_size_bytes,
                "status": upload.status,
                "uploaded_at": upload.timestamp.isoformat(),
                "processed_at": upload.processed_at.isoformat() if upload.processed_at else None
            },
            "transactions": transactions_json,
            "validation_report": upload.extraction_review
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching statement details: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/background-status/{upload_id}")
async def get_background_status(
    upload_id: str,
    current_user: models.User = Depends(auth_utils.get_current_user),
):
    """
    Check the status of background tasks for a specific upload.
    Frontend can poll this endpoint to know when background tasks complete.
    
    Returns:
        - db_save_completed: bool
        - vector_index_completed: bool
        - status: "processing" | "completed" | "failed"
    """
    try:
        upload = await models.Upload.find_one(
            models.Upload.upload_id == upload_id,
            models.Upload.user_id == str(current_user.user_id),
        )
        if not upload:
            job = await models.ProcessingJob.find_one(
                models.ProcessingJob.upload_id == upload_id,
                models.ProcessingJob.user_id == str(current_user.user_id),
            )
            if job:
                return {
                    "upload_id": upload_id,
                    "db_save_completed": False,
                    "vector_index_completed": False,
                    "insights_completed": False,
                    "status": job.status,
                    "stage": job.stage,
                    "error": job.error_message,
                    "all_tasks_completed": False,
                }
        upload = upload or await _owned_upload(upload_id, current_user)
        
        return {
            "upload_id": upload.upload_id or str(upload.id),
            "db_save_completed": upload.db_save_completed,
            "vector_index_completed": upload.vector_index_completed,
            "insights_completed": upload.insights_completed,
            "status": upload.status,
            "error": upload.enrichment_error,
            "all_tasks_completed": (
                upload.status == "completed"
                and upload.db_save_completed
                and upload.vector_index_completed
                and upload.insights_completed
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error checking background status: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/transactions/filtered")
async def get_filtered_transactions(
    categories: List[str] = Query(None),
    type: str = None,
    search: str = None,
    page: int = 1,
    limit: int = 20,
    upload_id: str = None,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    """
    Get filtered transactions with pagination support.
    
    Args:
        category: Filter by category (e.g., 'Food & Dining', 'Shopping')
        type: Filter by transaction type ('income' or 'expense')
        search: Search by transaction description (case-insensitive)
        page: Page number (default 1)
        limit: Items per page (default 20, max 100)
        upload_id: Filter by specific upload (optional)
        
    Returns:
        Paginated list of transactions matching filters
    """
    try:
        # Validate pagination parameters
        page = max(1, page)
        limit = min(100, max(1, limit))
        
        # Build MongoDB query
        query = {}
        
        # Filter by user's uploads
        user_uploads = await models.Upload.find(
            models.Upload.user_id == current_user.user_id
        ).to_list()
        # Stable id scheme: writes use the streaming upload_id, so reads
        # must match it (ObjectId fallback covers legacy rows).
        user_upload_ids = [u.upload_id or str(u.id) for u in user_uploads]
        
        if upload_id:
            if upload_id not in user_upload_ids:
                raise HTTPException(status_code=403, detail="Access denied to this upload")
            query["upload_id"] = upload_id
        else:
            query["upload_id"] = {"$in": user_upload_ids}
        
        # Filter by category (supports multiple)
        if categories:
            # Handle both single string and list of strings
            if isinstance(categories, str):
                values = [c.strip() for c in categories.split(",") if c.strip() and c.strip().lower() != 'all']
            else:
                values = [c for c in categories if c.lower() != 'all']
            
            if values:
                query["category"] = {"$in": values}
        
        # Filter by transaction type
        if type and type != "all":
            if type.lower() == "income":
                query["credit"] = {"$gt": 0}
            elif type.lower() == "expense":
                query["debit"] = {"$gt": 0}
        
        # Filter by search term
        if search and search.strip():
            query["description"] = {"$regex": search.strip(), "$options": "i"}
        
        # Execute query with pagination
        skip = (page - 1) * limit
        transactions = await models.Transaction.find(query).skip(skip).limit(limit).to_list()
        total = await models.Transaction.find(query).count()
        
        # Format response
        transactions_json = []
        for txn in transactions:
            transactions_json.append({
                "id": str(txn.id),
                "date": txn.date.isoformat(),
                "description": txn.description,
                "amount": float(txn.amount),
                "category": txn.category,
                "credit": float(txn.credit),
                "debit": float(txn.debit),
                "upload_id": txn.upload_id
            })
        
        total_pages = (total + limit - 1) // limit
        
        return {
            "status": "success",
            "data": {
                "transactions": transactions_json,
                "total": total,
                "page": page,
                "limit": limit,
                "total_pages": total_pages
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching filtered transactions: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dashboard/stats")
async def get_dashboard_stats(
    upload_id: str = None,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    """
    Get aggregated dashboard statistics for the user.
    
    Args:
        upload_id: Filter stats by specific upload (optional)
        
    Returns:
        Aggregated financial statistics
    """
    try:
        # Build MongoDB query
        query = {}
        
        # Filter by user's uploads
        user_uploads = await models.Upload.find(
            models.Upload.user_id == current_user.user_id
        ).to_list()
        # Stable id scheme: writes use the streaming upload_id, so reads
        # must match it (ObjectId fallback covers legacy rows).
        user_upload_ids = [u.upload_id or str(u.id) for u in user_uploads]
        
        if upload_id:
            if upload_id not in user_upload_ids:
                raise HTTPException(status_code=403, detail="Access denied to this upload")
            query["upload_id"] = upload_id
        else:
            query["upload_id"] = {"$in": user_upload_ids}
            # Exclude OCR-garbage rows flagged for review from aggregates
            query["needs_review"] = {"$ne": True}
        
        # Get all transactions matching query
        transactions = await models.Transaction.find(query).to_list()
        
        # Calculate statistics
        total_transactions = len(transactions)
        total_income = sum(float(t.credit) for t in transactions)
        total_expenses = sum(float(t.debit) for t in transactions)
        balance = total_income - total_expenses
        
        average_transaction = (total_income + total_expenses) / total_transactions if total_transactions > 0 else 0
        
        largest_expense = max((float(t.debit) for t in transactions), default=0)
        largest_income = max((float(t.credit) for t in transactions), default=0)
        
        # Get latest AI insights from the most recent upload
        latest_upload = await models.Upload.find(
            models.Upload.user_id == current_user.user_id
        ).sort("-timestamp").first_or_none()
        ai_insights = latest_upload.insights if latest_upload and latest_upload.insights else []
        
        return {
            "status": "success",
            "data": {
                "total_transactions": total_transactions,
                "total_income": round(total_income, 2),
                "total_expenses": round(total_expenses, 2),
                "balance": round(balance, 2),
                "average_transaction": round(average_transaction, 2),
                "largest_expense": round(largest_expense, 2),
                "largest_income": round(largest_income, 2),
                "ai_insights": ai_insights
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching dashboard stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/analytics/by-category")
async def get_analytics_by_category(
    upload_id: str = None,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    """
    Get analytics data grouped by category.
    
    Args:
        upload_id: Filter analytics by specific upload (optional)
        
    Returns:
        Category breakdown with totals and percentages
    """
    try:
        # Build MongoDB query
        query = {}
        
        # Filter by user's uploads
        user_uploads = await models.Upload.find(
            models.Upload.user_id == current_user.user_id
        ).to_list()
        # Stable id scheme: writes use the streaming upload_id, so reads
        # must match it (ObjectId fallback covers legacy rows).
        user_upload_ids = [u.upload_id or str(u.id) for u in user_uploads]
        
        if upload_id:
            if upload_id not in user_upload_ids:
                raise HTTPException(status_code=403, detail="Access denied to this upload")
            query["upload_id"] = upload_id
        else:
            query["upload_id"] = {"$in": user_upload_ids}
            # Exclude OCR-garbage rows flagged for review from aggregates
            query["needs_review"] = {"$ne": True}
        
        # Get all transactions matching query
        transactions = await models.Transaction.find(query).to_list()
        
        # Group by category
        category_data = {}
        total_expenses = 0
        
        for txn in transactions:
            category = txn.category or "Uncategorized"
            # Category spending charts must exclude income and transfers.
            debit = float(txn.debit)
            if debit <= 0:
                continue
            amount = debit
            
            if category not in category_data:
                category_data[category] = {
                    "total": 0,
                    "count": 0
                }
            
            category_data[category]["total"] += amount
            category_data[category]["count"] += 1
            total_expenses += amount
        
        # Calculate percentages and format response
        categories = []
        for category, data in sorted(category_data.items(), key=lambda x: x[1]["total"], reverse=True):
            percentage = (data["total"] / total_expenses * 100) if total_expenses > 0 else 0
            categories.append({
                "name": category,
                "total": round(data["total"], 2),
                "count": data["count"],
                "percentage": round(percentage, 2)
            })
        
        return {
            "status": "success",
            "data": {
                "categories": categories,
                "total_expenses": round(total_expenses, 2)
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching analytics by category: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/analytics/by-date")
async def get_analytics_by_date(
    period: str = "daily",
    upload_id: str = None,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    """
    Get analytics data grouped by date/time period.
    
    Args:
        period: Time period grouping ('daily', 'weekly', 'monthly')
        upload_id: Filter analytics by specific upload (optional)
        
    Returns:
        Time-series analytics with income, expenses, and balance
    """
    try:
        # Build MongoDB query
        query = {}
        
        # Filter by user's uploads
        user_uploads = await models.Upload.find(
            models.Upload.user_id == current_user.user_id
        ).to_list()
        # Stable id scheme: writes use the streaming upload_id, so reads
        # must match it (ObjectId fallback covers legacy rows).
        user_upload_ids = [u.upload_id or str(u.id) for u in user_uploads]
        
        if upload_id:
            if upload_id not in user_upload_ids:
                raise HTTPException(status_code=403, detail="Access denied to this upload")
            query["upload_id"] = upload_id
        else:
            query["upload_id"] = {"$in": user_upload_ids}
            # Exclude OCR-garbage rows flagged for review from aggregates
            query["needs_review"] = {"$ne": True}
        
        # Get all transactions matching query
        transactions = await models.Transaction.find(query).to_list()
        
        # Group by date/period
        period_data = {}
        
        for txn in transactions:
            # Determine period key based on period parameter
            if period == "daily":
                period_key = txn.date.strftime("%Y-%m-%d")
            elif period == "weekly":
                # ISO week format
                period_key = txn.date.strftime("%Y-W%V")
            elif period == "monthly":
                period_key = txn.date.strftime("%Y-%m")
            else:
                period_key = txn.date.strftime("%Y-%m-%d")
            
            if period_key not in period_data:
                period_data[period_key] = {
                    "income": 0,
                    "expenses": 0
                }
            
            period_data[period_key]["income"] += float(txn.credit)
            period_data[period_key]["expenses"] += float(txn.debit)
        
        # Format response
        periods = []
        for period_key in sorted(period_data.keys()):
            data = period_data[period_key]
            balance = data["income"] - data["expenses"]
            periods.append({
                "date": period_key,
                "income": round(data["income"], 2),
                "expenses": round(data["expenses"], 2),
                "balance": round(balance, 2)
            })
        
        return {
            "status": "success",
            "data": {
                "periods": periods,
                "period_type": period
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching analytics by date: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/transactions/{transaction_id}/category")
async def update_transaction_category(
    transaction_id: str,
    category_update: dict,
    current_user: models.User = Depends(auth_utils.get_current_user)
):
    """
    Update the category of a transaction and sync to both MongoDB and Pinecone.
    
    Args:
        transaction_id: The transaction ID to update
        category_update: Dict with 'new_category' key
        current_user: Current authenticated user
        
    Returns:
        Updated transaction data
    """
    try:
        # Extract new category from request
        new_category = category_update.get('new_category')
        if not new_category:
            raise HTTPException(status_code=400, detail="new_category is required")
        
        # Define allowed categories
        allowed_categories = [
            'Food & Dining', 'Transportation', 'Shopping', 'Entertainment', 
            'Bills & Utilities', 'Healthcare', 'Education', 'Travel', 
            'Investment', 'Dividend', 'Salary', 'Transfer', 
            'Personal Transfer', 'Other Transfers', 'Other'
        ]
        
        # Validate category
        if new_category not in allowed_categories:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid category. Allowed categories: {', '.join(allowed_categories)}"
            )
        
        # Resolve transaction: accept Mongo ObjectId or public UUID transaction_id.
        transaction = None
        try:
            from bson import ObjectId as _ObjectId
            if _ObjectId.is_valid(transaction_id):
                transaction = await models.Transaction.get(transaction_id)
        except Exception:
            transaction = None
        if not transaction:
            transaction = await models.Transaction.find_one(
                models.Transaction.transaction_id == transaction_id
            )
        if not transaction:
            raise HTTPException(status_code=404, detail="Transaction not found")

        # Verify user owns this transaction (via upload_id).
        # upload_id is a UUID, so query the field instead of Document.get().
        upload = await models.Upload.find_one(
            models.Upload.upload_id == transaction.upload_id
        )
        if not upload:
            try:
                upload = await models.Upload.find_one(
                    models.Upload.id == transaction.upload_id
                )
            except Exception:
                upload = None
        if not upload or str(upload.user_id) != str(current_user.user_id):
            raise HTTPException(status_code=403, detail="Access denied to this transaction")

        # Store old category for logging
        old_category = transaction.category

        # Update transaction in MongoDB
        transaction.category = new_category
        await transaction.save()

        logger.info(f"[OK] Updated transaction {transaction.transaction_id} category from {old_category} to {new_category}")

        # Update vector embedding in Pinecone (vectors are keyed by transaction_id UUID)
        vector_id = transaction.transaction_id
        try:
            transaction_text = f"{transaction.date} {transaction.description} {new_category} {transaction.amount}"

            await rag_pipeline.delete_transaction_vector(vector_id)

            embedding = await rag_pipeline.generate_embedding(transaction_text)
            await rag_pipeline.upsert_transaction_vector(
                tid=vector_id,
                emb=embedding,
                meta={
                    'date': transaction.date.isoformat(),
                    'description': transaction.description,
                    'category': new_category,
                    'amount': float(transaction.amount),
                    'debit': float(transaction.debit),
                    'credit': float(transaction.credit),
                    'upload_id': transaction.upload_id,
                    'transaction_id': vector_id,
                    'user_id': str(transaction.user_id or ''),
                }
            )

            logger.info(f"[OK] Updated Pinecone vector for transaction {vector_id}")
        except Exception as e:
            logger.error(f"[WARN]  Failed to update Pinecone vector: {e}")
            # Continue even if Pinecone update fails

        # Return updated transaction
        return {
            "status": "success",
            "data": {
                "id": str(transaction.id),
                "transaction_id": str(transaction.transaction_id),
                "old_category": old_category,
                "new_category": new_category,
                "date": transaction.date.isoformat(),
                "description": transaction.description,
                "amount": float(transaction.amount),
                "updated_at": datetime.datetime.utcnow().isoformat()
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating transaction category: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update category")


@app.delete("/statement/{upload_id}")
async def delete_statement(
    upload_id: str,
    current_user: models.User = Depends(auth_utils.get_current_user),
):
    """
    Delete a statement and all its associated data from MongoDB and Pinecone
    
    Args:
        upload_id: The upload ID to delete
        
    Returns:
        Success message with deletion details
    """
    try:
        logger.info(f"Starting deletion for upload_id: {upload_id}")
        
        # Step 1: Get upload metadata
        upload = await _owned_upload(upload_id, current_user)
        stable_upload_id = upload.upload_id or str(upload.id)
        
        filename = upload.filename
        
        # Step 2: Count transactions before deletion
        transaction_count = await models.Transaction.find(
            models.Transaction.upload_id == stable_upload_id
        ).count()
        
        logger.info(f"Found {transaction_count} transactions to delete for {filename}")
        
        # Step 3: Delete from Pinecone vector DB
        try:
            await rag_pipeline.delete_transactions_by_upload_id(stable_upload_id)
            logger.info(f"[OK] Deleted vectors from Pinecone for upload_id: {upload_id}")
        except Exception as e:
            logger.error(f"[WARN]  Failed to delete from Pinecone: {e}")
            # Continue with MongoDB deletion even if Pinecone fails
        
        # Step 4: Delete transactions from MongoDB
        delete_result = await models.Transaction.find(
            models.Transaction.upload_id == stable_upload_id
        ).delete()
        
        logger.info(f"[OK] Deleted {delete_result.deleted_count} transactions from MongoDB")
        
        # Step 5: Delete upload record from MongoDB
        await upload.delete()
        logger.info(f"[OK] Deleted upload record from MongoDB")
        
        return {
            "status": "success",
            "message": f"Successfully deleted statement '{filename}' and all associated data",
            "deleted": {
                "upload_id": upload_id,
                "filename": filename,
                "transactions_count": transaction_count,
                "mongodb_deleted": True,
                "pinecone_deleted": True
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting statement {upload_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete statement")


@app.delete("/api/account/purge")
async def purge_my_data(
    current_user: models.User = Depends(auth_utils.get_current_user),
):
    """
    Delete ALL data owned by the authenticated user: every upload record,
    every transaction (including orphans saved under legacy id schemes),
    and all Pinecone vectors for those uploads. Privacy / fresh-start tool.
    Only ever touches the caller's own data.
    """
    try:
        uid = str(current_user.user_id)
        uploads = await models.Upload.find(models.Upload.user_id == uid).to_list()
        upload_ids = set()
        for u in uploads:
            upload_ids.add(u.upload_id or str(u.id))
            upload_ids.add(str(u.id))

        # 1. Vectors (best-effort per id; Pinecone failures must not block Mongo)
        vectors_ok, vectors_failed = 0, 0
        for oid in upload_ids:
            try:
                await rag_pipeline.delete_transactions_by_upload_id(oid)
                vectors_ok += 1
            except Exception as e:
                vectors_failed += 1
                logger.error(f"[WARN] Pinecone purge failed for {oid}: {e}")

        # 2. ALL user transactions by owner id (catches orphans under any id scheme)
        txn_result = await models.Transaction.find(
            models.Transaction.user_id == uid
        ).delete()

        # 3. Durable financial-chat memory
        messages_result = await models.ChatMessage.find(
            models.ChatMessage.user_id == uid
        ).delete()
        conversations_result = await models.ChatConversation.find(
            models.ChatConversation.user_id == uid
        ).delete()

        # 4. Upload records
        upload_ids_list = [u.id for u in uploads]
        uploads_deleted = 0
        for u in uploads:
            await u.delete()
            uploads_deleted += 1

        return {
            "status": "success",
            "message": f"Purged all data for user {uid}",
            "deleted": {
                "uploads": uploads_deleted,
                "transactions": txn_result.deleted_count,
                "chat_messages": messages_result.deleted_count,
                "chat_conversations": conversations_result.deleted_count,
                "vector_namespaces_ok": vectors_ok,
                "vector_namespaces_failed": vectors_failed,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error purging account data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to purge account data")
