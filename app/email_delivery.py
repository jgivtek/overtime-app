from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

import psycopg

logger = logging.getLogger("coverage-worker")

EMAIL_RETRY_WINDOW = "24 hours"


def smtp_settings() -> dict | None:
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM_EMAIL", "").strip()
    if not host or not sender:
        return None
    return {
        "host": host,
        "port": int(os.environ.get("SMTP_PORT", "587") or 587),
        "username": os.environ.get("SMTP_USERNAME", "").strip(),
        "password": os.environ.get("SMTP_PASSWORD", ""),
        "sender": sender,
        "reply_to": os.environ.get("SMTP_REPLY_TO", "").strip(),
    }


def send_email(settings: dict, recipient: str, subject: str, body: str,
               reply_to: str = "") -> None:
    message = EmailMessage()
    message["From"] = settings["sender"]
    message["To"] = recipient
    message["Subject"] = subject
    if reply_to or settings["reply_to"]:
        message["Reply-To"] = reply_to or settings["reply_to"]
    message.set_content(body)
    with smtplib.SMTP(settings["host"], settings["port"], timeout=30) as smtp:
        smtp.starttls()
        if settings["username"]:
            smtp.login(settings["username"], settings["password"])
        smtp.send_message(message)


def deliver_pending_notifications(database_url: str) -> int:
    """Email unsent in-app notifications; returns the number emailed."""
    settings = smtp_settings()
    if settings is None:
        return 0
    sent = 0
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT shared_email FROM overtime.coverage_config WHERE config_id=1"
            )
            row = cursor.fetchone()
            reply_to = (row[0] if row else "") or ""
            cursor.execute(
                f"""
                SELECT n.id, n.message, u.email,
                       (SELECT r.notification_method
                        FROM overtime.requests AS r
                        WHERE r.employee_number=a.employee_number
                          AND r.notification_method IS NOT NULL
                        ORDER BY r.submitted_at DESC, r.id DESC
                        LIMIT 1) AS method
                FROM overtime.coverage_notifications AS n
                JOIN overtime.user_accounts AS a ON a.username=n.username
                LEFT JOIN overtime.users AS u ON u.employee_number=a.employee_number
                WHERE n.emailed_at IS NULL
                  AND n.created_at > CURRENT_TIMESTAMP - INTERVAL '{EMAIL_RETRY_WINDOW}'
                ORDER BY n.id
                LIMIT 50
                """
            )
            pending = cursor.fetchall()
            for notification_id, message, address, method in pending:
                address = (address or "").strip()
                if not address or method == "Text":
                    cursor.execute(
                        "UPDATE overtime.coverage_notifications "
                        "SET emailed_at=CURRENT_TIMESTAMP WHERE id=%s",
                        (notification_id,),
                    )
                    continue
                try:
                    send_email(
                        settings,
                        address,
                        "NJT Overtime: coverage update",
                        message,
                        reply_to,
                    )
                except (smtplib.SMTPException, OSError):
                    logger.exception("Could not email notification %s.", notification_id)
                    continue
                cursor.execute(
                    "UPDATE overtime.coverage_notifications "
                    "SET emailed_at=CURRENT_TIMESTAMP WHERE id=%s",
                    (notification_id,),
                )
                sent += 1
            conn.commit()
    return sent
