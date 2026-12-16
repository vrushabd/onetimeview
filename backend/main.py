from fastapi import FastAPI, UploadFile, File, Form, Depends, HTTPException, Request, BackgroundTasks
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
from pathlib import Path
import os
import asyncio
import httpx
import logging
from typing import Optional

from backend.database import get_db, init_db
from backend.models import Secret, Report, EasyPad
from backend.schemas import SecretCreate, SecretResponse, SecretView, PasswordVerify, FileSecretCreate, ReportCreate, ReportResponse, EasyPadUpdate, EasyPadResponse
from backend.security import (
    hash_password, verify_password, sanitize_text, 
    get_mime_type, validate_file_type
)
from backend.cleanup import cleanup_expired_secrets, delete_secret_immediately
from backend.storage import (
    upload_file as b2_upload,
    delete_file as b2_delete,
    generate_presigned_url,
    get_storage_servers_status,
    StorageServerFullError,
    mark_server_full,
)
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))

logger = logging.getLogger(__name__)

# Helper to determine public API base URL (avoids localhost in shared links)
def get_public_base_url(request: Request) -> str:
    env_base = os.getenv("API_BASE_URL")
    if env_base:
        return env_base.rstrip("/")
    return str(request.base_url).rstrip("/")


def get_frontend_base_url(request: Request) -> str:
    request_base = str(request.base_url).rstrip("/")
    hostname = request.url.hostname or ""
    if hostname in {"localhost", "127.0.0.1"}:
        return request_base
    return os.getenv("FRONTEND_URL", request_base).rstrip("/")


