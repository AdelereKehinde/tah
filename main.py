from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from html import escape
from typing import Any

import boto3
import httpx
from botocore.config import Config
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    Uuid,
    create_engine,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)

from email_templates import DocumentEntry, render_confirmation_email, render_owner_email

load_dotenv()

logger = logging.getLogger("inquiries")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES_PER_INQUIRY = 10
MAX_FIELDS = 40
MAX_FIELD_LENGTH = 4000
MAX_EMAIL_ATTACHMENT_BYTES = 25 * 1024 * 1024  # raw bytes; Resend caps an email at 40 MB after base64
MAX_DOWNLOAD_LINK_SECONDS = 7 * 24 * 3600  # S3-compatible presigned URLs cannot outlive 7 days
RETRY_BATCH_SIZE = 20

FILE_TYPES = {
    "pdf": ("application/pdf",),
    "doc": ("application/msword",),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
    "xls": ("application/vnd.ms-excel",),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",),
    "jpg": ("image/jpeg",),
    "jpeg": ("image/jpeg",),
    "png": ("image/png",),
    "dwg": ("application/acad", "application/octet-stream"),
    "dxf": ("application/dxf", "application/octet-stream"),
}
IMAGE_CONTENT_TYPES = {"image/jpeg", "image/png"}
OBJECT_KEY_PATTERN = re.compile(r"inquiries/[a-f0-9]{32}\.([a-z0-9]+)")
FIELD_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

REQUIRED_FIELDS = (
    "company",
    "name",
    "role",
    "email",
    "project",
    "projectType",
    "city",
    "country",
    "material",
    "stage",
    "consent",
)
FIELD_MAX_LENGTHS = {"company": 200, "name": 200, "project": 200, "email": 320}


# ---------------------------------------------------------------------------
# Database models
# ---------------------------------------------------------------------------

JsonType = JSON().with_variant(JSONB, "postgresql")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Inquiry(Base):
    __tablename__ = "inquiries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), unique=True, nullable=False)
    company: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    project_name: Mapped[str] = mapped_column(String(200), nullable=False)
    submitted_data: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)
    owner_notified: Mapped[bool] = mapped_column(nullable=False, default=False)
    confirmation_sent: Mapped[bool] = mapped_column(nullable=False, default=False)
    notification_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_notification_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    files: Mapped[list[InquiryFile]] = relationship(
        back_populates="inquiry", order_by="InquiryFile.created_at"
    )


class InquiryFile(Base):
    """An uploaded document. Created at presign time, attached to an inquiry on submission."""

    __tablename__ = "inquiry_files"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("inquiries.id", ondelete="CASCADE"), nullable=True, index=True
    )
    object_key: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    inquiry: Mapped[Inquiry | None] = relationship(back_populates="files")


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------

class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=MAX_FILE_BYTES)


class InquirySubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: uuid.UUID
    data: dict[str, str] = Field(min_length=1, max_length=MAX_FIELDS)
    upload_keys: list[str] = Field(default_factory=list, max_length=MAX_FILES_PER_INQUIRY)

    @field_validator("data")
    @classmethod
    def validate_form_data(cls, data: dict[str, str]) -> dict[str, str]:
        for key, value in data.items():
            if not FIELD_NAME_PATTERN.fullmatch(key):
                raise ValueError("Inquiry contains an invalid field name.")
            if len(value) > FIELD_MAX_LENGTHS.get(key, MAX_FIELD_LENGTH):
                raise ValueError(f"The '{key}' field exceeds the allowed length.")
        missing = [field for field in REQUIRED_FIELDS if not data.get(field, "").strip()]
        if missing:
            raise ValueError("Complete all required inquiry fields: " + ", ".join(missing))
        if data["consent"] != "on":
            raise ValueError("Contact authorization is required.")
        if not EMAIL_PATTERN.fullmatch(data["email"].strip()):
            raise ValueError("Enter a valid business email address.")
        return data


# ---------------------------------------------------------------------------
# App, CORS, infrastructure
# ---------------------------------------------------------------------------

app = FastAPI(title="Talus & Arch Inquiry Service", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip().rstrip("/")
        for origin in os.getenv("FRONTEND_ORIGINS", "").split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    max_age=600,
)


