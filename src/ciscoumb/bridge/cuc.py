"""Unity Connection client: CUPI for users, CUMI for messages.

JSON shapes follow Cisco's own samples (CiscoDevNet/unity-connection-apis-
python-samples): lists carry an "@total" count, and a single result arrives as
an object instead of a one-item list.
"""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

from ciscoumb.bridge.httpc import HttpClient, HttpError

PAGE_SIZE = 100


@dataclass(frozen=True)
class CucUser:
    object_id: str
    alias: str
    extension: str
    email: str
    display_name: str


@dataclass
class CucMessage:
    msg_id: str
    subject: str = ""
    read: bool = False
    secure: bool = False
    dispatch: bool = False
    private: bool = False
    urgent: bool = False
    sender_extension: str = ""
    caller_number: str = ""
    caller_name: str = ""
    arrival_ms: int = 0
    duration_ms: int = 0
    from_user: bool = False
    attachments: list = field(default_factory=list)

    @property
    def key(self) -> str:
        return message_key(self.msg_id)


def message_key(msg_id: str) -> str:
    """Stable identity of a message.

    Cisco describes the "0:" in front of a MsgId as an index, so it is left out
    of the identity in case it depends on the position in a listing.
    """
    return msg_id.rsplit(":", 1)[-1]


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _bool(value) -> bool:
    return value is True or str(value).lower() == "true"


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_message(item: dict) -> CucMessage:
    caller = item.get("CallerId") or {}
    sender = item.get("From") if isinstance(item.get("From"), dict) else {}
    attachments = item.get("Attachments") or {}
    return CucMessage(
        msg_id=str(item.get("MsgId", "")),
        subject=str(item.get("Subject") or ""),
        read=_bool(item.get("Read")),
        secure=_bool(item.get("Secure")),
        dispatch=_bool(item.get("Dispatch")),
        # Fails closed: only a message plainly marked Normal may leave as audio.
        private=str(item.get("Sensitivity") or "").lower() != "normal",
        urgent=str(item.get("Priority", "")).lower() == "urgent",
        sender_extension=str(sender.get("DtmfAccessId") or sender.get("DtmfAccessID") or ""),
        caller_number=str(caller.get("CallerNumber") or ""),
        caller_name=str(caller.get("CallerName") or ""),
        arrival_ms=_int(item.get("ArrivalTime")),
        duration_ms=_int(item.get("Duration")),
        from_user=_bool(item.get("FromSub")),
        attachments=[
            (str(part.get("URI", "")), str(part.get("contentType", "")))
            for part in _as_list(attachments.get("Attachment"))
            if part.get("URI")
        ],
    )


