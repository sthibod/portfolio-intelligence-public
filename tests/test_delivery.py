"""Tests for delivery.py SMTP hardening: timeout, retry, refused-recipient handling."""

import smtplib
from unittest.mock import MagicMock, patch

import pytest

import delivery


def _stub_pdf(monkeypatch):
    """Avoid weasyprint in send_memos by stubbing markdown_to_pdf."""
    monkeypatch.setattr(delivery, "markdown_to_pdf", lambda _md: b"%PDF-stub")


def _mock_smtp_server(sendmail_return=None, sendmail_side_effect=None):
    server = MagicMock()
    server.__enter__.return_value = server
    server.__exit__.return_value = False
    if sendmail_side_effect is not None:
        server.sendmail.side_effect = sendmail_side_effect
    else:
        server.sendmail.return_value = sendmail_return if sendmail_return is not None else {}
    return server


def test_smtp_timeout_is_passed(monkeypatch):
    _stub_pdf(monkeypatch)
    server = _mock_smtp_server(sendmail_return={})

    with patch("smtplib.SMTP", return_value=server) as smtp_ctor:
        delivery.send_memos(
            exec_summary="exec",
            team_memo="team",
            smtp_password="pw",
            from_email="from@example.com",
            recipients=["to@example.com"],
        )

    _, kwargs = smtp_ctor.call_args
    assert kwargs.get("timeout") == delivery.SMTP_TIMEOUT
    assert kwargs["timeout"] > 0


def test_refused_recipients_raises(monkeypatch):
    _stub_pdf(monkeypatch)
    server = _mock_smtp_server(
        sendmail_return={"bad@example.com": (550, b"No such user")}
    )

    with patch("smtplib.SMTP", return_value=server):
        with pytest.raises(RuntimeError, match="refused"):
            delivery.send_memos(
                exec_summary="exec",
                team_memo="team",
                smtp_password="pw",
                from_email="from@example.com",
                recipients=["good@example.com", "bad@example.com"],
            )


def test_transient_4xx_is_retried(monkeypatch):
    _stub_pdf(monkeypatch)
    monkeypatch.setattr(delivery.time, "sleep", lambda *_a, **_kw: None)

    calls = {"n": 0}

    def sendmail_side_effect(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise smtplib.SMTPResponseException(421, "Service temporarily unavailable")
        return {}

    server = _mock_smtp_server(sendmail_side_effect=sendmail_side_effect)

    with patch("smtplib.SMTP", return_value=server) as smtp_ctor:
        delivery.send_memos(
            exec_summary="exec",
            team_memo="team",
            smtp_password="pw",
            from_email="from@example.com",
            recipients=["to@example.com"],
        )

    assert calls["n"] == 2
    assert smtp_ctor.call_count == 2


def test_5xx_is_not_retried(monkeypatch):
    _stub_pdf(monkeypatch)
    monkeypatch.setattr(delivery.time, "sleep", lambda *_a, **_kw: None)

    server = _mock_smtp_server(
        sendmail_side_effect=smtplib.SMTPResponseException(535, "Auth failed")
    )

    with patch("smtplib.SMTP", return_value=server) as smtp_ctor:
        with pytest.raises(smtplib.SMTPResponseException):
            delivery.send_memos(
                exec_summary="exec",
                team_memo="team",
                smtp_password="pw",
                from_email="from@example.com",
                recipients=["to@example.com"],
            )

    assert smtp_ctor.call_count == 1
