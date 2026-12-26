"""Outbound email.

SMTP is optional (see src.core.config.Settings). If unconfigured, send_email raises
EmailNotConfigured and callers are expected to degrade gracefully -- neither account
creation nor the leadership digest may fail because email sending isn't set up.
"""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

from src.core.config import settings


def _from_domain(smtp_from: str | None) -> str | None:
    if not smtp_from:
        return None
    _, addr = parseaddr(smtp_from)
    if "@" not in addr:
        return None
    domain = addr.rsplit("@", 1)[1].strip()
    return domain or None


class EmailNotConfigured(RuntimeError):
    """Raised when SMTP isn't configured. Mirrors GitHubOAuthNotConfigured
    (src.services.github_oauth) -- callers decide how to degrade."""


def is_configured() -> bool:
    return bool(settings.smtp_host and settings.smtp_from)


def send_email(to_email: str, subject: str, text_body: str, html_body: str | None = None) -> None:
    """Send one plain-text (optionally multipart-with-HTML) message. Raises
    EmailNotConfigured if SMTP isn't set up."""
    if not is_configured():
        raise EmailNotConfigured("SMTP_HOST and SMTP_FROM must be set to send email")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.smtp_from
    message["To"] = to_email
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = make_msgid(domain=_from_domain(settings.smtp_from))
    message.set_content(text_body)
    if html_body is not None:
        message.add_alternative(html_body, subtype="html")

    # Verify the server cert + hostname on the TLS handshake -- without a context, smtplib skips
    # validation and an intercepted connection could capture credentials.
    if settings.smtp_security == "ssl":
        connection = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=10, context=ssl.create_default_context()
        )
    else:
        connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
    with connection as smtp:
        if settings.smtp_security == "starttls":
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user and settings.smtp_password:
            smtp.login(settings.smtp_user, settings.smtp_password.get_secret_value())
        smtp.send_message(message)


def send_verification_email(to_email: str, verify_url: str) -> None:
    send_email(
        to_email,
        "Verify your Clevis email address",
        (
            "Welcome to Clevis!\n\n"
            "Verify your email address to accept organization invitations:\n"
            f"{verify_url}\n\n"
            "If you didn't create this account, you can ignore this email."
        ),
    )


def send_invitation_email(to_email: str, org_login: str, inviter: str, invite_link: str, expires_in_days: int = 7) -> None:
    send_email(
        to_email,
        f"{inviter} invited you to {org_login} on Clevis",
        (
            f"{inviter} invited you to join {org_login} on Clevis.\n\n"
            "Accept the invitation (sign in with this email address):\n"
            f"{invite_link}\n\n"
            f"The link expires in {expires_in_days} day{'s' if expires_in_days != 1 else ''}. If you weren't expecting this, you can ignore this email."
        ),
    )


def send_invitation_reminder_email(to_email: str, org_login: str, invite_link: str) -> None:
    send_email(
        to_email,
        f"Your invitation to {org_login} on Clevis expires soon",
        (
            f"Your invitation to join {org_login} on Clevis expires in less than a day.\n\n"
            "Accept it now (sign in with this email address):\n"
            f"{invite_link}\n\n"
            "If you no longer want it, you can ignore this email. Ask an admin of the organization for a new link "
            "once it has expired."
        ),
    )


def send_password_reset_email(to_email: str, reset_url: str) -> None:
    send_email(
        to_email,
        "Reset your Clevis password",
        (
            "Someone asked to reset the password for your Clevis account.\n\n"
            "Choose a new password (the link expires in 1 hour and works once):\n"
            f"{reset_url}\n\n"
            "If you didn't ask for this, you can ignore this email; your password hasn't changed."
        ),
    )


def send_password_setup_email(to_email: str, setup_url: str) -> None:
    send_email(
        to_email,
        "Set a password for your Clevis account",
        (
            "Someone signed in to your Clevis account asked to add a password, so you can sign in without GitHub.\n\n"
            "Choose a password (the link expires in 1 hour and works once):\n"
            f"{setup_url}\n\n"
            "If you didn't ask for this, you can ignore this email; nothing changes."
        ),
    )


def send_email_change_email(to_email: str, confirm_url: str, account_email: str) -> None:
    send_email(
        to_email,
        "Confirm your new Clevis email address",
        (
            f"The Clevis account {account_email} asked to use this address.\n"
            "If that account isn't yours, ignore this email and don't open the link.\n\n"
            "Confirm it (the link expires in 1 hour and works once):\n"
            f"{confirm_url}\n\n"
            "If you didn't ask for this, ignore this email; nothing changes."
        ),
    )


def send_email_changed_notice(old_email: str, new_email: str) -> None:
    send_email(
        old_email,
        "Your Clevis email address was changed",
        (
            f"The email address of your Clevis account was changed from this address to {new_email}.\n\n"
            "You have been signed out everywhere. If you made this change, nothing more is needed.\n"
            "If you did not, someone else has your password and a mailbox of their own: contact your "
            "workspace administrator right away."
        ),
    )
