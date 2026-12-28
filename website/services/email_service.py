"""Reusable SMTP email delivery and responsive CampusOS OTP email templates."""

from __future__ import annotations

import asyncio
import html
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional


class EmailDeliveryError(Exception):
    """Raised when SMTP is misconfigured or email delivery fails."""


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    username: str
    password: str
    from_email: str
    from_name: str
    use_tls: bool
    timeout_seconds: int


def get_smtp_config() -> SmtpConfig:
    """Load SMTP settings from environment variables without hardcoding credentials."""
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    port_raw = os.getenv("SMTP_PORT", "587").strip() or "587"
    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    use_tls_env = os.getenv("SMTP_USE_TLS", "true").strip().lower()
    use_tls = use_tls_env in {"1", "true", "yes", "on"}
    from_email = os.getenv("SMTP_FROM_EMAIL", "").strip() or username
    from_name = os.getenv("SMTP_FROM_NAME", "CampusOS Security").strip() or "CampusOS Security"
    timeout_raw = os.getenv("SMTP_TIMEOUT_SECONDS", "15").strip() or "15"
    try:
        timeout_seconds = max(5, int(timeout_raw))
    except ValueError:
        timeout_seconds = 15

    if not username or not password or not from_email:
        raise EmailDeliveryError(
            "Email service is not configured. Please verify SMTP credentials in the server environment."
        )

    return SmtpConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        from_email=from_email,
        from_name=from_name,
        use_tls=use_tls,
        timeout_seconds=timeout_seconds,
    )


def build_otp_email_content(
    *,
    otp_code: str,
    purpose_title: str,
    purpose_description: str,
    expiry_minutes: int = 5,
    recipient_name: Optional[str] = None,
    context_label: Optional[str] = None,
    extra_warning: Optional[str] = None,
) -> tuple[str, str, str]:
    """Build subject, plain-text body, and responsive HTML body for a CampusOS OTP email."""
    safe_title = html.escape(purpose_title)
    safe_desc = html.escape(purpose_description)
    safe_otp = html.escape(otp_code)
    greeting_name = html.escape(recipient_name.strip()) if recipient_name and recipient_name.strip() else "User"
    context_block_html = ""
    context_block_text = ""
    if context_label and context_label.strip():
        safe_ctx = html.escape(context_label.strip())
        context_block_html = (
            f'<p style="margin:0 0 16px 0;font-size:13px;color:#475569;">'
            f'<strong>Account / Context:</strong> {safe_ctx}</p>'
        )
        context_block_text = f"Account / Context: {context_label.strip()}\n"

    warning_text = (
        extra_warning.strip()
        if extra_warning and extra_warning.strip()
        else "Never share this code with anyone unless you explicitly initiated or authorized this request. CampusOS staff will never ask for your OTP over phone or unofficial chat."
    )
    safe_warning = html.escape(warning_text)

    subject = f"CampusOS Verification Code — {purpose_title}"

    text_body = (
        f"CampusOS Security Verification\n"
        f"==============================\n\n"
        f"Hello {recipient_name.strip() if recipient_name and recipient_name.strip() else 'User'},\n\n"
        f"{purpose_description}\n\n"
        f"{context_block_text}"
        f"Your 4-digit verification OTP is: {otp_code}\n\n"
        f"This OTP expires in {expiry_minutes} minutes and can only be used once.\n\n"
        f"SECURITY WARNING: {warning_text}\n\n"
        f"If you did not expect this email, you can safely ignore it.\n"
        f"— CampusOS Security Team"
    )

    spaced_digits = " ".join(list(safe_otp))
    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{safe_title}</title>
