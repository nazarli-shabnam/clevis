"""Tests for src.services.email."""

import ssl
from email.utils import parsedate_to_datetime
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from src.core.config import settings
from src.services.email import EmailNotConfigured, _from_domain, is_configured, send_email, send_email_changed_notice, send_verification_email


def test_is_configured_reflects_smtp_settings(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    assert is_configured() is False
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    assert is_configured() is True


def test_send_email_attaches_html_alternative(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)

    mock_smtp = MagicMock()
    mock_smtp.__enter__ = MagicMock(return_value=mock_smtp)
    mock_smtp.__exit__ = MagicMock(return_value=False)
    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp):
        send_email("ceo@example.com", "Digest", "plain body", html_body="<p>rich</p>")

    sent = mock_smtp.send_message.call_args[0][0]
    assert sent["Subject"] == "Digest"
    assert sent.is_multipart()
    assert {p.get_content_type() for p in sent.iter_parts()} == {"text/plain", "text/html"}


def test_send_email_raises_when_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", None)
    with pytest.raises(EmailNotConfigured):
        send_email("x@example.com", "s", "b")


def test_raises_not_configured_when_smtp_host_unset(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    with pytest.raises(EmailNotConfigured):
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=x")


def test_raises_not_configured_when_smtp_from_unset(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", None)
    with pytest.raises(EmailNotConfigured):
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=x")


def test_sends_via_smtp_with_starttls_and_login(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 587)
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    monkeypatch.setattr(settings, "smtp_user", "smtp-user")
    monkeypatch.setattr(settings, "smtp_password", SecretStr("smtp-pass"))

    mock_smtp = MagicMock()
    mock_smtp.__enter__ = MagicMock(return_value=mock_smtp)
    mock_smtp.__exit__ = MagicMock(return_value=False)

    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp) as mock_cls:
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=abc")

    mock_cls.assert_called_once_with("smtp.example.com", 587, timeout=10)
    mock_smtp.starttls.assert_called_once()
    # STARTTLS must be given a verifying SSL context (cert + hostname checks).
    tls_context = mock_smtp.starttls.call_args.kwargs.get("context")
    assert isinstance(tls_context, ssl.SSLContext)
    assert tls_context.verify_mode == ssl.CERT_REQUIRED
    assert tls_context.check_hostname is True
    mock_smtp.login.assert_called_once_with("smtp-user", "smtp-pass")
    mock_smtp.send_message.assert_called_once()
    sent_message = mock_smtp.send_message.call_args[0][0]
    assert sent_message["To"] == "user@example.com"
    assert sent_message["From"] == "clevis@example.com"
    assert "verify-email?token=abc" in sent_message.get_content()


def test_sends_without_login_when_no_smtp_credentials(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)

    mock_smtp = MagicMock()
    mock_smtp.__enter__ = MagicMock(return_value=mock_smtp)
    mock_smtp.__exit__ = MagicMock(return_value=False)

    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp):
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=abc")

    mock_smtp.login.assert_not_called()
    mock_smtp.send_message.assert_called_once()


def _fake_smtp():
    mock_smtp = MagicMock()
    mock_smtp.__enter__ = MagicMock(return_value=mock_smtp)
    mock_smtp.__exit__ = MagicMock(return_value=False)
    return mock_smtp


def _configure(monkeypatch, security, port):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", port)
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)
    monkeypatch.setattr(settings, "smtp_security", security)


def test_ssl_security_uses_implicit_tls_with_a_verifying_context(monkeypatch):
    _configure(monkeypatch, "ssl", 465)
    mock_smtp = _fake_smtp()

    with patch("src.services.email.smtplib.SMTP_SSL", return_value=mock_smtp) as mock_cls, patch(
        "src.services.email.smtplib.SMTP"
    ) as plain:
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=abc")

    plain.assert_not_called()
    assert mock_cls.call_args.args == ("smtp.example.com", 465)
    context = mock_cls.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    mock_smtp.starttls.assert_not_called()  # already encrypted
    mock_smtp.send_message.assert_called_once()


def test_none_security_sends_over_plain_smtp_without_starttls(monkeypatch):
    _configure(monkeypatch, "none", 1025)
    mock_smtp = _fake_smtp()

    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp) as mock_cls:
        send_verification_email("user@example.com", "https://app.example.com/verify-email?token=abc")

    mock_cls.assert_called_once_with("smtp.example.com", 1025, timeout=10)
    mock_smtp.starttls.assert_not_called()
    mock_smtp.send_message.assert_called_once()


def test_the_email_changed_notice_goes_to_the_old_address_and_names_the_new_one():
    with patch("src.services.email.send_email") as send:
        send_email_changed_notice("old@example.com", "new@example.com")
    to, _subject, body = send.call_args.args
    assert to == "old@example.com" and "new@example.com" in body


@pytest.mark.parametrize(
    ("smtp_from", "expected_domain"),
    [
        ("clevis@acme.test", "@acme.test>"),
        ("Clevis Alerts <alerts@sub.acme.test>", "@sub.acme.test>"),
    ],
)
def test_send_email_sets_date_and_unique_message_id_with_from_domain(monkeypatch, smtp_from, expected_domain):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 1025)
    monkeypatch.setattr(settings, "smtp_security", "none")
    monkeypatch.setattr(settings, "smtp_from", smtp_from)
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)

    mock_smtp = _fake_smtp()
    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp):
        send_email("u1@acme.test", "First", "body 1")
        send_email("u2@acme.test", "Second", "body 2")

    assert mock_smtp.send_message.call_count == 2
    first_msg = mock_smtp.send_message.call_args_list[0].args[0]
    second_msg = mock_smtp.send_message.call_args_list[1].args[0]

    for msg in (first_msg, second_msg):
        assert len(msg.get_all("Date", [])) == 1
        assert len(msg.get_all("Message-ID", [])) == 1
        parsed_date = parsedate_to_datetime(msg["Date"])
        assert parsed_date.tzinfo is not None
        assert msg["Message-ID"].startswith("<") and msg["Message-ID"].endswith(expected_domain)

    assert first_msg["Message-ID"] != second_msg["Message-ID"]


@pytest.mark.parametrize(
    "smtp_from",
    [None, "", "Clevis Alerts", "alerts@"],
)
def test_from_domain_returns_none_for_missing_or_domainless_sender(smtp_from):
    assert _from_domain(smtp_from) is None


def test_send_email_falls_back_when_smtp_from_has_no_domain(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 1025)
    monkeypatch.setattr(settings, "smtp_security", "none")
    monkeypatch.setattr(settings, "smtp_from", "Clevis Alerts")
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)

    mock_smtp = _fake_smtp()
    with patch("src.services.email.smtplib.SMTP", return_value=mock_smtp):
        send_email("u@acme.test", "Fallback", "body")

    sent = mock_smtp.send_message.call_args.args[0]
    assert len(sent.get_all("Date", [])) == 1
    assert len(sent.get_all("Message-ID", [])) == 1
    assert sent["Message-ID"].startswith("<") and sent["Message-ID"].endswith(">")
