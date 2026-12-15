"""Email to voicemail, through a Stalwart MTA hook.

A user mails voicemail+<extension>@domain with a WAV attached, or replies to a
voicemail, and the audio is sent through CUMI as a voice message from that user.

Three things found by testing against Stalwart v1.0.1 shape this code:
- The envelope loses the +extension, so it is read from the To and Cc headers.
- The `discard` action makes a JMAP submission report a failure to the sender,
  so a handled message is dropped with `deleteRecipient` instead.
- `reject` reaches the sender as a readable error, so problems are reported that way.
"""

from __future__ import annotations

import email.parser
import email.policy
import email.utils
import io
import logging
import re
import threading
import time

from ciscoumb.bridge import audio
from ciscoumb.bridge.config import Config
from ciscoumb.bridge.cuc import CucClient, CucUser
from ciscoumb.bridge.httpc import HttpError

log = logging.getLogger(__name__)

ACCEPT = {"action": "accept"}
WAV_TYPES = ("audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave")
MAX_MINUTES = 10
MAX_WAV_BYTES = 30 * 1024 * 1024
# Stalwart gives up after the hook's timeout, set to 120 s by stalwart_setup.py. A
# send can start at the end of this budget, and its connect, write and read can each
# take one 30 s socket timeout, so 25 + 90 fits.
SEND_BUDGET_SECONDS = 25

# Conversion is pure Python and CPU heavy, so messages take turns.
_conversion = threading.Lock()


class HookFailure(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status
        self.text = text


def _reject(status: int, text: str) -> dict:
    return {"action": "reject", "response": {"status": status, "message": text}}


def _targets(headers: list, config: Config) -> list:
    pattern = re.compile(
        rf"^{re.escape(config.voicemail_local)}\+(\d+)@{re.escape(config.voicemail_domain)}$"
    )
    found = []
    values = [value for name, value in headers if name.lower() in ("to", "cc")]
    for _, address in email.utils.getaddresses(values):
        match = pattern.match(address.strip().lower())
        if match and match.group(1) not in found:
            found.append(match.group(1))
    return found


def _rebuild(message: dict) -> bytes:
    lines = [f"{name}:{value.rstrip()}" for name, value in message.get("headers", [])]
    head = "\r\n".join(lines)
    return f"{head}\r\n\r\n{message.get('contents', '')}".encode("utf-8", "surrogateescape")


def find_wav(message: dict) -> bytes | None:
    # From a binary stream: parsing bytes directly would copy the whole message as text.
    parser = email.parser.BytesParser(policy=email.policy.default)
    parsed = parser.parse(io.BytesIO(_rebuild(message)))
    for part in parsed.walk():
        if part.is_multipart():
            continue
        filename = (part.get_filename() or "").lower()
        if part.get_content_type() in WAV_TYPES or filename.endswith(".wav"):
            return part.get_payload(decode=True)
    return None


def _subject(headers: list) -> str:
    for name, value in headers:
        if name.lower() == "subject":
            return re.sub(r"\s+", " ", str(email.policy.default.header_factory("subject", value))).strip()
    return ""


class MtaHook:
    def __init__(self, config: Config, cuc: CucClient):
        self.config = config
        self.cuc = cuc

    def _one_user(self, query: str) -> CucUser | None:
        users = self.cuc.find_users(query)
        return users[0] if len(users) == 1 else None

    def _sender(self, login: str) -> CucUser:
        """The Unity Connection user behind a login, or a refusal.

        A candidate only counts if it maps back to exactly this login. Matching
        on the alias alone would let alice@other.domain send as the user alice.
        """
        login = login.lower()
        mapped = [
            alias for alias, address in (self.config.user_map or {}).items() if address == login
        ]
        queries = [f"(alias is {alias})" for alias in mapped]
        queries += [f"(emailaddress is {login})", f"(alias is {login.partition('@')[0]})"]
        for query in queries:
            user = self._one_user(query)
            if user and self.config.address_for(user.alias, user.email) == login:
                return user
        raise HookFailure(550, "No Unity Connection user matches your address")

    def _convert(self, message: dict, deadline: float) -> bytes:
        data = find_wav(message)
        if data is None:
            raise HookFailure(550, "Attach a WAV file to send a voice message")
        if len(data) > MAX_WAV_BYTES:
            raise HookFailure(550, f"The WAV file is over {MAX_WAV_BYTES >> 20} MB")
        try:
            # From the header, before decoding: a small file can claim a huge length.
            if audio.duration_seconds(data) > MAX_MINUTES * 60:
                raise HookFailure(550, f"Voice messages are limited to {MAX_MINUTES} minutes")
            if not _conversion.acquire(timeout=max(deadline - time.monotonic(), 0)):
                raise TimeoutError("hook time budget used up")
            try:
                return audio.to_mulaw_8k(data)
            finally:
                _conversion.release()
        except audio.AudioError as err:
            raise HookFailure(550, f"This WAV file cannot be used: {err}") from err

    def _deliver(self, payload: dict, targets: list) -> None:
        deadline = time.monotonic() + SEND_BUDGET_SECONDS
        login = ((payload.get("context") or {}).get("sasl") or {}).get("login") or ""
        message = payload.get("message") or {}
        sender = self._sender(login)
        # Every recipient is checked first, so a typo cannot leave a partial delivery.
        recipients = []
        for extension in targets:
            recipient = self._one_user(f"(DtmfAccessId is {extension})")
            if recipient is None:
                raise HookFailure(550, f"No Unity Connection user has extension {extension}")
            recipients.append((extension, recipient))
        wav = self._convert(message, deadline)
        subject = _subject(message.get("headers", []))
        sent = []
        for extension, recipient in recipients:
            try:
                if time.monotonic() > deadline:
                    raise TimeoutError("hook time budget used up")
                self.cuc.send_voice_message(sender.object_id, recipient.object_id, subject, wav)
            except (HttpError, TimeoutError) as err:
                if not sent:
                    raise
                # Permanent, because a retry would send the others a second copy.
                log.error("voice message failed: %s", err)
                raise HookFailure(
                    550, f"Sent to {', '.join(sent)} but not to {extension}"
                ) from err
            sent.append(extension)
            log.info("voice message sent from %s to %s", sender.alias, recipient.alias)

    def handle(self, payload: dict) -> dict:
        envelope = payload.get("envelope") or {}
        message = payload.get("message") or {}
        service = self.config.voicemail_address
        recipients = [item.get("address", "").lower() for item in envelope.get("to", [])]
        if service not in recipients or not message:
            return ACCEPT
        if not ((payload.get("context") or {}).get("sasl") or {}).get("login"):
            return ACCEPT
        try:
            # In here: a hostile To header can overflow the address parser.
            targets = _targets(message.get("headers", []), self.config)
            if not targets:
                return ACCEPT
            self._deliver(payload, targets)
        except HookFailure as failure:
            return _reject(failure.status, failure.text)
        except Exception as err:  # Whatever it was, the sender gets an answer.
            log.error("voice message failed: %s", err)
            return _reject(451, "Unity Connection did not accept the message, try again later")
        return {
            "action": "accept",
            "modifications": [{"type": "deleteRecipient", "value": service}],
        }