</head>
<body style="margin:0;padding:0;background-color:#f4f6fb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background-color:#f4f6fb;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="max-width:560px;background-color:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 10px 30px rgba(15,23,42,0.06);">
          <tr>
            <td style="background:linear-gradient(120deg,#17203d,#284592,#3867f4);padding:24px 28px;color:#ffffff;">
              <table role="presentation" cellpadding="0" cellspacing="0" width="100%">
                <tr>
                  <td>
                    <span style="display:inline-block;width:30px;height:30px;line-height:30px;text-align:center;border-radius:8px;background:rgba(255,255,255,0.18);font-weight:800;font-size:16px;color:#ffffff;vertical-align:middle;margin-right:10px;">C</span>
                    <span style="font-size:18px;font-weight:800;letter-spacing:-0.02em;vertical-align:middle;">CampusOS</span>
                  </td>
                  <td align="right" style="font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#cbd5ff;">
                    Security Verification
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:28px;">
              <p style="margin:0 0 8px 0;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#3867f4;">{safe_title}</p>
              <h1 style="margin:0 0 14px 0;font-size:21px;line-height:1.3;color:#0f172a;">Hello {greeting_name},</h1>
              <p style="margin:0 0 18px 0;font-size:14px;line-height:1.6;color:#334155;">{safe_desc}</p>
              {context_block_html}
              <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin:20px 0;">
                <tr>
                  <td align="center" style="background-color:#f8fafc;border:2px dashed #cbd5e1;border-radius:14px;padding:22px 16px;">
                    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:#64748b;margin-bottom:8px;">One-Time Verification Code</div>
                    <div style="font-family:'Courier New',Courier,monospace;font-size:36px;font-weight:800;letter-spacing:0.22em;color:#1e3a8a;line-height:1.1;">{spaced_digits}</div>
                    <div style="margin-top:10px;font-size:12px;font-weight:600;color:#475569;">Expires in {expiry_minutes} minutes · Single use only</div>
                  </td>
                </tr>
              </table>
              <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin:18px 0 0 0;">
                <tr>
                  <td style="background-color:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:13px 15px;font-size:12px;line-height:1.5;color:#9a3412;">
                    <strong>Security Notice:</strong> {safe_warning}
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:16px 28px;background-color:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;">
              If you did not trigger this verification, please ignore this message or contact your CampusOS administrator.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return subject, text_body, html_body


def build_invitation_email_content(
    *,
    invite_url: str,
    role_label: str,
    college_name: str,
    recipient_name: Optional[str] = None,
    classroom_name: Optional[str] = None,
) -> tuple[str, str, str]:
    """Build subject, text, and HTML content for a CampusOS invitation link email."""
    safe_role = html.escape(role_label)
    safe_college = html.escape(college_name)
    safe_url = html.escape(invite_url, quote=True)
    greeting = html.escape(recipient_name.strip()) if recipient_name and recipient_name.strip() else "there"
    extra_line = f" for {classroom_name}" if classroom_name else ""
    safe_extra = html.escape(extra_line)

    subject = f"You're invited to join {college_name} on CampusOS ({role_label})"
    text_body = (
        f"Hello {recipient_name or 'there'},\n\n"
        f"You have been invited to join {college_name}{extra_line} on CampusOS as a {role_label}.\n"
        f"Open your secure invitation link below to verify your email with a 4-digit OTP and complete registration:\n\n"
        f"{invite_url}\n\n"
        f"— CampusOS"
    )
    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#f4f6fb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:24px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#fff;border-radius:16px;border:1px solid #e2e8f0;overflow:hidden;">
        <tr><td style="background:linear-gradient(120deg,#17203d,#3867f4);padding:22px 26px;color:#fff;font-size:18px;font-weight:800;">CampusOS Invitation</td></tr>
        <tr><td style="padding:26px;">
          <h2 style="margin:0 0 12px 0;font-size:20px;">Hello {greeting},</h2>
          <p style="margin:0 0 18px 0;font-size:14px;line-height:1.6;color:#334155;">
            You have been invited to join <strong>{safe_college}</strong>{safe_extra} on CampusOS as a <strong>{safe_role}</strong>.
          </p>
          <p style="margin:0 0 22px 0;">
            <a href="{safe_url}" style="display:inline-block;padding:12px 22px;background:#3867f4;color:#ffffff;text-decoration:none;border-radius:10px;font-weight:700;font-size:14px;">Accept Invitation &amp; Verify Email</a>
          </p>
          <p style="margin:0;font-size:12px;color:#64748b;word-break:break-all;">Or copy this link: {safe_url}</p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text_body, html_body