async def _fire_webhook(webhook_url: str, secret_id: str, content_type: str, viewed_at: str):
    """
    POST a burn-after-reading notification to the creator's webhook URL.
    Fires once when the secret is first viewed. Errors are logged but never
    propagated — we must not block the viewer's response.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)
    payload = {
        "event": "secret_viewed",
        "secret_id": secret_id,
        "content_type": content_type,
        "viewed_at": viewed_at,
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(webhook_url, json=payload)
            _log.info(f"Webhook fired for secret {secret_id} → {webhook_url} [{resp.status_code}]")
    except Exception as exc:
        _log.warning(f"Webhook failed for secret {secret_id} → {webhook_url}: {exc}")

# Initialize FastAPI app
app = FastAPI(
    title="OneTimeView API",
    description="Secure one-time message and file sharing API",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from fastapi.responses import JSONResponse
    import logging
    logging.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred. Please try again or contact support."},
    )

# Rate limiting
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter

async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please wait a minute before trying again."},
    )

app.add_exception_handler(RateLimitExceeded, rate_limit_handler)

# CORS configuration - Allow Vercel frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://onetimeview.app",
        "https://www.onetimeview.app",
        "https://onetimeview.in",
        "https://www.onetimeview.in",
        "https://onetimeview.onrender.com"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configuration
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "./uploads"))
MAX_FILE_SIZE_FREE = int(os.getenv("MAX_FILE_SIZE_FREE", 104857600))  # 100MB
MAX_FILE_SIZE_PREMIUM = int(os.getenv("MAX_FILE_SIZE_PREMIUM", 524288000))  # 500MB

# Ensure upload directory exists
UPLOAD_DIR.mkdir(exist_ok=True)


@app.on_event("startup")
async def startup_event():
    """Initialize database and start cleanup task"""
    # Debug: Print DB URL to logs (Masking password)
    from backend.database import DATABASE_URL
    safe_url = DATABASE_URL
    if "@" in safe_url:
        # Mask password
        parts = safe_url.split("@")
        safe_url = "redacted@" + parts[1]
    
    print(f"🚀 STARTUP: Connecting to database -> {safe_url}")
    
    init_db()
    asyncio.create_task(cleanup_expired_secrets())
# ============================================================================
# SERVE STATIC FRONTEND FILES
# ============================================================================

# Mount static files (CSS, JS, etc.)
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")

@app.get("/")
async def serve_index():
    """Serve frontend index.html"""
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"error": "Frontend not found"}

@app.get("/create")
async def serve_create():
    """Serve create page"""
    create_path = FRONTEND_DIR / "create.html"
    if create_path.exists():
        return FileResponse(create_path)
    return {"error": "Page not found"}

@app.get("/view/{secret_id}")
async def serve_view(secret_id: str):
    """Serve view page"""
    view_path = FRONTEND_DIR / "view.html"
    if view_path.exists():
        return FileResponse(view_path)
    return {"error": "Page not found"}

@app.get("/share")
@app.get("/share/{slug:path}")
async def serve_share(slug: Optional[str] = None):
    """Serve Easy Share (dontpad-style) page"""
    share_path = FRONTEND_DIR / "share.html"
    if share_path.exists():
        return FileResponse(share_path)
    return {"error": "Page not found"}

@app.get("/expired")
async def serve_expired():
    """Serve expired page"""
    expired_path = FRONTEND_DIR / "expired.html"
    if expired_path.exists():
        return FileResponse(expired_path)
    return {"error": "Page not found"}

@app.get("/privacy")
async def serve_privacy():
    """Serve privacy policy page"""
    privacy_path = FRONTEND_DIR / "privacy.html"
    if privacy_path.exists():
        return FileResponse(privacy_path)
    return {"error": "Page not found"}

@app.get("/terms")
async def serve_terms():
    """Serve terms of service page"""
    terms_path = FRONTEND_DIR / "terms.html"
    if terms_path.exists():
        return FileResponse(terms_path)
    return {"error": "Page not found"}


@app.get("/faq")
async def serve_faq():
    """Serve FAQ page"""
    faq_path = FRONTEND_DIR / "faq.html"
    if faq_path.exists():
        return FileResponse(faq_path)
    return {"error": "Page not found"}


@app.get("/guides")
@app.get("/guides/")
async def serve_guides_index():
    """Serve guides index page"""
    guides_path = FRONTEND_DIR / "guides" / "index.html"
    if guides_path.exists():
        return FileResponse(guides_path)
    return {"error": "Page not found"}


@app.get("/guides/{guide_path:path}")
async def serve_guide(guide_path: str):
    """Serve individual guide pages from the frontend/guides directory."""
    if ".." in guide_path or guide_path.startswith("/"):
        raise HTTPException(status_code=404, detail="Page not found")

    guide_name = guide_path if guide_path.endswith(".html") else f"{guide_path}.html"
    guide_file = FRONTEND_DIR / "guides" / guide_name
    if guide_file.exists() and guide_file.is_file():
        return FileResponse(guide_file)
    raise HTTPException(status_code=404, detail="Page not found")


@app.get("/robots.txt")
async def serve_robots():
    """Serve robots.txt"""
    robots_path = FRONTEND_DIR / "robots.txt"
    if robots_path.exists():
        return FileResponse(robots_path)
    return {"error": "File not found"}


@app.get("/sitemap.xml")
async def serve_sitemap():
    """Serve sitemap"""
    sitemap_path = FRONTEND_DIR / "sitemap.xml"
    if sitemap_path.exists():
        return FileResponse(sitemap_path)
    return {"error": "File not found"}


@app.get("/_vercel/insights/script.js")
@app.get("/_vercel/speed-insights/script.js")
async def serve_vercel_analytics_stub():
    """Avoid local 404 noise for Vercel analytics scripts when serving via FastAPI."""
    return Response(content="", media_type="application/javascript")




@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy"}


# ============================================================================
# REPORT API — Users can submit bug/issue reports saved to Supabase
# ============================================================================

@app.post("/api/report", response_model=ReportResponse)
async def submit_report(
    request: Request,
    report_data: ReportCreate,
    db: Session = Depends(get_db)
):
    """
    Submit a bug or issue report. Saved directly to the Supabase `reports` table.
    """
    try:
        report = Report(
            page=report_data.page,
            issue_type=report_data.issue_type,
            description=report_data.description,
            contact_email=report_data.contact_email,
            url=report_data.url,
            user_agent=report_data.user_agent or request.headers.get("user-agent", ""),
            status="open",
        )
        db.add(report)
        db.commit()
        db.refresh(report)
        logger.info(f"📋 New report submitted: id={report.id} page={report.page} type={report.issue_type}")
        return ReportResponse(
            id=report.id,
            status="open",
            message="Thank you for your report! We'll look into it shortly."
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to save report: {e}")
        raise HTTPException(status_code=500, detail="Failed to submit report. Please try again.")



@app.get("/api/test-b2")
async def test_b2():
    """Test Backblaze B2 by uploading, presigning, fetching, and deleting a small file."""
    import os
    config_info = {
        "key_id_exists": bool(os.getenv("B2_KEY_ID")),
        "app_key_exists": bool(os.getenv("B2_APP_KEY")),
        "bucket_name": os.getenv("B2_BUCKET_NAME"),
        "endpoint_url": os.getenv("B2_ENDPOINT_URL"),
    }
    uploaded_key = None
    try:
        expected = b"backblaze-b2-smoke-test"
        result = await asyncio.to_thread(
            b2_upload,
            expected,
            resource_type="raw",
            original_filename="b2-smoke-test.txt",
        )
        uploaded_key = result["public_id"]
        presigned_url = generate_presigned_url(uploaded_key, expiry_seconds=60)
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(presigned_url)
            response.raise_for_status()
            if response.content != expected:
                raise RuntimeError("Uploaded test object content did not match fetched content")
        deleted = await asyncio.to_thread(b2_delete, uploaded_key)
        uploaded_key = None
        return {
            "status": "success",
            "config": config_info,
            "test_upload": "successful",
            "test_presigned_fetch": "successful",
            "test_delete": "successful" if deleted else "failed",
        }
    except Exception as e:
        return {"status": "error", "config": config_info, "error": str(e)}
    finally:
        if uploaded_key:
            await asyncio.to_thread(b2_delete, uploaded_key)


@app.get("/api/storage/status")
async def storage_status():
    """Return availability/full status for configured Backblaze B2 servers."""
    return {"servers": get_storage_servers_status()}


@app.post("/api/secrets", response_model=SecretResponse)
@limiter.limit("10/minute")
async def create_secret(
    request: Request,
    content_type: str = Form(...),
    content: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    expiry_hours: Optional[int] = Form(None),
    expiry_minutes: Optional[int] = Form(None),
    max_views: Optional[int] = Form(1),
    is_premium: bool = Form(False),
    webhook_url: Optional[str] = Form(None),
    storage_server: Optional[str] = Form("b2_1"),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    """Create a new secret"""
    
    # Validate content type
    if content_type not in ["text", "image", "video", "file"]:
        raise HTTPException(status_code=400, detail="Invalid content type. Supported types: text, image, video, file.")
    
    # For text secrets, content is required
    if content_type == "text":
        if not content:
            raise HTTPException(status_code=400, detail="Message content is required for text secrets.")
        content = sanitize_text(content)
    
    # For file-based secrets, file is required
    if content_type in ["image", "video", "file"]:
        if not file:
            raise HTTPException(status_code=400, detail="A file is required for image, video, or file secrets.")
    
    # Validate and set max_views
    if max_views is None or max_views < 1:
        max_views = 1
    if max_views > 100:
        max_views = 100

    # Validate webhook URL if provided (must be http/https)
    if webhook_url:
        webhook_url = webhook_url.strip()
        if not (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="Webhook URL must start with http:// or https://")
    
    # Create secret object
    secret = Secret(
        content_type=content_type,
        max_views=max_views,
        is_premium=is_premium,
        webhook_url=webhook_url or None,
    )
    
    # Handle text content
    if content_type == "text":
        secret.content = content
    
    # Handle file upload through Backblaze B2
    if file:
        # Validate file type
        is_valid, detected_type = validate_file_type(file.filename)
        if not is_valid:
            raise HTTPException(status_code=400, detail="File type not allowed")
        
        # Check file size based on tier
        max_size = MAX_FILE_SIZE_PREMIUM if is_premium else MAX_FILE_SIZE_FREE
        file.file.seek(0, 2)  # Seek to end
        file_size = file.file.tell()
        file.file.seek(0)  # Reset to beginning
        
        if file_size > max_size:
            raise HTTPException(
                status_code=413, 
                detail=f"File is too large. Maximum allowed size is {max_size // 1024 // 1024} MB."
            )
        
        # Keep this value for legacy DB/API compatibility.
        resource_type = "video" if content_type == "video" else "raw"
        
        # Validate selected storage server
        selected_server = (storage_server or "b2_1").strip()
        if selected_server not in {"b2_1", "b2_2"}:
            raise HTTPException(status_code=400, detail="Invalid storage server. Choose Server 1 or Server 2.")

        # Upload to Backblaze B2
        file_content = await file.read()
        try:
            upload_result = await asyncio.to_thread(
                b2_upload,
                file_content,
                resource_type=resource_type,
                original_filename=file.filename,
                server=selected_server,
            )
        except StorageServerFullError as e:
            raise HTTPException(status_code=507, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"File upload failed. Please try again. ({str(e)})")
        
        secret.cloud_url = upload_result["secure_url"]
        secret.cloud_public_id = upload_result["public_id"]
        secret.cloud_resource_type = upload_result.get("resource_type", resource_type)
        secret.storage_server = upload_result.get("storage_server", selected_server)
        secret.file_name = file.filename
        secret.mime_type = get_mime_type(file.filename)
    
    # Handle password
    if password:
        secret.password_hash = hash_password(password)
    
    # Handle expiry
    if expiry_minutes is not None:
        if expiry_minutes == 0:
            secret.expiry_time = None
        else:
            secret.expiry_time = datetime.utcnow() + timedelta(minutes=expiry_minutes)
    elif expiry_hours is not None:
        if expiry_hours == 0:
            secret.expiry_time = None
        else:
            secret.expiry_time = datetime.utcnow() + timedelta(hours=expiry_hours)
    else:
        secret.expiry_time = datetime.utcnow() + timedelta(hours=24)
    
    # Save to database
    db.add(secret)
    db.commit()
    db.refresh(secret)
    
    frontend_url = get_frontend_base_url(request)
    return SecretResponse(
        id=secret.id,
        url=f"{frontend_url}/view/{secret.id}",
        expires_at=secret.expiry_time,
        has_password=bool(secret.password_hash),
        content_type=secret.content_type,
        max_views=secret.max_views
    )


@app.post("/api/secrets/from-storage", response_model=SecretResponse)
@app.post("/api/secrets/from-cloudinary", response_model=SecretResponse)
@limiter.limit("10/minute")
async def create_secret_from_storage(
    request: Request,
    body: FileSecretCreate,
    db: Session = Depends(get_db)
):
    """
    Create a secret for a file that has already been uploaded to object storage.
    """
    # Validate content type
    if body.content_type not in ["image", "video", "file"]:
        raise HTTPException(status_code=400, detail="Invalid content type for file secret")

    # Validate and normalize max_views
    max_views = body.max_views or 1
    if max_views < 1:
        max_views = 1
    if max_views > 100:
        max_views = 100

    # Validate webhook URL if provided
    webhook_url = (body.webhook_url or "").strip() or None
    if webhook_url and not (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Webhook URL must start with http:// or https://")

    secret = Secret(
        content_type=body.content_type,
        max_views=max_views,
        is_premium=body.is_premium,
        file_name=body.file_name,
        mime_type=body.mime_type,
        cloud_url=body.cloud_url,
        cloud_public_id=body.cloud_public_id,
        cloud_resource_type=body.cloud_resource_type,
        storage_server=body.storage_server or "b2_1",
        webhook_url=webhook_url,
    )

    # Handle password
    if body.password:
        secret.password_hash = hash_password(body.password)

    # Handle expiry (same rules as create_secret)
    if body.expiry_minutes is not None:
        if body.expiry_minutes == 0:
            secret.expiry_time = None
        else:
            secret.expiry_time = datetime.utcnow() + timedelta(minutes=body.expiry_minutes)
    elif body.expiry_hours is not None:
        if body.expiry_hours == 0:
            secret.expiry_time = None
        else:
            secret.expiry_time = datetime.utcnow() + timedelta(hours=body.expiry_hours)
    else:
        secret.expiry_time = datetime.utcnow() + timedelta(hours=24)

    db.add(secret)
    db.commit()
    db.refresh(secret)

    frontend_url = get_frontend_base_url(request)
    return SecretResponse(
        id=secret.id,
        url=f"{frontend_url}/view/{secret.id}",
        expires_at=secret.expiry_time,
        has_password=bool(secret.password_hash),
        content_type=secret.content_type,
        max_views=secret.max_views
    )


@app.post("/api/secrets/{secret_id}/verify")
@limiter.limit("10/minute")
async def verify_password_endpoint(
    request: Request,
    secret_id: str,
    data: PasswordVerify,
    db: Session = Depends(get_db)
):
    """Verify password for a secret and return basic metadata (without consuming a view)."""
    secret = db.query(Secret).filter(Secret.id == secret_id).first()
    
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found or has already been deleted.")
    
    # Check view-based expiry first
    if secret.view_count >= secret.max_views:
        raise HTTPException(status_code=404, detail="This secret has already been viewed and was deleted.")
    
    # Check time-based expiry
    if secret.expiry_time and datetime.utcnow() > secret.expiry_time:
        raise HTTPException(status_code=404, detail="This secret has expired and was deleted.")
    
    # Compute remaining views without consuming
    remaining_views = max(secret.max_views - secret.view_count, 0)
    
    # No password set
    if not secret.password_hash:
        return {
            "verified": True,
            "remaining_views": remaining_views,
            "content_type": secret.content_type,
        }
    
    # Verify provided password
    if verify_password(data.password, secret.password_hash):
        return {
            "verified": True,
            "remaining_views": remaining_views,
            "content_type": secret.content_type,
        }
    
    return {"verified": False}


@app.get("/api/secrets/{secret_id}", response_model=SecretView)
@limiter.limit("10/minute")
async def get_secret(
    request: Request,
    secret_id: str,
    password: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Retrieve a secret (ONE-TIME VIEW)"""
    secret = db.query(Secret).filter(Secret.id == secret_id).first()
    
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    
    # Check if already viewed or expired with explicit reasons
    if secret.view_count >= secret.max_views:
        delete_secret_immediately(secret_id)
        raise HTTPException(status_code=404, detail="Secret has already been viewed")
    
    if secret.expiry_time and datetime.utcnow() > secret.expiry_time:
        delete_secret_immediately(secret_id)
        raise HTTPException(status_code=404, detail="Secret has expired")
    
    # Verify password if required
    if secret.password_hash:
        if not password:
            raise HTTPException(status_code=401, detail="This secret is password protected. Please provide a password to view it.")
        if not verify_password(password, secret.password_hash):
            raise HTTPException(status_code=401, detail="Incorrect password. Please try again.")
            

    
    # Increment view count
    # Atomic update: Increment view_count only if it's less than max_views
    # This prevents race conditions where multiple concurrent requests could bypass the limit
    rows_affected = db.query(Secret).filter(
        Secret.id == secret_id,
        Secret.view_count < Secret.max_views
    ).update(
        {Secret.view_count: Secret.view_count + 1},
        synchronize_session=False
    )
    
    db.commit()
    
    # If no rows were affected, it means the limit was reached between our initial check and now
    if rows_affected == 0:
        delete_secret_immediately(secret_id)
        raise HTTPException(status_code=404, detail="Secret has already been viewed")
    
    # Refresh to get the new view_count
    db.refresh(secret)

    # Fire burn-after-reading webhook (non-blocking) if configured
    if secret.webhook_url:
        asyncio.create_task(
            _fire_webhook(
                secret.webhook_url,
                secret_id,
                secret.content_type,
                datetime.utcnow().isoformat() + "Z",
            )
        )
    
    # Calculate remaining views
    remaining_views = secret.max_views - secret.view_count
    
    # Prepare response
    response = SecretView(
        content_type=secret.content_type,
        content=secret.content if secret.content_type == "text" else None,
        file_name=secret.file_name,
        mime_type=secret.mime_type,
        remaining_views=remaining_views
    )
    
    # For files, provide a presigned B2 URL for secure access from the exact server holding it.
    if secret.cloud_public_id:
        server = secret.storage_server or "b2_1"
        try:
            if secret.content_type == "image":
                # Proxy images through backend to serve with correct Content-Type
                base_url = get_public_base_url(request)
                response.view_url = f"{base_url}/api/image/{secret_id}"
                response.download_url = response.view_url
            elif secret.content_type == "video":
                response.view_url = generate_presigned_url(
                    secret.cloud_public_id,
                    expiry_seconds=300,
                    filename=secret.file_name,
                    as_attachment=False,
                    server=server,
                )
            else:
                response.view_url = generate_presigned_url(
                    secret.cloud_public_id,
                    expiry_seconds=300,
                    filename=secret.file_name,
                    as_attachment=False,
                    server=server,
                )
                response.download_url = generate_presigned_url(
                    secret.cloud_public_id,
                    expiry_seconds=300,
                    filename=secret.file_name,
                    as_attachment=True,
                    server=server,
                )
        except Exception as e:
            # Fallback to the stored URL if presigning fails
            response.download_url = secret.cloud_url
    elif secret.file_path:
        base_url = get_public_base_url(request)
        if secret.content_type == "image":
            response.view_url = f"{base_url}/api/image/{secret_id}"
            response.download_url = response.view_url
        elif secret.content_type == "video":
            response.view_url = f"{base_url}/api/video/{secret_id}"
        else:
            response.download_url = f"{base_url}/api/file/{secret_id}"
    
    # Check if we need to clean up
    if secret.view_count >= secret.max_views:
        if secret.content_type == "text":
            # For text, we can delete immediately as content is in response
            delete_secret_immediately(secret_id)
        else:
            # For files/images/videos, we MUST defer deletion
            # The frontend needs to fetch the file URL after this response
            # We'll set a short expiry (2 mins) as a failsafe
            # Image serving can trigger deletion; B2 video/file redirects are cleaned by the background task.
            secret.expiry_time = datetime.utcnow() + timedelta(minutes=2)
            db.commit()
    
    return response


