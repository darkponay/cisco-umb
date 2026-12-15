"""Builds the email that stands in for a voicemail."""

from __future__ import annotations

import datetime
import email.message
import email.policy
import email.utils
import re
from dataclasses import dataclass, field

from ciscoumb.bridge.cuc import CucMessage, CucUser

KEYWORD = "$voicemail"

TEXT = {
    "fr": {
        "subject": "Message vocal de {caller}",
        "unknown": "appelant inconnu",
        "body": "Message vocal de {caller}, durée {duration}.",
        "secure": (
            "Ce message vocal de {caller} est sécurisé et reste sur Unity Connection.\n"
            "Appelez votre messagerie pour l'écouter."
        ),
        "private": (
            "Ce message vocal de {caller} est privé et reste sur Unity Connection.\n"
            "Appelez votre messagerie pour l'écouter."
        ),
        "reply": (
            "\nPour répondre par message vocal, répondez à cet email "
            "avec un fichier WAV en pièce jointe."
        ),
    },
    "en": {
        "subject": "Voice message from {caller}",
        "unknown": "unknown caller",
        "body": "Voice message from {caller}, duration {duration}.",
        "secure": (
            "This voice message from {caller} is secure and stays on Unity Connection.\n"
            "Call your voicemail to listen to it."
        ),
        "private": (
            "This voice message from {caller} is private and stays on Unity Connection.\n"
            "Call your voicemail to listen to it."
        ),
        "reply": "\nTo reply by voice message, reply to this email with a WAV file attached.",
    },
}


@dataclass
class Rendered:
    raw: bytes
    received_at: str
    keywords: list = field(default_factory=list)


def caller_label(message: CucMessage, language: str) -> str:
    name, number = message.caller_name.strip(), message.caller_number.strip()
    if name and number and name != number:
        return f"{name} ({number})"
    return name or number or TEXT[language]["unknown"]


def format_duration(milliseconds: int) -> str:
    seconds = round(milliseconds / 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _arrival(message: CucMessage) -> datetime.datetime:
    if message.arrival_ms > 0:
        return datetime.datetime.fromtimestamp(
            message.arrival_ms / 1000, datetime.timezone.utc
        )
    return datetime.datetime.now(datetime.timezone.utc)


def _safe_header(value: str) -> str:
    """One clean line. Callers control this text, so nothing in it may act as
    a line break or an RFC 2047 encoded word, which a parser would decode."""
    return re.sub(r"[\s\x00-\x1f\x7f]+", " ", value).replace("=?", "= ?").strip()


def has_decoy(message: CucMessage, decoy_private: bool) -> bool:
    return message.secure or (message.private and decoy_private)


def render(
    message: CucMessage,
    user: CucUser,
    recipient: str,
    voicemail_address: str,
    language: str,
    audio: list,
    transcript: str = "",
    decoy_private: bool = True,
) -> Rendered:
    """`audio` is a list of (filename, bytes). It is ignored for a decoy."""
    text = TEXT[language]
    caller = _safe_header(caller_label(message, language))
    local, _, domain = voicemail_address.partition("@")
    arrival = _arrival(message)

    mail = email.message.EmailMessage(policy=email.policy.SMTP)
    mail["From"] = email.utils.formataddr((caller, voicemail_address))
    mail["To"] = email.utils.formataddr((_safe_header(user.display_name), recipient))
    mail["Subject"] = _safe_header(message.subject) or text["subject"].format(caller=caller)
    mail["Date"] = email.utils.format_datetime(arrival)
    mail["Message-ID"] = f"<cuc-{message.key}@{domain}>"
    mail["X-CUC-Message-Id"] = message.key
    if message.urgent:
        mail["Importance"] = "high"
        mail["X-Priority"] = "1"
    # The sender's own extension when known: CallerId is the phone they used.
    number = message.sender_extension.strip() or message.caller_number.strip()
    can_reply = message.from_user and re.fullmatch(r"[0-9]+", number) is not None
    if can_reply:
        mail["Reply-To"] = f"{local}+{number}@{domain}"

    if message.secure:
        body = text["secure"].format(caller=caller)
    elif has_decoy(message, decoy_private):
        body = text["private"].format(caller=caller)
    else:
        body = text["body"].format(
            caller=caller, duration=format_duration(message.duration_ms)
        )
        if transcript:
            body += f"\n\n{transcript.strip()}"
        if can_reply:
            body += text["reply"]
    mail.set_content(body + "\n")

    if not has_decoy(message, decoy_private):
        for filename, data in audio:
            mail.add_attachment(
                data, maintype="audio", subtype="wav", filename=filename
            )

    received_at = arrival.strftime("%Y-%m-%dT%H:%M:%SZ")
    return Rendered(mail.as_bytes(), received_at, [KEYWORD])