def send_email_sync(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    reply_to: Optional[str] = None,
) -> None:
    """Synchronously deliver a multipart email over SMTP. Raises EmailDeliveryError on failure."""
    recipient = (to_email or "").strip()
    if not recipient or "@" not in recipient or "\r" in recipient or "\n" in recipient:
        raise EmailDeliveryError("Invalid recipient email address.")

    clean_subject = (subject or "").replace("\r", " ").replace("\n", " ").strip()
    if not clean_subject:
        raise EmailDeliveryError("Email subject cannot be empty.")

    clean_reply_to: Optional[str] = None
    if reply_to is not None and reply_to.strip():
        candidate = reply_to.strip()
        if "\r" in candidate or "\n" in candidate or "@" not in candidate:
            raise EmailDeliveryError("Invalid reply-to email address.")
        clean_reply_to = candidate

    cfg = get_smtp_config()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = clean_subject
    msg["From"] = f"{cfg.from_name} <{cfg.from_email}>"
    msg["To"] = recipient
    if clean_reply_to:
        msg["Reply-To"] = clean_reply_to
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    context = ssl.create_default_context()
    try:
        if cfg.port == 465:
            with smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout_seconds, context=context) as server:
                server.login(cfg.username, cfg.password)
                server.sendmail(cfg.from_email, [recipient], msg.as_string())
        else:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout_seconds) as server:
                server.ehlo()
                if cfg.use_tls:
                    server.starttls(context=context)
                    server.ehlo()
                server.login(cfg.username, cfg.password)
                server.sendmail(cfg.from_email, [recipient], msg.as_string())
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailDeliveryError("SMTP authentication failed. Check email credentials.") from exc
    except smtplib.SMTPException as exc:
        raise EmailDeliveryError(f"Failed to deliver email via SMTP: {exc}") from exc
    except OSError as exc:
        raise EmailDeliveryError(f"Could not connect to SMTP server: {exc}") from exc


async def send_email_async(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str,
    reply_to: Optional[str] = None,
) -> None:
    """Send email without blocking the FastAPI async event loop."""
    await asyncio.to_thread(
        send_email_sync,
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        reply_to=reply_to,
    )


def get_support_recipient_email() -> str:
    """Return configured SUPPORT_EMAIL or raise EmailDeliveryError if missing/invalid."""
    support_email = os.getenv("SUPPORT_EMAIL", "").strip()
    if not support_email or "@" not in support_email or "\r" in support_email or "\n" in support_email:
        raise EmailDeliveryError(
            "Support destination is not configured. Please set SUPPORT_EMAIL on the server before accepting support tickets."
        )
    return support_email


async def send_support_email_async(
    *,
    sender_name: str,
    sender_email: str,
    category: str,
    subject: str,
    message_body: str,
    user_role: Optional[str] = None,
    college_id: Optional[str] = None,
) -> None:
    """Deliver a validated support request to SUPPORT_EMAIL with Reply-To set to the submitter."""
    support_recipient = get_support_recipient_email()
    details: list[tuple[str, str]] = [
        ("Submitted By", sender_name),
        ("Reply-To Email", sender_email),
        ("Category", category),
    ]
    if user_role:
        details.append(("Signed-In Role", user_role.upper()))
    if college_id:
        details.append(("College ID", str(college_id)))

    email_subject, text_body, html_body = build_status_notification_email(
        subject=f"[CampusOS Support · {category}] {subject}",
        heading="New Support Request Received",
        badge_label="Support Desk",
        recipient_name="CampusOS Support Team",
        body_paragraphs=[
            f"A support request was submitted via the CampusOS Help & Policies page (Subject: {subject}).",
            message_body,
        ],
        details=details,
        accent_color="#3b82f6",
    )

    await send_email_async(
        to_email=support_recipient,
        subject=email_subject,
        text_body=text_body,
        html_body=html_body,
        reply_to=sender_email,
    )


def send_otp_email_sync(
    *,
    to_email: str,
    otp_code: str,
    purpose_title: str,
    purpose_description: str,
    expiry_minutes: int = 5,
    recipient_name: Optional[str] = None,
    context_label: Optional[str] = None,
    extra_warning: Optional[str] = None,
) -> None:
    """Render and send a CampusOS OTP email synchronously."""
    subject, text_body, html_body = build_otp_email_content(
        otp_code=otp_code,
        purpose_title=purpose_title,
        purpose_description=purpose_description,
        expiry_minutes=expiry_minutes,
        recipient_name=recipient_name,
        context_label=context_label,
        extra_warning=extra_warning,
    )
    send_email_sync(to_email=to_email, subject=subject, text_body=text_body, html_body=html_body)


