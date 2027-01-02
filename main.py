import base64
from collections import defaultdict
import hashlib
import hmac
import json
import logging
import os
import secrets
import smtplib
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from email.message import EmailMessage
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import Table, delete, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import engine, get_db, metadata

TABLES = [
    "admin_campuses",
    "admin_users",
    "allowed_emails",
    "app_versions",
    "attendance",
    "belt_class_attendance",
    "belt_class_enrollments",
    "belt_classes",
    "belt_parent_feedbacks",
    "belt_parent_report_access_logs",
    "belt_sprint_lessons",
    "belt_sprints",
    "belt_weekly_reports",
    "belts",
    "camp_teachers",
    "camp_transfer_alerts",
    "camp_weekly_parent_feedbacks",
    "camps",
    "campus_calendar_settings",
    "campuses",
    "class_sprint_lessons",
    "class_sprints",
    "daily_report_drafts",
    "daily_reports",
    "device_geofence_logs",
    "email_logs",
    "expense_categories",
    "expenses",
    "family_availabilities",
    "internal_notes",
    "invalid_access_logs",
    "makeup_sessions",
    "marketing_campaigns",
    "marketing_templates",
    "parent_belt_credentials",
    "parent_camp_credentials",
    "parent_feedbacks",
    "parent_report_access_logs",
    "parent_weekly_report_access_logs",
    "parents",
    "partner_class_enrollments",
    "partner_parent_feedbacks",
    "partner_parent_report_access_logs",
    "partner_reports",
    "report_attachments",
    "report_gallery_photos",
    "report_timeline_moments",
    "school_devices",
    "student_belt_progress",
    "student_enrollments",
    "students",
    "taptime_payroll_settings",
    "tasks",
    "weekly_reports",
    "weekly_student_comments",
]


def serialize_row(row: Any) -> dict[str, Any]:
    data = dict(row._mapping)
    for key, val in data.items():
        if isinstance(val, (datetime, date)):
            data[key] = val.isoformat()
        elif isinstance(val, Decimal):
            data[key] = float(val)
    return jsonable_encoder(data)


def get_primary_key_column(table: Table):
    pk_cols = list(table.primary_key.columns)
    if not pk_cols:
        return None
    return pk_cols[0]


