from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from html import escape
from typing import Any
from urllib.parse import quote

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


# ---------------------------------------------------------------------------
# Email templates (inline styles + tables so they render in real email clients)
# ---------------------------------------------------------------------------

FIELD_LABELS = {
    "company": "Company",
    "name": "Contact name",
    "role": "Role",
    "email": "Email",
    "project": "Project",
    "projectType": "Project type",
    "city": "City",
    "country": "Country",
    "material": "Material",
    "stage": "Project stage",
    "consent": "Contact authorization",
}

BRAND_NAME = "Talus & Arch"
BRAND_TAGLINE = "Stone Procurement"

C_PAPER = "#111111"
C_CARD = "#1a1a1a"
C_LINE = "#343434"
C_GOLD = "#b7a17a"
C_GOLD_2 = "#d0be9c"
C_MUTED = "#a0a0a0"
C_TEXT = "#e5e3dc"
C_WHITE = "#ffffff"

SERIF = "'Playfair Display',Georgia,'Times New Roman',serif"
SANS = "'Inter','Helvetica Neue',Arial,Helvetica,sans-serif"


def _html_text(value: str) -> str:
    return escape(value).replace("\r\n", "\n").replace("\n", "<br>")


def _label_for(key: str) -> str:
    return FIELD_LABELS.get(key, re.sub(r"(?<!^)(?=[A-Z])", " ", key).replace("_", " ").capitalize())


def _eyebrow(text_value: str) -> str:
    return (
        f'<div style="font-family:{SANS};font-size:10px;font-weight:700;letter-spacing:2.4px;'
        f'text-transform:uppercase;color:{C_GOLD};margin:0 0 14px 0;">{escape(text_value)}</div>'
    )


def _paragraph(text_value: str) -> str:
    return (
        f'<p style="margin:0 0 20px 0;font-family:{SANS};font-size:14px;line-height:26px;'
        f'color:{C_TEXT};">{text_value}</p>'
    )


def _reference_badge(inquiry_id: str) -> str:
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:8px 0 30px 0;"><tr>'
        f'<td bgcolor="{C_PAPER}" style="background:{C_PAPER};border-left:2px solid {C_GOLD};padding:16px 20px;">'
        f'<div style="font-family:{SANS};font-size:9px;font-weight:700;letter-spacing:2px;'
        f'text-transform:uppercase;color:{C_MUTED};margin-bottom:6px;">Inquiry reference</div>'
        f'<div style="font-family:Consolas,Menlo,Monaco,monospace;font-size:13px;color:{C_GOLD_2};">'
        f"{escape(inquiry_id)}</div></td></tr></table>"
    )


def _section_label(text_value: str) -> str:
    return (
        f'<div style="font-family:{SANS};font-size:9px;font-weight:700;letter-spacing:2px;'
        f'text-transform:uppercase;color:{C_GOLD};margin:30px 0 4px 0;">{escape(text_value)}</div>'
    )


def _detail_rows(data: dict[str, str]) -> str:
    ordered_keys = [key for key in FIELD_LABELS if key in data]
    ordered_keys += [key for key in data if key not in FIELD_LABELS]
    rows = []
    for key in ordered_keys:
        value = "Granted" if key == "consent" and data[key] == "on" else data[key]
        rows.append(
            f'<tr>'
            f'<td width="38%" valign="top" style="padding:14px 12px 14px 0;border-bottom:1px solid {C_LINE};'
            f'font-family:{SANS};font-size:9px;font-weight:600;letter-spacing:1.8px;text-transform:uppercase;'
            f'color:{C_MUTED};">{escape(_label_for(key))}</td>'
            f'<td valign="top" style="padding:12px 0;border-bottom:1px solid {C_LINE};font-family:{SANS};'
            f'font-size:14px;line-height:22px;color:{C_WHITE};">{_html_text(value)}</td>'
            f"</tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border-top:1px solid {C_LINE};">{"".join(rows)}</table>'
    )


