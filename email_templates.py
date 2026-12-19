"""HTML and plain-text email rendering for Talus & Arch inquiry notifications.

All styles are inline and layout is table-based so the emails render in real clients.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from urllib.parse import quote

BRAND_NAME = "Talus & Arch"
BRAND_TAGLINE = "Stone Procurement"

FIELD_LABELS = {
    "company": "Company",
    "name": "Contact name",
    "role": "Role",
    "email": "Email",
    "phone": "Phone",
    "website": "Website",
    "project": "Project",
    "projectType": "Project type",
    "city": "City",
    "region": "Region",
    "country": "Country",
    "description": "Project description",
    "material": "Material",
    "quantity": "Quantity",
    "specifications": "Specifications",
    "fabrication": "Fabrication",
    "stage": "Project stage",
    "awardDate": "Award date",
    "bidDate": "Bid date",
    "deliveryDate": "Delivery date",
    "schedule": "Schedule",
    "additional": "Additional information",
    "consent": "Contact authorization",
}
CONFIRMATION_KEYS = ("project", "projectType", "material", "city", "country", "stage")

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
MONO = "Consolas,Menlo,Monaco,monospace"


@dataclass(frozen=True)
class DocumentEntry:
    """An uploaded document. `url` is None when the file is attached to the email."""

    filename: str
    size_bytes: int
    url: str | None = None

    @property
    def attached(self) -> bool:
        return self.url is None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def label_for(key: str) -> str:
    return FIELD_LABELS.get(key, re.sub(r"(?<!^)(?=[A-Z])", " ", key).replace("_", " ").capitalize())


def ordered_items(data: dict[str, str]) -> list[tuple[str, str]]:
    keys = [key for key in FIELD_LABELS if key in data]
    keys += [key for key in data if key not in FIELD_LABELS]
    return [(key, data[key]) for key in keys]


def display_value(key: str, value: str) -> str:
    if key == "consent" and value == "on":
        return "Granted"
    return value.strip() or "Not provided"


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024**2:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024**2:.1f} MB"


def _html_text(value: str) -> str:
    return escape(value).replace("\r\n", "\n").replace("\n", "<br>")


def _eyebrow(value: str) -> str:
    return (
        f'<div style="font-family:{SANS};font-size:10px;font-weight:700;letter-spacing:2.4px;'
        f'text-transform:uppercase;color:{C_GOLD};margin:0 0 14px 0;">{escape(value)}</div>'
    )


def _paragraph(html: str) -> str:
    return (
        f'<p style="margin:0 0 20px 0;font-family:{SANS};font-size:14px;line-height:26px;'
        f'color:{C_TEXT};">{html}</p>'
    )


def _section_label(value: str) -> str:
    return (
        f'<div style="font-family:{SANS};font-size:9px;font-weight:700;letter-spacing:2px;'
        f'text-transform:uppercase;color:{C_GOLD};margin:30px 0 10px 0;">{escape(value)}</div>'
    )


def _reference_badge(inquiry_id: str) -> str:
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:8px 0 30px 0;"><tr>'
        f'<td bgcolor="{C_PAPER}" style="background:{C_PAPER};border-left:2px solid {C_GOLD};padding:16px 20px;">'
        f'<div style="font-family:{SANS};font-size:9px;font-weight:700;letter-spacing:2px;'
        f'text-transform:uppercase;color:{C_MUTED};margin-bottom:6px;">Inquiry reference</div>'
        f'<div style="font-family:{MONO};font-size:13px;color:{C_GOLD_2};">{escape(inquiry_id)}</div>'
        "</td></tr></table>"
    )


def _detail_rows(items: list[tuple[str, str]]) -> str:
    rows = []
    for key, value in items:
        shown = display_value(key, value)
        color = C_MUTED if shown == "Not provided" else C_WHITE
        rows.append(
            "<tr>"
            f'<td width="38%" valign="top" style="padding:14px 12px 14px 0;border-bottom:1px solid {C_LINE};'
            f'font-family:{SANS};font-size:9px;font-weight:600;letter-spacing:1.8px;text-transform:uppercase;'
            f'color:{C_MUTED};">{escape(label_for(key))}</td>'
            f'<td valign="top" style="padding:12px 0;border-bottom:1px solid {C_LINE};font-family:{SANS};'
            f'font-size:14px;line-height:22px;color:{color};">{_html_text(shown)}</td>'
            "</tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border-top:1px solid {C_LINE};">{"".join(rows)}</table>'
    )


def _documents_section(documents: list[DocumentEntry], link_ttl_seconds: int) -> str:
    if not documents:
        return ""
    days = max(1, link_ttl_seconds // 86400)
    rows = []
    for document in documents:
        if document.attached:
            status = f'<span style="color:{C_MUTED};">Attached to this email</span>'
        else:
            status = (
                f'<a href="{escape(document.url or "")}" style="color:{C_GOLD_2};text-decoration:underline;">'
                f"Secure download</a>"
                f'<span style="color:{C_MUTED};"> &middot; expires in {days} day{"s" if days != 1 else ""}</span>'
            )
        rows.append(
            "<tr>"
            f'<td valign="top" style="padding:12px 12px 12px 0;border-bottom:1px solid {C_LINE};font-family:{SANS};'
            f'font-size:13px;line-height:20px;color:{C_WHITE};">{escape(document.filename)}'
            f'<div style="font-size:11px;color:{C_MUTED};">{format_size(document.size_bytes)}</div></td>'
            f'<td valign="top" align="right" style="padding:12px 0;border-bottom:1px solid {C_LINE};'
            f'font-family:{SANS};font-size:12px;line-height:20px;">{status}</td>'
            "</tr>"
        )
    return (
        _section_label(f"Documents ({len(documents)})")
        + '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border-top:1px solid {C_LINE};">{"".join(rows)}</table>'
    )


def _steps(items: list[tuple[str, str]]) -> str:
    rows = []
    for index, (title, body) in enumerate(items, start=1):
        rows.append(
            "<tr>"
            f'<td width="56" valign="top" style="padding:20px 0;border-bottom:1px solid {C_LINE};'
            f'font-family:{SERIF};font-size:26px;color:{C_GOLD};">{index:02d}</td>'
            f'<td valign="top" style="padding:20px 0;border-bottom:1px solid {C_LINE};">'
            f'<div style="font-family:{SERIF};font-size:18px;color:{C_WHITE};margin-bottom:4px;">{escape(title)}</div>'
            f'<div style="font-family:{SANS};font-size:12px;line-height:20px;color:{C_MUTED};">{escape(body)}</div>'
            "</td></tr>"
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
        f"{escape(label)} &nbsp;&rarr;</a></td></tr></table>"
    )


def _shell(preheader: str, eyebrow: str, heading: str, body_html: str, footer_note: str) -> str:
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


# ---------------------------------------------------------------------------
# Public renderers: each returns (html_body, text_body)
# ---------------------------------------------------------------------------

def render_owner_email(
    *,
    inquiry_id: str,
    data: dict[str, str],
    documents: list[DocumentEntry],
    link_ttl_seconds: int,
    gallery_url: str | None = None,
) -> tuple[str, str]:
    contact, company = data.get("name", ""), data.get("company", "")
    project, email = data.get("project", ""), data.get("email", "")
    items = ordered_items(data)

    mailto = f"mailto:{quote(email)}?subject={quote('Re: ' + project)}"
    body = (
        _paragraph(
            f'<strong style="color:{C_WHITE};">{escape(contact)}</strong> from '
            f'<strong style="color:{C_WHITE};">{escape(company)}</strong> has submitted a project '
            f'sourcing inquiry for <strong style="color:{C_GOLD_2};">{escape(project)}</strong>.'
        )
        + _reference_badge(inquiry_id)
        + _detail_rows(items)
        + _documents_section(documents, link_ttl_seconds)
        + (_button(f"Review project gallery ({len(documents)})", gallery_url) if gallery_url else "")
        + _button(f"Reply to {contact}", mailto)
        + '<div style="height:24px;"></div>'
    )
    html = _shell(
        preheader=f"{contact} from {company} - {project}",
        eyebrow="New inquiry",
        heading="A new project inquiry has arrived",
        body_html=body,
        footer_note="Internal notification. Reply directly to this email to reach the sender.",
    )

    lines = ["A project sourcing inquiry was submitted.", ""]
    lines += [f"{label_for(key)}: {display_value(key, value)}" for key, value in items]
    if documents:
        days = max(1, link_ttl_seconds // 86400)
        lines += ["", f"Documents ({len(documents)}):"]
        for document in documents:
            size = format_size(document.size_bytes)
            if document.attached:
                lines.append(f"- {document.filename} ({size}) - attached")
            else:
                lines.append(f"- {document.filename} ({size}) - download (expires in {days}d): {document.url}")
    if gallery_url:
        lines += ["", f"Review project gallery: {gallery_url}"]
    lines += ["", f"Inquiry reference: {inquiry_id}"]
    return html, "\n".join(lines)


def render_confirmation_email(*, inquiry_id: str, data: dict[str, str]) -> tuple[str, str]:
    contact = data.get("name", "")
    summary = [(key, data[key]) for key in CONFIRMATION_KEYS if data.get(key, "").strip()]

    body = (
        _paragraph(f"Hello {escape(contact)},")
        + _paragraph(
            "Thank you for sharing your project details. Your inquiry has been received "
            "and is now with our team for review."
        )
        + _reference_badge(inquiry_id)
        + _section_label("Your submission")
        + _detail_rows(summary)
        + _section_label("What happens next")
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
    html = _shell(
        preheader="Your inquiry has been received and is under review.",
        eyebrow="Inquiry received",
        heading="Thank you. We have your project details.",
        body_html=body,
        footer_note=f"You are receiving this email because a project inquiry was submitted to {BRAND_NAME} using this address.",
    )
    text_body = (
        f"Hello {contact},\n\n"
        "Thank you for sharing your project details. Your inquiry has been received for review. "
        "Initial response timing may vary depending on project complexity and inquiry volume.\n\n"
        f"Reference: {inquiry_id}\n\n{BRAND_NAME}"
    )
    return html, text_body