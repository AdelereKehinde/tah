from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import boto3
import httpx
from dotenv import load_dotenv
from botocore.config import Config
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import DateTime, JSON, String, Uuid, create_engine, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

load_dotenv()

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES_PER_INQUIRY = 5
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
REQUIRED_FIELDS = {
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
}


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
    submitted_data: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False
    )
    upload_keys: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    notifications_sent: Mapped[bool] = mapped_column(nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=MAX_FILE_BYTES)


class InquirySubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: uuid.UUID
    data: dict[str, str] = Field(min_length=1, max_length=24)
    upload_keys: list[str] = Field(default_factory=list, max_length=MAX_FILES_PER_INQUIRY)

    @field_validator("data")
    @classmethod
    def validate_form_data(cls, data: dict[str, str]) -> dict[str, str]:
        if not REQUIRED_FIELDS.issubset(data):
            raise ValueError("Complete all required inquiry fields.")
        if any(len(key) > 40 or len(value) > 4000 for key, value in data.items()):
            raise ValueError("Inquiry fields exceed the allowed length.")
        if data.get("consent") != "on":
            raise ValueError("Contact authorization is required.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", data.get("email", "")):
            raise ValueError("Enter a valid business email address.")
        return data


app = FastAPI(title="Talus & Arch Inquiry Service", version="1.0.0")
allowed_origins = [
    origin.strip()
    for origin in os.getenv("FRONTEND_ORIGINS", "").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@lru_cache
def get_engine():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=503, detail="Inquiry database is not configured.")
    return create_engine(database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def get_session_factory():
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_storage_client():
    endpoint_url = os.getenv("B2_ENDPOINT_URL")
    region = os.getenv("B2_REGION")
    access_key = os.getenv("B2_KEY_ID")
    secret_key = os.getenv("B2_APPLICATION_KEY")
    if not all((endpoint_url, region, access_key, secret_key, os.getenv("B2_BUCKET_NAME"))):
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(signature_version="s3v4"),
    )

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
    filename = request.file_name.replace("\\", "/").rsplit("/", 1)[-1]
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    content_types = FILE_TYPES.get(extension)
    if not content_types:
        raise HTTPException(status_code=415, detail="This document type is not supported.")

    client = get_storage_client()
    bucket = os.environ["B2_BUCKET_NAME"]
    content_type = content_types[0]
    object_key = f"inquiries/{uuid.uuid4().hex}.{extension}"
    try:
        upload_url = client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": bucket,
                "Key": object_key,
                "ContentLength": request.size,
                "ContentType": content_type,
            },
            ExpiresIn=300,
        )
    except Exception as error:
        raise HTTPException(status_code=502, detail="A secure upload link could not be created.") from error
    return {"upload_url": upload_url, "object_key": object_key, "content_type": content_type}


def verify_uploaded_files(object_keys: list[str]) -> None:
    if len(set(object_keys)) != len(object_keys):
        raise HTTPException(status_code=400, detail="A document was attached more than once.")
    if not object_keys:
        return

    client = get_storage_client()
    bucket = os.environ["B2_BUCKET_NAME"]
    for key in object_keys:
        match = re.fullmatch(r"inquiries/([a-f0-9]{32})\.([a-z0-9]+)", key)
        if not match or match.group(2) not in FILE_TYPES:
            raise HTTPException(status_code=400, detail="A document reference is invalid.")
        try:
            metadata = client.head_object(Bucket=bucket, Key=key)
        except Exception as error:
            raise HTTPException(status_code=400, detail="An attached document is missing from private storage.") from error
        if (
            metadata.get("ContentLength", MAX_FILE_BYTES + 1) > MAX_FILE_BYTES
            or metadata.get("ContentType") not in FILE_TYPES[match.group(2)]
        ):
            raise HTTPException(status_code=400, detail="An attached document failed the storage validation check.")


def send_resend_email(recipient: str, subject: str, body: str) -> None:
    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("RESEND_FROM_EMAIL")
    if not api_key or not sender:
        raise RuntimeError("Resend email delivery is not configured.")
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"from": sender, "to": [recipient], "subject": subject, "text": body},
        timeout=15,
    )
    response.raise_for_status()


def notify_inquiry(inquiry: Inquiry) -> None:
    data = inquiry.submitted_data
    notification_email = os.getenv("INQUIRY_NOTIFICATION_EMAIL", "info@talusandarch.com")
    summary = "\n".join(f"{key}: {value}" for key, value in data.items())
    if inquiry.upload_keys:
        summary += "\n\nPrivate document object keys:\n" + "\n".join(inquiry.upload_keys)
    send_resend_email(
        notification_email,
        "New Talus & Arch project inquiry",
        f"A project sourcing inquiry was submitted.\n\n{summary}\n\nInquiry reference: {inquiry.id}",
    )
    send_resend_email(
        inquiry.email,
        "We received your Talus & Arch project inquiry",
        (
            f"Hello {inquiry.contact_name},\n\n"
            "Thank you for sharing your project details. Your inquiry has been received for review. "
            "Initial response timing may vary depending on project complexity and inquiry volume.\n\n"
            f"Reference: {inquiry.id}\n\nTalus & Arch"
        ),
    )


@app.post("/api/inquiries", status_code=201)
def create_inquiry(request: InquirySubmission) -> dict[str, str]:
    verify_uploaded_files(request.upload_keys)
    session_factory = get_session_factory()
    with session_factory() as session:
        inquiry = session.scalar(
            select(Inquiry).where(Inquiry.idempotency_key == request.idempotency_key)
        )
        if inquiry is None:
            data = request.data
            inquiry = Inquiry(
                idempotency_key=request.idempotency_key,
                company=data["company"],
                contact_name=data["name"],
                email=data["email"],
                project_name=data["project"],
                submitted_data=data,
                upload_keys=request.upload_keys,
            )
            session.add(inquiry)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                inquiry = session.scalar(
                    select(Inquiry).where(Inquiry.idempotency_key == request.idempotency_key)
                )
                if inquiry is None:
                    raise

        inquiry_id = str(inquiry.id)
        if inquiry.notifications_sent:
            return {"inquiry_id": inquiry_id, "email_notifications": "sent"}
        try:
            notify_inquiry(inquiry)
        except Exception as error:
            raise HTTPException(
                status_code=502,
                detail={
                    "stored": True,
                    "inquiry_id": inquiry_id,
                    "message": "The inquiry was stored, but email notifications could not be confirmed.",
                },
            ) from error

        inquiry.notifications_sent = True
        session.commit()
        return {"inquiry_id": inquiry_id, "email_notifications": "sent"}