@lru_cache
def get_engine():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=503, detail="Inquiry database is not configured.")
    return create_engine(database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)


@lru_cache
def get_session_factory():
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def storage_bucket() -> str:
    bucket = os.getenv("B2_BUCKET_NAME")
    if not bucket:
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")
    return bucket


def get_storage_client():
    endpoint_url = os.getenv("B2_ENDPOINT_URL")
    region = os.getenv("B2_REGION")
    access_key = os.getenv("B2_KEY_ID")
    secret_key = os.getenv("B2_APPLICATION_KEY")
    if not all((endpoint_url, region, access_key, secret_key)):
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(signature_version="s3v4"),
    )


def confirmation_enabled() -> bool:
    return os.getenv("SEND_CONFIRMATION_EMAIL", "true").strip().lower() == "true"


def download_link_ttl() -> int:
    try:
        requested = int(os.getenv("DOWNLOAD_LINK_TTL_SECONDS", str(MAX_DOWNLOAD_LINK_SECONDS)))
    except ValueError:
        requested = MAX_DOWNLOAD_LINK_SECONDS
    return max(60, min(requested, MAX_DOWNLOAD_LINK_SECONDS))


# ---------------------------------------------------------------------------
# Signed gallery links (the "Review project gallery" button in the owner email)
# ---------------------------------------------------------------------------

GALLERY_FILE_URL_SECONDS = 3600  # image/document URLs inside the gallery page


def gallery_secret() -> str | None:
    return os.getenv("GALLERY_SECRET") or os.getenv("ADMIN_TOKEN")


def gallery_link_seconds() -> int:
    try:
        days = int(os.getenv("GALLERY_LINK_DAYS", "30"))
    except ValueError:
        days = 30
    return max(1, min(days, 365)) * 86400


def gallery_signature(inquiry_id: str, expires: int) -> str:
    secret = (gallery_secret() or "").encode()
    return hmac.new(secret, f"{inquiry_id}.{expires}".encode(), hashlib.sha256).hexdigest()


def build_gallery_url(inquiry: Inquiry) -> str | None:
    """Return a signed gallery link, or None when it is not configured or there are no files."""
    base = (os.getenv("PUBLIC_API_URL") or "").strip().rstrip("/")
    if not base or not gallery_secret() or not inquiry.files:
        return None
    expires = int(time.time()) + gallery_link_seconds()
    inquiry_id = str(inquiry.id)
    return f"{base}/gallery/{inquiry_id}?exp={expires}&sig={gallery_signature(inquiry_id, expires)}"


# ---------------------------------------------------------------------------
# Health and uploads
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> dict[str, str]:
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=503, detail="Inquiry database is unavailable.") from error
    return {"status": "ok"}


@app.post("/api/uploads/presign")
def presign_upload(request: UploadRequest) -> dict[str, str]:
    filename = re.sub(r"[\x00-\x1f\x7f]", "", request.file_name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    content_types = FILE_TYPES.get(extension)
    if not content_types:
        raise HTTPException(status_code=415, detail="This document type is not supported.")

    content_type = content_types[0]
    object_key = f"inquiries/{uuid.uuid4().hex}.{extension}"
    client = get_storage_client()
    try:
        upload_url = client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": storage_bucket(),
                "Key": object_key,
                "ContentLength": request.size,
                "ContentType": content_type,
            },
            ExpiresIn=300,
        )
    except Exception as error:
        raise HTTPException(status_code=502, detail="A secure upload link could not be created.") from error

    with get_session_factory()() as session:
        session.add(
            InquiryFile(
                object_key=object_key,
                original_filename=filename,
                content_type=content_type,
                size_bytes=request.size,
            )
        )
        session.commit()
    return {"upload_url": upload_url, "object_key": object_key, "content_type": content_type}