def create_table_router(table_name: str, table: Table) -> APIRouter:
    router = APIRouter(prefix=f"/api/{table_name}", tags=[table_name])
    pk_col = get_primary_key_column(table)

    @router.get("")
    def list_items(
        skip: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=500),
        db: Session = Depends(get_db),
    ):
        stmt = select(table).offset(skip).limit(limit)
        rows = db.execute(stmt).fetchall()
        return {
            "table": table_name,
            "skip": skip,
            "limit": limit,
            "count": len(rows),
            "data": [serialize_row(r) for r in rows],
        }

    @router.post("", status_code=201)
    def create_item(payload: dict[str, Any], db: Session = Depends(get_db)):
        valid_cols = {c.name for c in table.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "email" in valid_cols and not filtered.get("email"):
            filtered["email"] = f"user-{int(time.time())}@levelup.local"
        if not filtered:
            raise HTTPException(status_code=400, detail="No valid columns provided")
        try:
            result = db.execute(insert(table).values(**filtered))
            db.commit()
            inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            return {"message": "Created", "id": inserted_id, "data": filtered}
        except SQLAlchemyError as e:
            db.rollback()
            raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    if pk_col is not None:

        @router.get("/{item_id}")
        def get_item(item_id: str, db: Session = Depends(get_db)):
            row = db.execute(select(table).where(pk_col == item_id)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"{table_name} item not found")
            return serialize_row(row)

        @router.put("/{item_id}")
        def update_item(item_id: str, payload: dict[str, Any], db: Session = Depends(get_db)):
            valid_cols = {c.name for c in table.columns if c.name != pk_col.name}
            filtered = {k: v for k, v in payload.items() if k in valid_cols}
            if not filtered:
                raise HTTPException(status_code=400, detail="No valid columns provided to update")
            try:
                result = db.execute(update(table).where(pk_col == item_id).values(**filtered))
                db.commit()
                if result.rowcount == 0:
                    raise HTTPException(status_code=404, detail=f"{table_name} item not found")
                return {"message": "Updated", "id": item_id}
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

        @router.delete("/{item_id}")
        def delete_item(item_id: str, db: Session = Depends(get_db)):
            try:
                result = db.execute(delete(table).where(pk_col == item_id))
                db.commit()
                if result.rowcount == 0:
                    raise HTTPException(status_code=404, detail=f"{table_name} item not found")
                return {"message": "Deleted", "id": item_id}
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    return router


@asynccontextmanager
async def lifespan(app: FastAPI):
    metadata.reflect(bind=engine, only=TABLES)
    for table_name in TABLES:
        if table_name in metadata.tables:
            router = create_table_router(table_name, metadata.tables[table_name])
            app.include_router(router)
    yield


security = HTTPBasic()
DOCS_USER = os.getenv("DOCS_USER", "admin")
DOCS_PASSWORD = os.getenv("DOCS_PASSWORD", "levelup@123")


def verify_docs_credentials(credentials: HTTPBasicCredentials = Depends(security)):
    is_user_ok = secrets.compare_digest(credentials.username.encode("utf8"), DOCS_USER.encode("utf8"))
    is_pass_ok = secrets.compare_digest(credentials.password.encode("utf8"), DOCS_PASSWORD.encode("utf8"))
    if not (is_user_ok and is_pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


app = FastAPI(
    title="LevelUp Academy API",
    description="Python FastAPI REST API for levelup_academy MySQL tables",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS",
        "https://levelup-webapp-5f8f8.web.app,http://localhost:5173",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/docs", include_in_schema=False)
def get_secured_docs(_: str = Depends(verify_docs_credentials)):
    return get_swagger_ui_html(openapi_url="/openapi.json", title="LevelUp Academy API - Docs")


@app.get("/openapi.json", include_in_schema=False)
def get_secured_openapi(_: str = Depends(verify_docs_credentials)):
    return app.openapi()


@app.get("/health", tags=["system"])
def health_check():
    return {"status": "ok", "database": "levelup_academy"}


logger = logging.getLogger("levelup_api")
MAX_POSTER_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
ALLOWED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/jpg"}


def send_email(
    to_email: str,
    subject: str,
    body: str,
    poster_bytes: bytes | None = None,
    poster_filename: str | None = None,
    poster_subtype: str | None = None,
    raw_html: str | None = None,
):
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_password = os.getenv("SMTP_PASSWORD", "")
    smtp_from = os.getenv("SMTP_FROM", smtp_user)

    if not smtp_user or not smtp_password:
        raise HTTPException(status_code=500, detail="SMTP credentials not configured")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_from
    msg["To"] = to_email
    msg.set_content(body or "View this email in an HTML-compatible email client.")

    if raw_html and not poster_bytes:
        msg.add_alternative(raw_html, subtype="html")
    elif poster_bytes and poster_subtype:
        cid = "poster_image"
        html_body = f"""
        <html>
          <body>
            <p>{body.replace(chr(10), '<br>')}</p>
            <div style="margin-top:16px;">
              <img src="cid:{cid}" alt="Poster" style="max-width:100%;height:auto;border-radius:8px;" />
            </div>
          </body>
        </html>
        """
        msg.add_alternative(html_body, subtype="html")
        html_part = msg.get_payload()[-1]
        html_part.add_related(
            poster_bytes,
            maintype="image",
            subtype=poster_subtype,
            cid=f"<{cid}>",
            filename=poster_filename or f"poster.{poster_subtype}",
        )
        msg.add_attachment(
            poster_bytes,
            maintype="image",
            subtype=poster_subtype,
            filename=poster_filename or f"poster.{poster_subtype}",
        )

    with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(msg)
    logger.info("Email sent to %s (has_poster=%s)", to_email, bool(poster_bytes))


@app.get("/email-logs", tags=["email"])
@app.get("/api/email-logs", tags=["email"])
def get_email_logs(limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("email_logs")
    if tbl is None:
        return []
    stmt = select(tbl).order_by(tbl.c.id.desc()).limit(limit)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


EMAIL_RATE_LIMIT = defaultdict(list)


def verify_email_auth(request: Request):
    api_key = os.getenv("EMAIL_API_KEY", "")
    req_key = request.headers.get("x-api-key", "")
    if api_key and req_key and secrets.compare_digest(req_key, api_key):
        return
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token or X-API-Key")
    token = auth.split(" ", 1)[1].strip()
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Invalid token")
    signing_input = f"{parts[0]}.{parts[1]}"
    expected_sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=").decode("ascii")
    if not secrets.compare_digest(parts[2], expected_b64):
        raise HTTPException(status_code=401, detail="Invalid token signature")


def check_email_rate_limit(request: Request, max_requests: int = 10, window_seconds: int = 60):
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    recent = [t for t in EMAIL_RATE_LIMIT[client_ip] if now - t < window_seconds]
    if len(recent) >= max_requests:
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again later.")
    recent.append(now)
    EMAIL_RATE_LIMIT[client_ip] = recent


@app.post("/send-email", tags=["email"])
@app.post("/api/send-email", tags=["email"])
async def send_email_endpoint(request: Request, db: Session = Depends(get_db)):
    verify_email_auth(request)
    check_email_rate_limit(request)

    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = form.get("poster") or form.get("image") or form.get("file")
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    to_email = str(payload.get("to") or payload.get("to_email") or "").strip()
    subject = str(payload.get("subject") or "LevelUp Academy")
    body = str(payload.get("body") or payload.get("message") or "")
    if not to_email:
        raise HTTPException(status_code=400, detail="Recipient email is required")

    allowed_tbl = metadata.tables.get("allowed_emails")
    if allowed_tbl is not None:
        allowed_row = db.execute(
            select(allowed_tbl).where(func.lower(allowed_tbl.c.email) == to_email.lower())
        ).fetchone()
        if not allowed_row:
            raise HTTPException(status_code=403, detail="Email is not in allowed_emails table")

    logs_tbl = metadata.tables.get("email_logs")
    try:
        send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype)
        if logs_tbl is not None:
            db.execute(
                insert(logs_tbl).values(
                    to_email=to_email,
                    subject=subject,
                    body=body,
                    status="sent",
                )
            )
            db.commit()
        return {"message": "Email sent", "to": to_email}
    except Exception as e:
        if logs_tbl is not None:
            try:
                db.execute(
                    insert(logs_tbl).values(
                        to_email=to_email,
                        subject=subject,
                        body=body,
                        status="failed",
                        error_message=str(e),
                    )
                )
                db.commit()
            except SQLAlchemyError:
                db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/versions/current", tags=["system"])
@app.get("/api/versions/current", tags=["system"])
def get_current_version():
    return {"version": "1.0.0", "status": "ok"}


JWT_SECRET = os.getenv("JWT_SECRET", "change-me-in-production")
JWT_EXPIRE_SECONDS = int(os.getenv("JWT_EXPIRE_SECONDS", "86400"))


def create_jwt_token(payload: dict[str, Any]) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    claims = {**payload, "iat": now, "exp": now + JWT_EXPIRE_SECONDS}

    def b64url(data: dict[str, Any]) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    signing_input = f"{b64url(header)}.{b64url(claims)}"
    sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{signing_input}.{sig_b64}"


def verify_password(plain_password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    if len(stored_hash) == 64 and all(c in "0123456789abcdefABCDEF" for c in stored_hash):
        sha256_hex = hashlib.sha256(plain_password.encode("utf-8")).hexdigest()
        return secrets.compare_digest(sha256_hex.lower(), stored_hash.lower())
    return secrets.compare_digest(plain_password, stored_hash)


@app.post("/api/auth/login", tags=["auth"])
@app.post("/auth/login", tags=["auth"])
def auth_login(payload: dict[str, Any], db: Session = Depends(get_db)):
    email = str(payload.get("email") or payload.get("username") or "").strip().lower()
    password = str(payload.get("password", ""))
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")

    admin_table = metadata.tables.get("admin_users")
    if admin_table is None:
        raise HTTPException(status_code=500, detail="admin_users table not loaded")

    row = db.execute(
        select(admin_table).where(func.lower(admin_table.c.email) == email)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    user = serialize_row(row)
    if not verify_password(password, str(user.get("password_hash", ""))):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if user.get("is_active") == 0:
        raise HTTPException(status_code=403, detail="Account is inactive")

    user.pop("password_hash", None)
    token = create_jwt_token(
        {
            "sub": str(user.get("admin_id")),
            "email": user.get("email"),
            "role": user.get("role"),
        }
    )
    return {
        "message": "Login successful",
        "access_token": token,
        "token_type": "bearer",
        "token": token,
        "user": user,
    }


@app.post("/api/auth/parent/login-json", tags=["auth"])
@app.post("/auth/parent/login-json", tags=["auth"])
def parent_login_json(payload: dict[str, Any], db: Session = Depends(get_db)):
    email = str(payload.get("email") or payload.get("username") or "").strip().lower()
    password = str(payload.get("password") or payload.get("access_code") or "")
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")

    parents_table = metadata.tables.get("parents")
    if parents_table is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")

    if "email" in parents_table.c:
        row = db.execute(
            select(parents_table).where(func.lower(parents_table.c.email) == email)
        ).fetchone()
    else:
        row = None

    if not row:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    parent = serialize_row(row)
    stored_pw = str(parent.get("password_hash") or parent.get("password") or "")
    if not verify_password(password, stored_pw):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    parent.pop("password_hash", None)
    parent.pop("password", None)
    parent_id = parent.get("parent_id") or parent.get("id")
    token = create_jwt_token({"sub": str(parent_id), "email": email, "role": "parent"})
    return {
        "message": "Login successful",
        "access_token": token,
        "token_type": "bearer",
        "token": token,
        "user": parent,
    }


@app.get("/api/campuses/summary", tags=["campuses"])
@app.get("/campuses/summary", tags=["campuses"])
def campuses_summary(db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    if campuses_table is None:
        return {"data": [], "count": 0}
    rows = db.execute(select(campuses_table)).fetchall()
    return {"count": len(rows), "data": [serialize_row(r) for r in rows]}


@app.get("/campuses", tags=["campuses"])
def list_campuses_alias(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    campuses_table = metadata.tables.get("campuses")
    if campuses_table is None:
        return {"data": [], "count": 0}
    rows = db.execute(select(campuses_table).offset(skip).limit(limit)).fetchall()
    return {"count": len(rows), "data": [serialize_row(r) for r in rows]}


@app.post("/campuses", status_code=201, tags=["campuses"])
def create_campus_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    if campuses_table is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    valid_cols = {c.name for c in campuses_table.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "email" in valid_cols and not filtered.get("email"):
        filtered["email"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")

    try:
        result = db.execute(insert(campuses_table).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.put("/admin-users/{admin_id}", tags=["admin_users"])
@app.patch("/admin-users/{admin_id}", tags=["admin_users"])
def update_admin_user_alias(admin_id: int, payload: dict[str, Any], db: Session = Depends(get_db)):
    admin_table = metadata.tables.get("admin_users")
    if admin_table is None:
        raise HTTPException(status_code=500, detail="admin_users table not loaded")
    data = dict(payload)
    if "password" in data and "password_hash" not in data:
        data["password_hash"] = hashlib.sha256(str(data.pop("password")).encode("utf-8")).hexdigest()
    valid_cols = {c.name for c in admin_table.columns if c.name != "admin_id"}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided to update")
    try:
        result = db.execute(
            update(admin_table).where(admin_table.c.admin_id == admin_id).values(**filtered)
        )
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Admin user not found")
        filtered.pop("password_hash", None)
        return {"message": "Updated", "admin_id": admin_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/teacher/overview", tags=["teacher"])
@app.get("/api/teacher/overview", tags=["teacher"])
def teacher_overview(db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    students_table = metadata.tables.get("students")
    camps_table = metadata.tables.get("camps")
    teachers_table = metadata.tables.get("camp_teachers")

    def fetch_all(tbl):
        if tbl is None:
            return []
        return [serialize_row(r) for r in db.execute(select(tbl)).fetchall()]

    return {
        "campuses": fetch_all(campuses_table),
        "students": fetch_all(students_table),
        "camps": fetch_all(camps_table),
        "teachers": fetch_all(teachers_table),
    }


@app.put("/campuses/{campus_id}", tags=["campuses"])
@app.patch("/campuses/{campus_id}", tags=["campuses"])
def update_campus_alias(campus_id: int, payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campuses")
    if tbl is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    valid_cols = {c.name for c in tbl.columns if c.name != "campus_id"}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided to update")
    try:
        result = db.execute(update(tbl).where(tbl.c.campus_id == campus_id).values(**filtered))
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Campus not found")
        return {"message": "Updated", "campus_id": campus_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.delete("/campuses/{campus_id}", tags=["campuses"])
def delete_campus_alias(campus_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campuses")
    if tbl is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    try:
        result = db.execute(delete(tbl).where(tbl.c.campus_id == campus_id))
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Campus not found")
        return {"message": "Deleted", "campus_id": campus_id}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/campuses/{campus_id}/details", tags=["campuses"])
@app.get("/api/campuses/{campus_id}/details", tags=["campuses"])
def get_campus_details(campus_id: int, db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    if campuses_table is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    row = db.execute(
        select(campuses_table).where(campuses_table.c.campus_id == campus_id)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Campus not found")
    campus = serialize_row(row)

    camps_table = metadata.tables.get("camps")
    camps = []
    if camps_table is not None and "campus_id" in camps_table.c:
        camps = [
            serialize_row(r)
            for r in db.execute(select(camps_table).where(camps_table.c.campus_id == campus_id)).fetchall()
        ]

    students_table = metadata.tables.get("students")
    students = []
    if students_table is not None and "campus_id" in students_table.c:
        students = [
            serialize_row(r)
            for r in db.execute(select(students_table).where(students_table.c.campus_id == campus_id)).fetchall()
        ]

    return {"campus": campus, "camps": camps, "students": students}


@app.get("/camps/grouped", tags=["camps"])
@app.get("/api/camps/grouped", tags=["camps"])
def get_grouped_camps(db: Session = Depends(get_db)):
    camps_table = metadata.tables.get("camps")
    if camps_table is None:
        return {"groups": {}, "data": []}
    rows = [serialize_row(r) for r in db.execute(select(camps_table)).fetchall()]
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in rows:
        key = str(item.get("campus_id") or "unassigned")
        groups.setdefault(key, []).append(item)
    return {"groups": groups, "data": rows}


@app.get("/dashboard/summary", tags=["dashboard"])
@app.get("/api/dashboard/summary", tags=["dashboard"])
def get_dashboard_summary(db: Session = Depends(get_db)):
    def count_rows(tbl_name: str) -> int:
        tbl = metadata.tables.get(tbl_name)
        if tbl is None:
            return 0
        return len(db.execute(select(tbl)).fetchall())

    return {
        "campuses": count_rows("campuses"),
        "camps": count_rows("camps"),
        "students": count_rows("students"),
        "admin_users": count_rows("admin_users"),
    }


def fetch_by_campus(tbl_name: str, campus_id: int | None, db: Session) -> list[dict[str, Any]]:
    tbl = metadata.tables.get(tbl_name)
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_id is not None and "campus_id" in tbl.c:
        stmt = stmt.where(tbl.c.campus_id == campus_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/dashboard/all-summary", tags=["dashboard"])
@app.get("/api/dashboard/all-summary", tags=["dashboard"])
def get_dashboard_all_summary(
    program: str = Query("all"),
    campus_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    camps = fetch_by_campus("camps", campus_id, db)
    belt_classes = fetch_by_campus("belt_classes", campus_id, db)
    students = fetch_by_campus("students", campus_id, db)
    makeup = fetch_by_campus("makeup_sessions", campus_id, db)
    return {
        "program": program,
        "campus_id": campus_id,
        "camps": camps,
        "belt_classes": belt_classes,
        "students": students,
        "makeup_sessions": makeup,
        "counts": {
            "camps": len(camps),
            "belt_classes": len(belt_classes),
            "students": len(students),
            "makeup_sessions": len(makeup),
        },
    }


@app.get("/belts/classes", tags=["belts"])
@app.get("/api/belts/classes", tags=["belts"])
def get_belt_classes(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/belts/classes/overview", tags=["belts"])
@app.get("/api/belts/classes/overview", tags=["belts"])
def get_belt_classes_overview(campus_id: str | None = Query(None), db: Session = Depends(get_db)):
    cid = int(campus_id) if campus_id and campus_id.isdigit() else None
    classes = fetch_by_campus("belt_classes", cid, db)
    belts = fetch_by_campus("belts", None, db)
    return {"classes": classes, "belts": belts, "count": len(classes)}


@app.get("/makeup", tags=["makeup"])
@app.get("/api/makeup", tags=["makeup"])
def get_makeup_sessions(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("makeup_sessions", campus_id, db)


@app.get("/belts", tags=["belts"])
def get_belts_alias(db: Session = Depends(get_db)):
    return fetch_by_campus("belts", None, db)


@app.get("/belts/sprints", tags=["belts"])
@app.get("/api/belts/sprints", tags=["belts"])
def get_belt_sprints(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/students/by-campuses", tags=["students"])
@app.get("/api/students/by-campuses", tags=["students"])
def get_students_by_campuses(
    campus_ids: str | None = Query(None),
    campus_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("students")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_id is not None and "campus_id" in tbl.c:
        stmt = stmt.where(tbl.c.campus_id == campus_id)
    elif campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-classes", status_code=201, tags=["belts"])
def create_belt_class_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_classes table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "belt_id" in filtered and str(filtered["belt_id"]).isdigit():
        filtered["belt_id"] = int(filtered["belt_id"])
    elif "belt_id" in valid_cols:
        belts_tbl = metadata.tables.get("belts")
        if belts_tbl is not None:
            first_belt = db.execute(select(belts_tbl.c.belt_id).limit(1)).fetchone()
            if first_belt:
                filtered["belt_id"] = first_belt[0]
    if "campus_id" in filtered and str(filtered["campus_id"]).isdigit():
        filtered["campus_id"] = int(filtered["campus_id"])
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/admin-users", tags=["admin_users"])
@app.get("/api/admin-users", tags=["admin_users"])
def list_admin_users_alias(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    admin_table = metadata.tables.get("admin_users")
    if admin_table is None:
        return {"data": [], "count": 0}
    rows = db.execute(select(admin_table).offset(skip).limit(limit)).fetchall()
    data = []
    for r in rows:
        item = serialize_row(r)
        item.pop("password_hash", None)
        data.append(item)
    return data


@app.post("/admin-users", status_code=201, tags=["admin_users"])
@app.post("/api/admin-users", status_code=201, tags=["admin_users"])
def create_admin_user_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    admin_table = metadata.tables.get("admin_users")
    if admin_table is None:
        raise HTTPException(status_code=500, detail="admin_users table not loaded")
    data = dict(payload)
    if "password" in data and "password_hash" not in data:
        data["password_hash"] = hashlib.sha256(str(data.pop("password")).encode("utf-8")).hexdigest()
    elif "password_hash" not in data:
        data["password_hash"] = ""
    valid_cols = {c.name for c in admin_table.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "email" in valid_cols and not filtered.get("email"):
        filtered["email"] = f"user-{int(time.time())}@levelup.local"
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")

    email_val = str(filtered.get("email", "")).strip().lower()
    if email_val:
        existing = db.execute(
            select(admin_table).where(func.lower(admin_table.c.email) == email_val)
        ).fetchone()
        if existing:
            existing_data = serialize_row(existing)
            existing_data.pop("password_hash", None)
            return {
                "message": "Already exists",
                "id": existing_data.get("admin_id"),
                "data": existing_data,
            }

    try:
        result = db.execute(insert(admin_table).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        filtered.pop("password_hash", None)
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.put("/admin-users/{admin_id}", tags=["admin_users"])
@app.patch("/admin-users/{admin_id}", tags=["admin_users"])
def update_admin_user_alias(admin_id: int, payload: dict[str, Any], db: Session = Depends(get_db)):
    admin_table = metadata.tables.get("admin_users")
    if admin_table is None:
        raise HTTPException(status_code=500, detail="admin_users table not loaded")
    data = dict(payload)
    if "password" in data and "password_hash" not in data:
        data["password_hash"] = hashlib.sha256(str(data.pop("password")).encode("utf-8")).hexdigest()
    valid_cols = {c.name for c in admin_table.columns if c.name != "admin_id"}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided to update")
    try:
        result = db.execute(
            update(admin_table).where(admin_table.c.admin_id == admin_id).values(**filtered)
        )
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Admin user not found")
        filtered.pop("password_hash", None)
        return {"message": "Updated", "admin_id": admin_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/teacher/overview", tags=["teacher"])
@app.get("/api/teacher/overview", tags=["teacher"])
def teacher_overview(db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    students_table = metadata.tables.get("students")
    camps_table = metadata.tables.get("camps")
    teachers_table = metadata.tables.get("camp_teachers")

    def fetch_all(tbl):
        if tbl is None:
            return []
        return [serialize_row(r) for r in db.execute(select(tbl)).fetchall()]

    return {
        "campuses": fetch_all(campuses_table),
        "students": fetch_all(students_table),
        "camps": fetch_all(camps_table),
        "teachers": fetch_all(teachers_table),
    }


@app.put("/campuses/{campus_id}", tags=["campuses"])
@app.patch("/campuses/{campus_id}", tags=["campuses"])
def update_campus_alias(campus_id: int, payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campuses")
    if tbl is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    valid_cols = {c.name for c in tbl.columns if c.name != "campus_id"}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided to update")
    try:
        result = db.execute(update(tbl).where(tbl.c.campus_id == campus_id).values(**filtered))
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Campus not found")
        return {"message": "Updated", "campus_id": campus_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.delete("/campuses/{campus_id}", tags=["campuses"])
def delete_campus_alias(campus_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campuses")
    if tbl is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    try:
        result = db.execute(delete(tbl).where(tbl.c.campus_id == campus_id))
        db.commit()
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Campus not found")
        return {"message": "Deleted", "campus_id": campus_id}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/campuses/{campus_id}/details", tags=["campuses"])
@app.get("/api/campuses/{campus_id}/details", tags=["campuses"])
def get_campus_details(campus_id: int, db: Session = Depends(get_db)):
    campuses_table = metadata.tables.get("campuses")
    if campuses_table is None:
        raise HTTPException(status_code=500, detail="campuses table not loaded")
    row = db.execute(
        select(campuses_table).where(campuses_table.c.campus_id == campus_id)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Campus not found")
    campus = serialize_row(row)

    camps_table = metadata.tables.get("camps")
    camps = []
    if camps_table is not None and "campus_id" in camps_table.c:
        camps = [
            serialize_row(r)
            for r in db.execute(select(camps_table).where(camps_table.c.campus_id == campus_id)).fetchall()
        ]

    students_table = metadata.tables.get("students")
    students = []
    if students_table is not None and "campus_id" in students_table.c:
        students = [
            serialize_row(r)
            for r in db.execute(select(students_table).where(students_table.c.campus_id == campus_id)).fetchall()
        ]

    return {"campus": campus, "camps": camps, "students": students}


@app.get("/camps/grouped", tags=["camps"])
@app.get("/api/camps/grouped", tags=["camps"])
def get_grouped_camps(db: Session = Depends(get_db)):
    camps_table = metadata.tables.get("camps")
    if camps_table is None:
        return {"groups": {}, "data": []}
    rows = [serialize_row(r) for r in db.execute(select(camps_table)).fetchall()]
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in rows:
        key = str(item.get("campus_id") or "unassigned")
        groups.setdefault(key, []).append(item)
    return {"groups": groups, "data": rows}


@app.get("/dashboard/summary", tags=["dashboard"])
@app.get("/api/dashboard/summary", tags=["dashboard"])
def get_dashboard_summary(db: Session = Depends(get_db)):
    def count_rows(tbl_name: str) -> int:
        tbl = metadata.tables.get(tbl_name)
        if tbl is None:
            return 0
        return len(db.execute(select(tbl)).fetchall())

    return {
        "campuses": count_rows("campuses"),
        "camps": count_rows("camps"),
        "students": count_rows("students"),
        "admin_users": count_rows("admin_users"),
    }


def fetch_by_campus(tbl_name: str, campus_id: int | None, db: Session) -> list[dict[str, Any]]:
    tbl = metadata.tables.get(tbl_name)
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_id is not None and "campus_id" in tbl.c:
        stmt = stmt.where(tbl.c.campus_id == campus_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/dashboard/all-summary", tags=["dashboard"])
@app.get("/api/dashboard/all-summary", tags=["dashboard"])
def get_dashboard_all_summary(
    program: str = Query("all"),
    campus_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    camps = fetch_by_campus("camps", campus_id, db)
    belt_classes = fetch_by_campus("belt_classes", campus_id, db)
    students = fetch_by_campus("students", campus_id, db)
    makeup = fetch_by_campus("makeup_sessions", campus_id, db)
    return {
        "program": program,
        "campus_id": campus_id,
        "camps": camps,
        "belt_classes": belt_classes,
        "students": students,
        "makeup_sessions": makeup,
        "counts": {
            "camps": len(camps),
            "belt_classes": len(belt_classes),
            "students": len(students),
            "makeup_sessions": len(makeup),
        },
    }


@app.get("/belts/classes", tags=["belts"])
@app.get("/api/belts/classes", tags=["belts"])
def get_belt_classes(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/belts/classes/overview", tags=["belts"])
@app.get("/api/belts/classes/overview", tags=["belts"])
def get_belt_classes_overview(campus_id: str | None = Query(None), db: Session = Depends(get_db)):
    cid = int(campus_id) if campus_id and campus_id.isdigit() else None
    classes = fetch_by_campus("belt_classes", cid, db)
    belts = fetch_by_campus("belts", None, db)
    return {"classes": classes, "belts": belts, "count": len(classes)}


@app.get("/makeup", tags=["makeup"])
@app.get("/api/makeup", tags=["makeup"])
def get_makeup_sessions(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("makeup_sessions", campus_id, db)


@app.get("/belts", tags=["belts"])
def get_belts_alias(db: Session = Depends(get_db)):
    return fetch_by_campus("belts", None, db)


@app.get("/belts/sprints", tags=["belts"])
@app.get("/api/belts/sprints", tags=["belts"])
def get_belt_sprints(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/students/by-campuses", tags=["students"])
@app.get("/api/students/by-campuses", tags=["students"])
def get_students_by_campuses(
    campus_ids: str | None = Query(None),
    campus_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("students")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_id is not None and "campus_id" in tbl.c:
        stmt = stmt.where(tbl.c.campus_id == campus_id)
    elif campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-classes", status_code=201, tags=["belts"])
def create_belt_class_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_classes table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "belt_id" in filtered and str(filtered["belt_id"]).isdigit():
        filtered["belt_id"] = int(filtered["belt_id"])
    elif "belt_id" in valid_cols:
        belts_tbl = metadata.tables.get("belts")
        if belts_tbl is not None:
            first_belt = db.execute(select(belts_tbl.c.belt_id).limit(1)).fetchone()
            if first_belt:
                filtered["belt_id"] = first_belt[0]
    if "campus_id" in filtered and str(filtered["campus_id"]).isdigit():
        filtered["campus_id"] = int(filtered["campus_id"])
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-classes/{class_id}", tags=["belts"])
def get_belt_class_by_id(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_classes")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.class_id == class_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt class not found")
    return serialize_row(row)


@app.get("/classes/{class_id}/sprints", tags=["belts"])
def get_class_sprints_alias(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/{belt_id:int}", tags=["belts"])
def get_belt_by_id(belt_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belts")
    if tbl is None:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.execute(select(tbl).where(tbl.c.belt_id == belt_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Belt not found")
    return serialize_row(row)


@app.get("/belt-weekly-reports", tags=["reports"])
def get_belt_weekly_reports(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_weekly_reports", campus_id, db)


@app.get("/tasks", tags=["tasks"])
def get_tasks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("tasks", campus_id, db)


@app.get("/schedule", tags=["schedule"])
def get_schedule_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/settings", tags=["settings"])
def get_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("campus_calendar_settings", campus_id, db)


@app.get("/feedbacks", tags=["feedbacks"])
def get_feedbacks_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_feedbacks", campus_id, db)


@app.get("/belt-classes/{class_id}/sprints", tags=["belts"])
def get_belt_class_sprints(class_id: int, db: Session = Depends(get_db)):
    tbl = metadata.tables.get("class_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belts/sprints/list", tags=["belts"])
def get_belt_sprints_list(belt_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_sprints")
    if tbl is None:
        return []
    stmt = select(tbl)
    if belt_id is not None and "belt_id" in tbl.c:
        stmt = stmt.where(tbl.c.belt_id == belt_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.post("/belt-weekly-reports", status_code=201, tags=["reports"])
def create_belt_weekly_report(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_weekly_reports")
    if tbl is None:
        raise HTTPException(status_code=500, detail="belt_weekly_reports table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-enrollments", tags=["belts"])
def get_belt_enrollments(class_id: int | None = Query(None), db: Session = Depends(get_db)):
    tbl = metadata.tables.get("belt_class_enrollments")
    if tbl is None:
        return []
    stmt = select(tbl)
    if class_id is not None and "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/belt-classes/{class_id}/attendance", tags=["belts"])
def get_belt_class_attendance(
    class_id: int,
    attendance_date: str | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("belt_class_attendance")
    if tbl is None:
        return []
    stmt = select(tbl)
    if "class_id" in tbl.c:
        stmt = stmt.where(tbl.c.class_id == class_id)
    if attendance_date and "attendance_date" in tbl.c:
        stmt = stmt.where(tbl.c.attendance_date == attendance_date)
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teacher/feedbacks/by-campuses", tags=["feedbacks"])
def get_teacher_feedbacks_by_campuses(
    campus_ids: str | None = Query(None),
    is_read: bool | None = Query(None),
    db: Session = Depends(get_db),
):
    tbl = metadata.tables.get("parent_feedbacks")
    if tbl is None:
        return []
    stmt = select(tbl)
    if campus_ids and "campus_id" in tbl.c:
        ids = [int(x) for x in campus_ids.split(",") if x.strip().isdigit()]
        if ids:
            stmt = stmt.where(tbl.c.campus_id.in_(ids))
    if is_read is not None and "is_read" in tbl.c:
        stmt = stmt.where(tbl.c.is_read == (1 if is_read else 0))
    return [serialize_row(r) for r in db.execute(stmt).fetchall()]


@app.get("/teachers/overview", tags=["teacher"])
def get_teachers_overview_plural(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("admin_users", campus_id, db)


@app.get("/belt-classes", tags=["belts"])
def get_belt_classes_hyphen(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("belt_classes", campus_id, db)


@app.get("/campus-calendar-settings", tags=["schedule"])
def get_campus_calendar_settings_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.get("/schedule/draft", tags=["schedule"])
def get_schedule_draft(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "draft": []}


@app.post("/schedule/draft", tags=["schedule"])
def save_schedule_draft(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.post("/publish-schedule", tags=["schedule"])
def publish_schedule(payload: dict[str, Any]):
    return {"message": "Schedule published", "data": payload}


@app.get("/schedule/assignments", tags=["schedule"])
@app.get("/teacher/schedule-assignments", tags=["schedule"])
def get_schedule_assignments(campus_id: int | None = Query(None)):
    return []


@app.get("/teacher/published-schedule", tags=["teacher"])
def get_teacher_published_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.get("/teacher/draft-schedule", tags=["teacher"])
def get_teacher_draft_schedule(campus_id: int | None = Query(None)):
    return {"campus_id": campus_id, "schedule": []}


@app.post("/teacher/draft-schedule", tags=["teacher"])
def save_teacher_draft_schedule(payload: dict[str, Any]):
    return {"message": "Draft saved", "data": payload}


@app.get("/teacher/schedule-settings", tags=["teacher"])
def get_teacher_schedule_settings(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    rows = fetch_by_campus("campus_calendar_settings", campus_id, db)
    return rows[0] if rows else {}


@app.post("/teacher/schedule-settings", status_code=201, tags=["teacher"])
def save_teacher_schedule_settings(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("campus_calendar_settings")
    if tbl is None:
        return {"message": "Saved", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Saved", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Saved", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/teacher/upload", tags=["teacher"])
def teacher_upload_placeholder():
    return {"message": "Uploaded", "url": ""}


@app.get("/admin/reports/access-logs", tags=["reports"])
def get_admin_reports_access_logs(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parent_report_access_logs", campus_id, db)


@app.get("/admin/audit-logs/login-attempts", tags=["audit"])
def get_admin_audit_login_attempts(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("invalid_access_logs", campus_id, db)


@app.get("/camps/parent-engagement-summary", tags=["engagement"])
def get_camps_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/partner/parent-engagement-summary", tags=["engagement"])
def get_partner_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("partner_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/belt-weekly-reports/parent-engagement-summary", tags=["engagement"])
def get_belt_parent_engagement(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    logs = fetch_by_campus("belt_parent_report_access_logs", campus_id, db)
    return {"campus_id": campus_id, "count": len(logs), "data": logs}


@app.get("/camp-teachers", tags=["camps"])
@app.get("/api/camp-teachers", tags=["camps"])
def get_camp_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.get("/camps", tags=["camps"])
def get_camps_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camps", campus_id, db)


@app.get("/partner/classes", tags=["partner"])
@app.get("/api/partner/classes", tags=["partner"])
def get_partner_classes_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("partner_class_enrollments", campus_id, db)


@app.get("/parents", tags=["parents"])
def get_parents_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.post("/students", status_code=201, tags=["students"])
def create_student_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("students")
    if tbl is None:
        raise HTTPException(status_code=500, detail="students table not loaded")
    data = dict(payload)
    if "name" in data and "first_name" not in data:
        data["first_name"] = data["name"]
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in data.items() if k in valid_cols}
    if "parent_id" in filtered and str(filtered["parent_id"]).isdigit():
        filtered["parent_id"] = int(filtered["parent_id"])
    elif "parent_id" in valid_cols:
        parents_tbl = metadata.tables.get("parents")
        if parents_tbl is not None:
            first_parent = db.execute(select(parents_tbl.c.parent_id).limit(1)).fetchone()
            if first_parent:
                filtered["parent_id"] = first_parent[0]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/tasks", status_code=201, tags=["tasks"])
def create_task_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("tasks")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/parents", status_code=201, tags=["parents"])
def create_parent_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("parents")
    if tbl is None:
        raise HTTPException(status_code=500, detail="parents table not loaded")
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/marketing/recipient-filter-options", tags=["marketing"])
@app.get("/marketing/filter-options", tags=["marketing"])
def get_marketing_filter_options(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    camps = fetch_by_campus("camps", campus_id, db)
    classes = fetch_by_campus("belt_classes", campus_id, db)
    return {"camps": camps, "belt_classes": classes}


@app.get("/marketing/recipients", tags=["marketing"])
def get_marketing_recipients(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("parents", campus_id, db)


@app.get("/marketing/campaigns", tags=["marketing"])
def get_marketing_campaigns(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_campaigns", campus_id, db)


@app.post("/marketing/campaigns", status_code=201, tags=["marketing"])
async def create_marketing_campaign(request: Request, db: Session = Depends(get_db)):
    content_type = request.headers.get("content-type", "")
    poster_bytes: bytes | None = None
    poster_filename: str | None = None
    poster_subtype: str | None = None

    if "application/json" in content_type:
        payload = await request.json()
    else:
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        upload = None
        for _, val in form.multi_items():
            if hasattr(val, "read"):
                upload = val
                break
        if upload is not None and hasattr(upload, "read"):
            poster_filename = getattr(upload, "filename", "poster.png") or "poster.png"
            ext = os.path.splitext(poster_filename)[1].lower()
            upload_ct = (getattr(upload, "content_type", "") or "").lower()
            if ext not in ALLOWED_IMAGE_EXTS and upload_ct not in ALLOWED_IMAGE_MIMES:
                raise HTTPException(status_code=400, detail="Only PNG, JPG, and JPEG poster images are allowed")
            poster_bytes = await upload.read()
            if len(poster_bytes) > MAX_POSTER_BYTES:
                raise HTTPException(status_code=400, detail="Poster image exceeds 5 MB limit")
            poster_subtype = "png" if (ext == ".png" or "png" in upload_ct) else "jpeg"

    tbl = metadata.tables.get("marketing_campaigns")
    inserted_id = None
    filtered: dict[str, Any] = {}
    if tbl is not None:
        valid_cols = {c.name for c in tbl.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = filtered.get("subject") or "Campaign"
        if filtered:
            try:
                result = db.execute(insert(tbl).values(**filtered))
                db.commit()
                inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    allowed_tbl = metadata.tables.get("allowed_emails")
    logs_tbl = metadata.tables.get("email_logs")
    sent_to: list[str] = []
    if allowed_tbl is not None:
        subject = str(payload.get("subject") or payload.get("name") or "LevelUp Academy")
        body = str(payload.get("body") or payload.get("message") or "")
        raw_html = str(payload.get("raw_html") or payload.get("html") or "") or None
        rows = db.execute(select(allowed_tbl)).fetchall()
        for r in rows:
            row_data = serialize_row(r)
            if row_data.get("is_active", 1) == 0:
                continue
            to_email = str(row_data.get("email", "")).strip()
            if not to_email:
                continue
            try:
                send_email(to_email, subject, body, poster_bytes, poster_filename, poster_subtype, raw_html=raw_html)
                sent_to.append(to_email)
                if logs_tbl is not None:
                    db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="sent"))
                    db.commit()
            except Exception as e:
                logger.error("Campaign email failed for %s: %s", to_email, e)
                if logs_tbl is not None:
                    try:
                        db.execute(insert(logs_tbl).values(to_email=to_email, subject=subject, body=body, status="failed", error_message=str(e)))
                        db.commit()
                    except SQLAlchemyError:
                        db.rollback()

    return {"message": "Created", "id": inserted_id, "data": filtered or payload, "emails_sent": sent_to}


@app.get("/marketing/templates", tags=["marketing"])
def get_marketing_templates(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("marketing_templates", campus_id, db)


@app.post("/marketing/templates", status_code=201, tags=["marketing"])
def create_marketing_template(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("marketing_templates")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "name" in valid_cols and not filtered.get("name"):
        filtered["name"] = filtered.get("subject") or "Template"
    if not filtered:
        return {"message": "Created", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.post("/expenses/upload-receipts", tags=["finance"])
def upload_expense_receipts():
    return {"message": "Uploaded", "urls": []}


@app.get("/expenses/categories", tags=["finance"])
def get_expense_categories(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expense_categories", campus_id, db)


@app.get("/expenses", tags=["finance"])
def get_expenses(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("expenses", campus_id, db)


@app.post("/expenses", status_code=201, tags=["finance"])
def create_expense(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("expenses")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if "date" in valid_cols and not filtered.get("date"):
        filtered["date"] = date.today().isoformat()
    if "purpose" in valid_cols and not filtered.get("purpose"):
        filtered["purpose"] = ""
    if not filtered:
        raise HTTPException(status_code=400, detail="No valid columns provided")
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/belt-teachers", tags=["belts"])
def get_belt_teachers_alias(campus_id: int | None = Query(None), db: Session = Depends(get_db)):
    return fetch_by_campus("camp_teachers", campus_id, db)


@app.post("/belt-teachers", status_code=201, tags=["belts"])
def create_belt_teacher_alias(payload: dict[str, Any], db: Session = Depends(get_db)):
    tbl = metadata.tables.get("camp_teachers")
    if tbl is None:
        return {"message": "Created", "data": payload}
    valid_cols = {c.name for c in tbl.columns}
    filtered = {k: v for k, v in payload.items() if k in valid_cols}
    if filtered.get("due_date"):
        filtered["due_date"] = str(filtered["due_date"])[:10]
    if not filtered:
        return {"message": "Assigned", "data": payload}
    try:
        result = db.execute(insert(tbl).values(**filtered))
        db.commit()
        inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        return {"message": "Created", "id": inserted_id, "data": filtered}
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))


@app.get("/api/tables", tags=["system"])
def list_tables():
    return {
        "configured_tables": len(TABLES),
        "loaded_tables": sorted(list(metadata.tables.keys())),
    }