async def send_otp_email_async(
    *,
    to_email: str,
    otp_code: str,
    purpose_title: str,
    purpose_description: str,
    expiry_minutes: int = 5,
    recipient_name: Optional[str] = None,
    context_label: Optional[str] = None,
    extra_warning: Optional[str] = None,
) -> None:
    """Render and send a CampusOS OTP email asynchronously."""
    await asyncio.to_thread(
        send_otp_email_sync,
        to_email=to_email,
        otp_code=otp_code,
        purpose_title=purpose_title,
        purpose_description=purpose_description,
        expiry_minutes=expiry_minutes,
        recipient_name=recipient_name,
        context_label=context_label,
        extra_warning=extra_warning,
    )


def build_status_notification_email(
    *,
    subject: str,
    heading: str,
    badge_label: str,
    body_paragraphs: list[str],
    recipient_name: Optional[str] = None,
    details: Optional[list[tuple[str, str]]] = None,
    accent_color: str = "#3867f4",
) -> tuple[str, str, str]:
    """Build multipart plain-text + responsive HTML email for approval, rejection, and security notifications."""
    greeting = recipient_name.strip() if recipient_name and recipient_name.strip() else "User"
    safe_greeting = html.escape(greeting)
    safe_heading = html.escape(heading)
    safe_badge = html.escape(badge_label)
    safe_accent = html.escape(accent_color)

    text_lines = [
        f"CampusOS — {heading}",
        "=" * 40,
        f"Hello {greeting},",
        "",
        *body_paragraphs,
    ]
    if details:
        text_lines.append("")
        for label, value in details:
            text_lines.append(f"{label}: {value}")
    text_lines.extend(["", "— CampusOS"])
    text_body = "\n".join(text_lines)

    paragraphs_html = "".join(
        f'<p style="margin:0 0 14px 0;font-size:14px;line-height:1.6;color:#334155;">{html.escape(p)}</p>'
        for p in body_paragraphs
    )
    details_html = ""
    if details:
        rows_html = "".join(
            f'<tr><td style="padding:7px 10px;border-bottom:1px solid #e2e8f0;font-size:12px;color:#64748b;font-weight:700;">{html.escape(k)}</td>'
            f'<td style="padding:7px 10px;border-bottom:1px solid #e2e8f0;font-size:13px;color:#0f172a;font-weight:700;text-align:right;">{html.escape(str(v))}</td></tr>'
            for k, v in details
        )
        details_html = (
            '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
            'style="margin:16px 0;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;border-collapse:collapse;">'
            f"{rows_html}</table>"
        )

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f4f6fb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:24px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:16px;border:1px solid #e2e8f0;overflow:hidden;box-shadow:0 10px 30px rgba(15,23,42,0.06);">
        <tr>
          <td style="background:linear-gradient(120deg,#17203d,#284592,{safe_accent});padding:22px 26px;color:#ffffff;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td><span style="font-size:18px;font-weight:800;">CampusOS</span></td>
                <td align="right" style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:#dbeafe;">{safe_badge}</td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:26px;">
            <h1 style="margin:0 0 12px 0;font-size:20px;color:#0f172a;">{safe_heading}</h1>
            <p style="margin:0 0 14px 0;font-size:14px;color:#334155;">Hello {safe_greeting},</p>
            {paragraphs_html}
            {details_html}
          </td>
        </tr>
        <tr>
          <td style="padding:14px 26px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;">
            CampusOS Security &amp; Academic Administration
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text_body, html_body


def send_status_notification_sync(
    *,
    to_email: str,
    subject: str,
    heading: str,
    badge_label: str,
    body_paragraphs: list[str],
    recipient_name: Optional[str] = None,
    details: Optional[list[tuple[str, str]]] = None,
    accent_color: str = "#3867f4",
) -> None:
    """Deliver a CampusOS status notification email synchronously."""
    subj, text_body, html_body = build_status_notification_email(
        subject=subject,
        heading=heading,
        badge_label=badge_label,
        body_paragraphs=body_paragraphs,
        recipient_name=recipient_name,
        details=details,
        accent_color=accent_color,
    )
    send_email_sync(to_email=to_email, subject=subj, text_body=text_body, html_body=html_body)