def claim_uploads(session: Session, object_keys: list[str]) -> list[InquiryFile]:
    """Validate submitted keys against presign records and storage; return them in submitted order."""
    if len(set(object_keys)) != len(object_keys):
        raise HTTPException(status_code=400, detail="A document was attached more than once.")
    if not object_keys:
        return []
    for key in object_keys:
        match = OBJECT_KEY_PATTERN.fullmatch(key)
        if not match or match.group(1) not in FILE_TYPES:
            raise HTTPException(status_code=400, detail="A document reference is invalid.")

    records = {
        record.object_key: record
        for record in session.scalars(
            select(InquiryFile).where(InquiryFile.object_key.in_(object_keys)).with_for_update()
        )
    }
    client = get_storage_client()
    bucket = storage_bucket()
    claimed: list[InquiryFile] = []
    for key in object_keys:
        record = records.get(key)
        if record is None or record.inquiry_id is not None:
            raise HTTPException(status_code=400, detail="A document reference is invalid or already used.")
        try:
            metadata = client.head_object(Bucket=bucket, Key=key)
        except Exception as error:
            raise HTTPException(
                status_code=400, detail="An attached document is missing from private storage."
            ) from error
        if (
            metadata.get("ContentLength") != record.size_bytes
            or metadata.get("ContentType") != record.content_type
        ):
            raise HTTPException(
                status_code=400, detail="An attached document failed the storage validation check."
            )
        claimed.append(record)
    return claimed


# ---------------------------------------------------------------------------
# Email delivery
# ---------------------------------------------------------------------------

class NotificationError(Exception):
    """Raised when the inquiry is stored but email delivery did not complete."""


def send_resend_email(
    recipient: str,
    subject: str,
    text_body: str,
    html_body: str,
    reply_to: str | None = None,
    attachments: list[dict[str, str]] | None = None,
) -> None:
    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("RESEND_FROM_EMAIL")
    if not api_key or not sender:
        raise RuntimeError("Resend email delivery is not configured.")
    payload: dict[str, Any] = {
        "from": sender,
        "to": [recipient],
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }
    if reply_to:
        payload["reply_to"] = reply_to
    if attachments:
        payload["attachments"] = attachments
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=60,
    )
    response.raise_for_status()


def prepare_documents(files: list[InquiryFile]) -> tuple[list[dict[str, str]], list[DocumentEntry]]:
    """Attach images first, then other documents while the size budget allows; link the rest privately."""
    if not files:
        return [], []
    client = get_storage_client()
    bucket = storage_bucket()
    budget = MAX_EMAIL_ATTACHMENT_BYTES
    attachments: list[dict[str, str]] = []
    entries: list[DocumentEntry] = []

    for record in sorted(files, key=lambda item: item.content_type not in IMAGE_CONTENT_TYPES):
        if record.size_bytes <= budget:
            body = client.get_object(Bucket=bucket, Key=record.object_key)["Body"].read()
            attachments.append(
                {
                    "filename": record.original_filename,
                    "content": base64.b64encode(body).decode("ascii"),
                    "content_type": record.content_type,
                }
            )
            budget -= record.size_bytes
            entries.append(DocumentEntry(record.original_filename, record.size_bytes))
        else:
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": record.object_key},
                ExpiresIn=download_link_ttl(),
            )
            entries.append(DocumentEntry(record.original_filename, record.size_bytes, url))
    return attachments, entries


def send_owner_notification(inquiry: Inquiry) -> None:
    recipient = os.getenv("INQUIRY_NOTIFICATION_EMAIL")
    if not recipient:
        raise RuntimeError("INQUIRY_NOTIFICATION_EMAIL is not configured.")
    attachments, documents = prepare_documents(inquiry.files)
    html_body, text_body = render_owner_email(
        inquiry_id=str(inquiry.id),
        data=inquiry.submitted_data,
        documents=documents,
        link_ttl_seconds=download_link_ttl(),
        gallery_url=build_gallery_url(inquiry),
    )
    send_resend_email(
        recipient,
        "New Talus & Arch project inquiry",
        text_body,
        html_body,
        reply_to=inquiry.email,
        attachments=attachments,
    )


def send_confirmation(inquiry: Inquiry) -> None:
    html_body, text_body = render_confirmation_email(
        inquiry_id=str(inquiry.id), data=inquiry.submitted_data
    )
    send_resend_email(
        inquiry.email, "We received your Talus & Arch project inquiry", text_body, html_body
    )