def _steps(items: list[tuple[str, str]]) -> str:
    rows = []
    for index, (title, body) in enumerate(items, start=1):
        rows.append(
            f'<tr>'
            f'<td width="56" valign="top" style="padding:20px 0;border-bottom:1px solid {C_LINE};'
            f'font-family:{SERIF};font-size:26px;color:{C_GOLD};">{index:02d}</td>'
            f'<td valign="top" style="padding:20px 0;border-bottom:1px solid {C_LINE};">'
            f'<div style="font-family:{SERIF};font-size:18px;color:{C_WHITE};margin-bottom:4px;">{escape(title)}</div>'
            f'<div style="font-family:{SANS};font-size:12px;line-height:20px;color:{C_MUTED};">{escape(body)}</div>'
            f"</td></tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border-top:1px solid {C_LINE};">{"".join(rows)}</table>'
    )


def _button(label: str, href: str) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:32px 0 8px 0;">'
        f'<tr><td bgcolor="{C_GOLD}" style="background:{C_GOLD};">'
        f'<a href="{escape(href)}" style="display:inline-block;padding:16px 30px;font-family:{SANS};font-size:10px;'
        f'font-weight:700;letter-spacing:2px;text-transform:uppercase;color:{C_PAPER};text-decoration:none;">'
        f"{label} &nbsp;&rarr;</a></td></tr></table>"
    )


def _email_shell(preheader: str, eyebrow: str, heading: str, body_html: str, footer_note: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en" style="background:{C_PAPER};">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark light">
  <meta name="supported-color-schemes" content="dark light">
  <title>{escape(heading)}</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&family=Playfair+Display:wght@400;500&display=swap" rel="stylesheet">
</head>
<body bgcolor="{C_PAPER}" style="margin:0;padding:0;background:{C_PAPER};-webkit-text-size-adjust:100%;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{escape(preheader)}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{C_PAPER}" style="background:{C_PAPER};">
    <tr>
      <td align="center" style="padding:40px 16px;">
        <table role="presentation" width="620" cellpadding="0" cellspacing="0" border="0" bgcolor="{C_CARD}"
               style="width:100%;max-width:620px;background:{C_CARD};border:1px solid {C_LINE};">
          <tr><td height="3" style="height:3px;line-height:3px;font-size:3px;background:{C_GOLD};">&nbsp;</td></tr>
          <tr>
            <td style="padding:30px 40px;border-bottom:1px solid {C_LINE};">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
                <td valign="middle" style="padding-right:14px;font-family:{SERIF};font-size:22px;color:{C_GOLD};">&#9670;</td>
                <td valign="middle">
                  <div style="font-family:{SERIF};font-size:19px;letter-spacing:1.6px;color:{C_WHITE};">{escape(BRAND_NAME)}</div>
                  <div style="font-family:{SANS};font-size:8px;font-weight:600;letter-spacing:4px;text-transform:uppercase;
                              color:#c8c4b9;margin-top:3px;">{escape(BRAND_TAGLINE)}</div>
                </td>
              </tr></table>
            </td>
          </tr>
          <tr>
            <td style="padding:48px 40px 20px 40px;">
              {_eyebrow(eyebrow)}
              <h1 style="margin:0 0 26px 0;font-family:{SERIF};font-size:36px;line-height:42px;font-weight:400;
                         letter-spacing:-0.8px;color:{C_WHITE};">{escape(heading)}</h1>
              {body_html}
            </td>
          </tr>
          <tr>
            <td bgcolor="{C_PAPER}" style="background:{C_PAPER};padding:28px 40px;border-top:1px solid {C_LINE};">
              <div style="font-family:{SERIF};font-size:14px;letter-spacing:1.4px;color:{C_GOLD_2};margin-bottom:10px;">{escape(BRAND_NAME)}</div>
              <div style="font-family:{SANS};font-size:11px;line-height:18px;color:{C_MUTED};">{escape(footer_note)}</div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_resend_email(
    recipient: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    reply_to: str | None = None,
) -> None:
    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("RESEND_FROM_EMAIL")
    if not api_key or not sender:
        raise RuntimeError("Resend email delivery is not configured.")
    payload: dict[str, Any] = {"from": sender, "to": [recipient], "subject": subject, "text": text_body}
    if html_body:
        payload["html"] = html_body
    if reply_to:
        payload["reply_to"] = reply_to
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=15,
    )
    response.raise_for_status()