class CucClient:
    def __init__(self, base_url: str, user: str, password: str, http: HttpClient):
        self.base_url = base_url
        self.http = http
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._auth = {"Authorization": f"Basic {token}"}

    def _url(self, path: str, **query) -> str:
        suffix = f"?{urlencode(query, quote_via=quote)}" if query else ""
        return f"{self.base_url}{path}{suffix}"

    def _get_json(self, url: str) -> dict:
        headers = {**self._auth, "Accept": "application/json"}
        body = self.http.request("GET", url, headers).body
        return json.loads(body) if body.strip() else {}

    def _pages(
        self, path: str, item: str, names=("pagenumber", "rowsperpage"), **query
    ) -> list:
        """All pages of a listing. CUPI and CUMI spell the paging arguments differently."""
        results = []
        page = 1
        short = False
        while True:
            paging = {names[0]: page, names[1]: PAGE_SIZE}
            data = self._get_json(self._url(path, **paging, **query))
            items = _as_list(data.get(item))
            results.extend(items)
            total = _int(data.get("@total"))
            if len(items) < PAGE_SIZE and len(results) >= total:
                return results
            # A short page below the total proves nothing: the total can count
            # message types the filter hides, or the server sent fewer rows than
            # asked. Only an empty next page tells them apart.
            if not items and (short or not results):
                return results
            # Stopping here would pass off part of a list as all of it, and the
            # messages left out would look deleted.
            if not items or not total:
                raise HttpError(0, "GET", path, reason="listing ended early")
            if len(results) >= total:
                return results
            short = len(items) < PAGE_SIZE
            page += 1

    def _user(self, item: dict) -> CucUser:
        email = str(item.get("EmailAddress") or "")
        object_id = str(item.get("ObjectId", ""))
        if not email and object_id:
            detail = self._get_json(self._url(f"/vmrest/users/{quote(object_id)}"))
            email = str(detail.get("EmailAddress") or "")
        return CucUser(
            object_id=object_id,
            alias=str(item.get("Alias", "")),
            extension=str(item.get("DtmfAccessId") or ""),
            email=email.lower(),
            display_name=str(item.get("DisplayName") or ""),
        )

    def list_users(self, aliases: tuple = ()) -> list[CucUser]:
        """All users, or only the given aliases, which saves one lookup per user."""
        items = self._pages("/vmrest/users", "User", names=("pageNumber", "rowsPerPage"))
        return [
            self._user(item)
            for item in items
            if not aliases or str(item.get("Alias", "")).lower() in aliases
        ]

    def find_users(self, query: str) -> list[CucUser]:
        data = self._get_json(self._url("/vmrest/users", query=query))
        return [self._user(item) for item in _as_list(data.get("User"))]

    def list_inbox(self, user_id: str) -> list[CucMessage]:
        """Every voice message in the inbox. Raises rather than return a partial list."""
        items = self._pages(
            "/vmrest/mailbox/folders/inbox/messages",
            "Message",
            userobjectid=user_id,
            type="voice",
        )
        return [parse_message(item) for item in items]

    def list_deleted(self, user_id: str) -> list[CucMessage]:
        """Everything in Deleted Items. This folder takes no type filter."""
        items = self._pages(
            "/vmrest/mailbox/folders/deleted/messages", "Message", userobjectid=user_id
        )
        return [parse_message(item) for item in items]

    def get_message(self, user_id: str, msg_id: str) -> CucMessage:
        return parse_message(
            self._get_json(
                self._url(f"/vmrest/messages/{quote(msg_id, safe=':')}", userobjectid=user_id)
            )
        )

    def fetch_attachment(self, user_id: str, uri: str) -> bytes:
        url = self._url(uri, userobjectid=user_id)
        return self.http.request("GET", url, self._auth).body

    def set_read(self, user_id: str, msg_id: str, read: bool) -> bool:
        """False when the message no longer exists on Unity Connection."""
        body = f"<Message><Read>{str(read).lower()}</Read></Message>".encode()
        headers = {**self._auth, "Content-Type": "application/xml"}
        url = self._url(f"/vmrest/messages/{quote(msg_id, safe=':')}", userobjectid=user_id)
        try:
            self.http.request("PUT", url, headers, body)
        except HttpError as err:
            if err.status == 404:
                return False
            raise
        return True

    def delete_message(self, user_id: str, msg_id: str) -> bool:
        """Soft delete, into Deleted Items. False when already gone."""
        url = self._url(
            f"/vmrest/messages/{quote(msg_id, safe=':')}",
            userobjectid=user_id,
            harddelete="false",
        )
        try:
            self.http.request("DELETE", url, self._auth)
        except HttpError as err:
            if err.status == 404:
                return False
            raise
        return True

    def undelete_message(self, user_id: str, msg_id: str) -> bool:
        """Back from Deleted Items to the inbox. False when refused for this message.

        Not in Cisco's guide, which names only accept and reject for this call.
        Found by testing on version 15: it answered 202 for an unread message, which
        kept its MsgId and stayed unread.
        """
        url = self._url(
            f"/vmrest/messages/{quote(msg_id, safe=':')}",
            method="undelete",
            userobjectid=user_id,
        )
        headers = {**self._auth, "Content-Type": "application/xml"}
        try:
            self.http.request("POST", url, headers, b"")
        except HttpError as err:
            if err.status in (400, 404, 410):
                return False
            raise
        return True

    def send_voice_message(
        self, sender_id: str, recipient_id: str, subject: str, wav: bytes
    ) -> None:
        message = json.dumps(
            {
                "Subject": subject,
                "Priority": "Normal",
                "Sensitivity": "Normal",
                "ReadReceiptRequested": False,
            }
        )
        recipients = json.dumps(
            {"Recipient": [{"Type": "TO", "Address": {"UserGuid": recipient_id}}]}
        )
        boundary = uuid.uuid4().hex
        # CUMI rejects the Content-Disposition part headers most libraries add,
        # so the body is assembled by hand, as in Cisco's sample.
        body = b"".join(
            (
                f"--{boundary}\r\nContent-Type: application/json\r\n\r\n".encode(),
                message.encode(),
                f"\r\n--{boundary}\r\nContent-Type: application/json\r\n\r\n".encode(),
                recipients.encode(),
                f"\r\n--{boundary}\r\nContent-Type: audio/wav\r\n\r\n".encode(),
                wav,
                f"\r\n--{boundary}--\r\n".encode(),
            )
        )
        headers = {
            **self._auth,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        self.http.request(
            "POST", self._url("/vmrest/messages", userobjectid=sender_id), headers, body
        )

    def soap(self, path: str, envelope: str) -> bytes:
        headers = {**self._auth, "Content-Type": "text/xml", "SOAPAction": '""'}
        return self.http.request(
            "POST", self._url(path), headers, envelope.encode()
        ).body