def notifications_pending(inquiry: Inquiry) -> bool:
    return not inquiry.owner_notified or (confirmation_enabled() and not inquiry.confirmation_sent)


def deliver_notifications(session: Session, inquiry: Inquiry) -> None:
    """Send whichever emails are still outstanding. Progress and failures are persisted."""
    session.refresh(inquiry, with_for_update=True)  # row lock: concurrent retries cannot double-send
    if not notifications_pending(inquiry):
        session.commit()
        return
    try:
        if not inquiry.owner_notified:
            send_owner_notification(inquiry)
            inquiry.owner_notified = True
            session.commit()
        if confirmation_enabled() and not inquiry.confirmation_sent:
            send_confirmation(inquiry)
            inquiry.confirmation_sent = True
        inquiry.notification_attempts += 1
        inquiry.last_notification_error = None
        session.commit()
    except Exception as error:
        logger.exception("Notification failed for inquiry %s", inquiry.id)
        session.rollback()
        inquiry.notification_attempts += 1
        inquiry.last_notification_error = f"{type(error).__name__}: {error}"[:1000]
        session.commit()
        raise NotificationError(str(inquiry.id)) from error


# ---------------------------------------------------------------------------
# Inquiry routes
# ---------------------------------------------------------------------------

def find_inquiry(session: Session, idempotency_key: uuid.UUID) -> Inquiry | None:
    return session.scalar(select(Inquiry).where(Inquiry.idempotency_key == idempotency_key))


def store_inquiry(session: Session, request: InquirySubmission) -> Inquiry:
    files = claim_uploads(session, request.upload_keys)
    data = request.data
    inquiry = Inquiry(
        idempotency_key=request.idempotency_key,
        company=data["company"],
        contact_name=data["name"],
        email=data["email"],
        project_name=data["project"],
        submitted_data=data,
        files=files,
    )
    session.add(inquiry)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = find_inquiry(session, request.idempotency_key)
        if existing is None:
            raise
        return existing
    return inquiry


@app.post("/api/inquiries", status_code=201)
def create_inquiry(request: InquirySubmission) -> dict[str, str]:
    with get_session_factory()() as session:
        inquiry = find_inquiry(session, request.idempotency_key) or store_inquiry(session, request)
        inquiry_id = str(inquiry.id)
        try:
            deliver_notifications(session, inquiry)
        except NotificationError as error:
            raise HTTPException(
                status_code=502,
                detail={
                    "stored": True,
                    "inquiry_id": inquiry_id,
                    "message": "The inquiry was stored, but email notifications could not be confirmed.",
                },
            ) from error
    return {"inquiry_id": inquiry_id, "email_notifications": "sent"}


@app.post("/api/admin/notifications/retry")
def retry_notifications(x_admin_token: str | None = Header(default=None)) -> dict[str, int]:
    """Retry inquiries whose emails failed. Call from a cron job with the X-Admin-Token header."""
    expected = os.getenv("ADMIN_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="Admin retry is not configured.")
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=401, detail="Invalid admin token.")

    conditions = [Inquiry.owner_notified.is_(False)]
    if confirmation_enabled():
        conditions.append(Inquiry.confirmation_sent.is_(False))

    delivered = failed = 0
    with get_session_factory()() as session:
        pending = session.scalars(
            select(Inquiry).where(or_(*conditions)).order_by(Inquiry.created_at).limit(RETRY_BATCH_SIZE)
        ).all()
        for inquiry in pending:
            try:
                deliver_notifications(session, inquiry)
                delivered += 1
            except NotificationError:
                failed += 1
    return {"delivered": delivered, "failed": failed}


# ---------------------------------------------------------------------------
# Private project gallery (opened from the owner email)
# ---------------------------------------------------------------------------

def _file_url(client: Any, bucket: str, record: InquiryFile, as_download: bool) -> str:
    params: dict[str, str] = {"Bucket": bucket, "Key": record.object_key}
    if as_download:
        safe_name = re.sub(r'["\\\r\n]', "", record.original_filename).encode("ascii", "replace").decode()
        params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'
    return client.generate_presigned_url("get_object", Params=params, ExpiresIn=GALLERY_FILE_URL_SECONDS)