def notify_inquiry(inquiry: Inquiry) -> None:
    data = inquiry.submitted_data
    inquiry_id = str(inquiry.id)
    notification_email = os.getenv("INQUIRY_NOTIFICATION_EMAIL", "info@talusandarch.com")

    # ---- Internal notification ----
    text_summary = "\n".join(f"{_label_for(key)}: {value}" for key, value in data.items())
    if inquiry.upload_keys:
        text_summary += "\n\nPrivate document object keys:\n" + "\n".join(inquiry.upload_keys)
    internal_text = f"A project sourcing inquiry was submitted.\n\n{text_summary}\n\nInquiry reference: {inquiry_id}"

    documents_html = ""
    if inquiry.upload_keys:
        items = "".join(
            f'<li style="margin:0 0 8px 0;font-family:Consolas,Menlo,Monaco,monospace;font-size:12px;'
            f'color:{C_GOLD_2};">{escape(key)}</li>'
            for key in inquiry.upload_keys
        )
        documents_html = (
            _section_label(f"Attached documents ({len(inquiry.upload_keys)})")
            + f'<ul style="margin:12px 0 0 0;padding-left:18px;">{items}</ul>'
        )

    mailto = f"mailto:{quote(inquiry.email)}?subject={quote('Re: ' + inquiry.project_name)}"
    internal_body = (
        _paragraph(
            f'<strong style="color:{C_WHITE};">{escape(inquiry.contact_name)}</strong> from '
            f'<strong style="color:{C_WHITE};">{escape(inquiry.company)}</strong> has submitted a project '
            f'sourcing inquiry for <strong style="color:{C_GOLD_2};">{escape(inquiry.project_name)}</strong>.'
        )
        + _reference_badge(inquiry_id)
        + _detail_rows(data)
        + documents_html
        + _button(f"Reply to {escape(inquiry.contact_name)}", mailto)
        + '<div style="height:24px;"></div>'
    )
    send_resend_email(
        notification_email,
        "New Talus & Arch project inquiry",
        internal_text,
        html_body=_email_shell(
            preheader=f"{inquiry.contact_name} from {inquiry.company} - {inquiry.project_name}",
            eyebrow="New inquiry",
            heading="A new project inquiry has arrived",
            body_html=internal_body,
            footer_note="Internal notification. Reply directly to this email to reach the sender.",
        ),
        reply_to=inquiry.email,
    )

    # ---- Confirmation to the person who inquired ----
    summary_keys = ("project", "projectType", "material", "city", "country", "stage")
    summary_data = {key: data[key] for key in summary_keys if data.get(key)}
    confirmation_text = (
        f"Hello {inquiry.contact_name},\n\n"
        "Thank you for sharing your project details. Your inquiry has been received for review. "
        "Initial response timing may vary depending on project complexity and inquiry volume.\n\n"
        f"Reference: {inquiry_id}\n\n{BRAND_NAME}"
    )
    confirmation_body = (
        _paragraph(f"Hello {escape(inquiry.contact_name)},")
        + _paragraph(
            "Thank you for sharing your project details. Your inquiry has been received "
            "and is now with our team for review."
        )
        + _reference_badge(inquiry_id)
        + _section_label("Your submission")
        + '<div style="height:10px;"></div>'
        + _detail_rows(summary_data)
        + _section_label("What happens next")
        + '<div style="height:10px;"></div>'
        + _steps(
            [
                ("Review", "Our team reviews your project brief and any documents you shared."),
                ("Material assessment", "We consider suitable stone options against your requirements."),
                ("Response", "We get back to you with next steps."),
            ]
        )
        + f'<p style="margin:28px 0 20px 0;font-family:{SANS};font-size:12px;line-height:20px;color:{C_MUTED};">'
        "Initial response timing may vary depending on project complexity and inquiry volume. "
        "To add anything, simply reply to this email and quote your reference.</p>"
        + _paragraph(f'Kind regards,<br><strong style="color:{C_WHITE};">{escape(BRAND_NAME)}</strong>')
    )
    send_resend_email(
        inquiry.email,
        "We received your Talus & Arch project inquiry",
        confirmation_text,
        html_body=_email_shell(
            preheader="Your inquiry has been received and is under review.",
            eyebrow="Inquiry received",
            heading="Thank you. We have your project details.",
            body_html=confirmation_body,
            footer_note=f"You are receiving this email because a project inquiry was submitted to {BRAND_NAME} using this address.",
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