@app.get("/api/image/{secret_id}")
@limiter.limit("10/minute")
async def serve_image(
    request: Request,
    secret_id: str,
    background: BackgroundTasks,
    password: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Serve image file, proxying from B2 when needed."""
    secret = db.query(Secret).filter(Secret.id == secret_id).first()
    
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    
    # Manual expiry check to allow "last view" access
    # We allow access if view_count == max_views (since get_secret just incremented it)
    # But deny if it exceeded
    if secret.view_count > secret.max_views:
         raise HTTPException(status_code=404, detail="Secret has expired or already been viewed")
         
    if secret.expiry_time and datetime.utcnow() > secret.expiry_time:
        raise HTTPException(status_code=404, detail="Secret has expired")
    
    if secret.password_hash:
        if not password:
            raise HTTPException(status_code=401, detail="Password required")
        if not verify_password(password, secret.password_hash):
            raise HTTPException(status_code=401, detail="Invalid password")
    
    if secret.content_type != "image":
        raise HTTPException(status_code=400, detail="This secret is not an image")

    # Schedule deletion if max views reached or exceeded
    if secret.view_count >= secret.max_views:
        background.add_task(delete_secret_immediately, secret_id)
    
    # Use B2 presigned URL and proxy for images
    if secret.cloud_public_id:
        server = secret.storage_server or "b2_1"
        try:
            presigned_url = generate_presigned_url(secret.cloud_public_id, expiry_seconds=300, server=server)
            async def iterfile():
                async with httpx.AsyncClient() as client:
                    async with client.stream("GET", presigned_url) as r:
                        if r.status_code == 403:
                            mark_server_full(server)
                        r.raise_for_status()
                        async for chunk in r.aiter_bytes():
                            yield chunk
            return StreamingResponse(iterfile(), media_type=secret.mime_type or "image/jpeg")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to fetch image from B2 ({server}): {str(e)}")
    
    # Fallback to local file
    if not secret.file_path:
        raise HTTPException(status_code=404, detail="File not found")
    
    file_path = Path(secret.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    
    return FileResponse(
        path=file_path,
        media_type=secret.mime_type
    )


@app.get("/api/video/{secret_id}")
@limiter.limit("10/minute")
async def serve_video(
    request: Request,
    secret_id: str,
    background: BackgroundTasks,
    password: Optional[str] = None,
    download: bool = False,
    db: Session = Depends(get_db)
):
    """Serve video file with range request support (view count already handled by /api/secrets endpoint)"""
    secret = db.query(Secret).filter(Secret.id == secret_id).first()
    
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
        
    # Manual expiry check to allow "last view" access
    if secret.view_count > secret.max_views:
         raise HTTPException(status_code=404, detail="Secret has expired or already been viewed")
         
    if secret.expiry_time and datetime.utcnow() > secret.expiry_time:
        raise HTTPException(status_code=404, detail="Secret has expired")
    
    if secret.password_hash:
        if not password:
            raise HTTPException(status_code=401, detail="Password required")
        if not verify_password(password, secret.password_hash):
            raise HTTPException(status_code=401, detail="Invalid password")
    
    if secret.content_type != "video":
        raise HTTPException(status_code=400, detail="This secret is not a video")
    
    # Use B2 presigned URL for video — redirect directly for streaming
    if secret.cloud_public_id:
        server = secret.storage_server or "b2_1"
        try:
            presigned_url = generate_presigned_url(
                secret.cloud_public_id,
                expiry_seconds=300,
                filename=secret.file_name,
                as_attachment=download,
                server=server,
            )
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url=presigned_url)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to generate B2 URL ({server}): {str(e)}")

    # Schedule deletion for legacy local files after the response is sent. B2 files
    # use the short expiry set by /api/secrets so redirects can complete first.
    if secret.view_count >= secret.max_views:
        background.add_task(delete_secret_immediately, secret_id)
    
    # Fallback to local file
    if not secret.file_path:
        raise HTTPException(status_code=404, detail="File not found")
    
    file_path = Path(secret.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    
    # Get file size
    file_size = file_path.stat().st_size
    
    # Parse Range header for video streaming support
    range_header = request.headers.get("range")
    
    if range_header:
        # Parse range header (e.g., "bytes=0-1023")
        range_match = range_header.replace("bytes=", "").split("-")
        start = int(range_match[0]) if range_match[0] else 0
        end = int(range_match[1]) if len(range_match) > 1 and range_match[1] else file_size - 1
        
        # Ensure end doesn't exceed file size
        end = min(end, file_size - 1)
        chunk_size = end - start + 1
        
        # Create streaming response with range
        def file_iterator():
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = chunk_size
                while remaining > 0:
                    chunk = f.read(min(8192, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
        
        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(chunk_size),
            "Content-Type": secret.mime_type or "video/mp4",
        }
        if download and secret.file_name:
            headers["Content-Disposition"] = f'attachment; filename="{secret.file_name.replace(chr(34), "")}"'
        
        return StreamingResponse(
            file_iterator(),
            status_code=206,  # Partial Content
            headers=headers,
            media_type=secret.mime_type or "video/mp4"
        )
    else:
        # No range header - return full file
        headers = {"Accept-Ranges": "bytes"}
        if download and secret.file_name:
            headers["Content-Disposition"] = f'attachment; filename="{secret.file_name.replace(chr(34), "")}"'
        return FileResponse(
            path=file_path,
            media_type=secret.mime_type or "video/mp4",
            headers=headers
        )


@app.get("/api/file/{secret_id}")
@limiter.limit("10/minute")
async def serve_file(
    request: Request,
    secret_id: str,
    background: BackgroundTasks,
    password: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Serve file for download (view count already handled by /api/secrets endpoint)"""
    secret = db.query(Secret).filter(Secret.id == secret_id).first()
    
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    
    # Manual expiry check to allow "last view" access
    if secret.view_count > secret.max_views:
         raise HTTPException(status_code=404, detail="Secret has expired or already been viewed")
         
    if secret.expiry_time and datetime.utcnow() > secret.expiry_time:
        raise HTTPException(status_code=404, detail="Secret has expired")
    
    if secret.password_hash:
        if not password:
            raise HTTPException(status_code=401, detail="Password required")
        if not verify_password(password, secret.password_hash):
            raise HTTPException(status_code=401, detail="Invalid password")
    
    if secret.content_type != "file":
        raise HTTPException(status_code=400, detail="This secret is not a file")
    
    # Use B2 presigned URL for file download — redirect directly
    if secret.cloud_public_id:
        server = secret.storage_server or "b2_1"
        try:
            presigned_url = generate_presigned_url(
                secret.cloud_public_id,
                expiry_seconds=300,
                filename=secret.file_name,
                as_attachment=True,
                server=server,
            )
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url=presigned_url)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to generate B2 URL ({server}): {str(e)}")

    # Schedule deletion for legacy local files after the response is sent. B2 files
    # use the short expiry set by /api/secrets so redirects can complete first.
    if secret.view_count >= secret.max_views:
        background.add_task(delete_secret_immediately, secret_id)
    
    # Fallback to local file
    if not secret.file_path:
        raise HTTPException(status_code=404, detail="File not found")
    
    file_path = Path(secret.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    
    return FileResponse(
        path=file_path,
        filename=secret.file_name,
        media_type=secret.mime_type
    )


# --- Easy Share (Dontpad-style shared notepad) ---
import re as _re

def _normalize_pad_slug(raw_slug: str) -> str:
    slug = _re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw_slug or "").strip().lower()).strip("-")
    if not slug:
        raise HTTPException(status_code=400, detail="Invalid room name. Use letters, numbers, '-' or '_'.")
    return slug[:100]


@app.get("/api/pad/{slug}", response_model=EasyPadResponse)
@limiter.limit("60/minute")
async def get_easy_pad(request: Request, slug: str, db: Session = Depends(get_db)):
    """Fetch an Easy Share pad by slug (returns empty content if not created yet)."""
    norm_slug = _normalize_pad_slug(slug)
    pad = db.query(EasyPad).filter(EasyPad.slug == norm_slug).first()
    if not pad:
        return EasyPadResponse(slug=norm_slug, content="", updated_at=None)
    return EasyPadResponse(slug=pad.slug, content=pad.content, updated_at=pad.updated_at)


@app.put("/api/pad/{slug}", response_model=EasyPadResponse)
@app.post("/api/pad/{slug}", response_model=EasyPadResponse)
@limiter.limit("60/minute")
async def update_easy_pad(request: Request, slug: str, body: EasyPadUpdate, db: Session = Depends(get_db)):
    """Create or update an Easy Share pad by slug."""
    norm_slug = _normalize_pad_slug(slug)
    pad = db.query(EasyPad).filter(EasyPad.slug == norm_slug).first()
    now = datetime.utcnow()
    if not pad:
        pad = EasyPad(slug=norm_slug, content=body.content, created_at=now, updated_at=now)
        db.add(pad)
    else:
        pad.content = body.content
        pad.updated_at = now
    db.commit()
    db.refresh(pad)
    return EasyPadResponse(slug=pad.slug, content=pad.content, updated_at=pad.updated_at)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