def _size_label(size: int) -> str:
    return f"{size / 1024:.0f} KB" if size < 1024**2 else f"{size / 1024**2:.1f} MB"


def render_gallery(inquiry: Inquiry, client: Any, bucket: str) -> str:
    images = [f for f in inquiry.files if f.content_type in IMAGE_CONTENT_TYPES]
    documents = [f for f in inquiry.files if f.content_type not in IMAGE_CONTENT_TYPES]

    image_cards = "".join(
        f'<figure><a href="{escape(_file_url(client, bucket, f, False))}" target="_blank" rel="noopener">'
        f'<img src="{escape(_file_url(client, bucket, f, False))}" alt="{escape(f.original_filename)}" loading="lazy"></a>'
        f"<figcaption><span>{escape(f.original_filename)}</span>"
        f'<a href="{escape(_file_url(client, bucket, f, True))}">Download</a></figcaption></figure>'
        for f in images
    )
    document_rows = "".join(
        f"<li><span>{escape(f.original_filename)} <small>{_size_label(f.size_bytes)}</small></span>"
        f'<a href="{escape(_file_url(client, bucket, f, True))}">Download</a></li>'
        for f in documents
    )
    images_html = f'<h2>Images ({len(images)})</h2><div class="grid">{image_cards}</div>' if images else ""
    documents_html = f"<h2>Documents ({len(documents)})</h2><ul>{document_rows}</ul>" if documents else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Project gallery - {escape(inquiry.project_name)}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#111;color:#e5e3dc;font-family:Inter,Arial,sans-serif;line-height:1.6}}
.wrap{{max-width:1100px;margin:0 auto;padding:48px 24px}}
.eyebrow{{color:#b7a17a;font-size:11px;font-weight:700;letter-spacing:.2em;text-transform:uppercase}}
h1{{font:400 38px Georgia,serif;margin:10px 0 6px;color:#fff}}
.meta{{color:#a0a0a0;font-size:13px;margin:0 0 6px}}.ref{{font-family:Consolas,monospace;color:#d0be9c;font-size:12px}}
h2{{color:#b7a17a;font-size:11px;letter-spacing:.2em;text-transform:uppercase;margin:42px 0 16px}}
.grid{{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}}
figure{{margin:0;background:#1a1a1a;border:1px solid #343434}}
figure img{{display:block;width:100%;height:220px;object-fit:cover}}
figcaption{{display:flex;justify-content:space-between;gap:10px;padding:10px 12px;font-size:12px}}
figcaption span{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
a{{color:#d0be9c}}ul{{list-style:none;padding:0;margin:0;border-top:1px solid #343434}}
li{{display:flex;justify-content:space-between;gap:12px;padding:14px 0;border-bottom:1px solid #343434;font-size:14px}}
small{{color:#a0a0a0}}.note{{margin-top:48px;color:#777;font-size:11px}}
</style></head><body><div class="wrap">
<div class="eyebrow">Project gallery</div>
<h1>{escape(inquiry.project_name)}</h1>
<p class="meta">{escape(inquiry.contact_name)} &middot; {escape(inquiry.company)} &middot; {escape(inquiry.email)}</p>
<p class="ref">Reference {escape(str(inquiry.id))}</p>
{images_html}{documents_html}
<p class="note">File links on this page expire after one hour. Reload the page to refresh them.</p>
</div></body></html>"""


@app.get("/gallery/{inquiry_id}", response_class=HTMLResponse)
def view_gallery(inquiry_id: uuid.UUID, exp: int, sig: str) -> HTMLResponse:
    """Signed, expiring page showing the files a client uploaded with an inquiry."""
    if not gallery_secret():
        raise HTTPException(status_code=503, detail="Gallery is not configured.")
    expected = gallery_signature(str(inquiry_id), exp)
    if exp < time.time() or not hmac.compare_digest(sig.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="This gallery link is invalid or has expired.")

    with get_session_factory()() as session:
        inquiry = session.get(Inquiry, inquiry_id)
        if inquiry is None:
            raise HTTPException(status_code=404, detail="Inquiry not found.")
        page = render_gallery(inquiry, get_storage_client(), storage_bucket())

    return HTMLResponse(
        page,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )