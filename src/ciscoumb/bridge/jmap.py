"""Stalwart client: JMAP mail, plus the registry for account lookups.

One API key holding the `impersonate` permission reaches every mailbox through
the accountId argument. Principal/query is refused by default in Stalwart, so
addresses are resolved with x:Account/query instead.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from ciscoumb.bridge.httpc import HttpClient

MAIL = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"]
REGISTRY = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]
CUC_HEADER = "header:X-CUC-Message-Id:asText"
QUERY_PAGE = 500
GET_CHUNK = 200


class JmapError(Exception):
    def __init__(self, kind: str, description: str = ""):
        super().__init__(f"{kind}: {description}" if description else kind)
        self.kind = kind


@dataclass
class EmailState:
    seen: bool
    mailbox_ids: tuple
    keywords: tuple = ()


def _email_state(email: dict) -> EmailState:
    return EmailState(
        seen="$seen" in email["keywords"],
        mailbox_ids=tuple(email["mailboxIds"]),
        keywords=tuple(email["keywords"]),
    )


@dataclass
class Changes:
    created: list
    updated: list
    destroyed: list
    new_state: str
    has_more: bool


class JmapClient:
    def __init__(self, base_url: str, api_key: str, http: HttpClient):
        self.base_url = base_url
        self.http = http
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self._session: dict | None = None

    def _ensure_session(self) -> dict:
        if self._session is None:
            url = f"{self.base_url}/jmap/session"
            body = self.http.request("GET", url, self._auth).body
            self._session = json.loads(body)
        return self._session

    def _url(self, name: str) -> str:
        # The session advertises the server's public name, which can differ from
        # the address this service was told to use, so only the path is kept.
        return f"{self.base_url}{urlsplit(self._ensure_session()[name]).path}"

    def call(self, methods: list, using: list = MAIL) -> list:
        headers = {**self._auth, "Content-Type": "application/json"}
        payload = json.dumps({"using": using, "methodCalls": methods}).encode()
        body = self.http.request("POST", self._url("apiUrl"), headers, payload).body
        responses = json.loads(body)["methodResponses"]
        for name, result, _ in responses:
            if name == "error":
                raise JmapError(result.get("type", "error"), result.get("description", ""))
        return [result for _, result, _ in responses]

    def addresses(self) -> dict:
        """Map of lower-case email address to account id."""
        found = {}
        position = 0
        while True:
            query, accounts = self.call(
                [
                    [
                        "x:Account/query",
                        {
                            "filter": {"@type": "User"},
                            "position": position,
                            "limit": QUERY_PAGE,
                        },
                        "q",
                    ],
                    [
                        "x:Account/get",
                        {
                            "#ids": {
                                "resultOf": "q",
                                "name": "x:Account/query",
                                "path": "/ids",
                            },
                            "properties": ["emailAddress"],
                        },
                        "g",
                    ],
                ],
                REGISTRY,
            )
            for account in accounts["list"]:
                address = account.get("emailAddress")
                if address:
                    found[address.lower()] = account["id"]
            if not query["ids"]:
                return found
            position += len(query["ids"])

    def mailbox_ids(self, account_id: str) -> dict:
        """Mailbox id by role, for the roles the bridge needs."""
        result = self.call(
            [
                [
                    "Mailbox/get",
                    {"accountId": account_id, "ids": None, "properties": ["role"]},
                    "m",
                ]
            ]
        )[0]
        return {box["role"]: box["id"] for box in result["list"] if box.get("role")}

    def email_state(self, account_id: str) -> str:
        result = self.call(
            [["Email/get", {"accountId": account_id, "ids": []}, "s"]]
        )[0]
        return result["state"]

    def upload(self, account_id: str, data: bytes, content_type: str) -> str:
        url = self._url("uploadUrl").replace("{accountId}", quote(account_id, safe=""))
        headers = {**self._auth, "Content-Type": content_type}
        return json.loads(self.http.request("POST", url, headers, data).body)["blobId"]

    def import_email(
        self,
        account_id: str,
        raw: bytes,
        mailbox_id: str,
        keywords: list,
        received_at: str,
    ) -> str:
        blob_id = self.upload(account_id, raw, "message/rfc822")
        result = self.call(
            [
                [
                    "Email/import",
                    {
                        "accountId": account_id,
                        "emails": {
                            "m": {
                                "blobId": blob_id,
                                "mailboxIds": {mailbox_id: True},
                                "keywords": {word: True for word in keywords},
                                "receivedAt": received_at,
                            }
                        },
                    },
                    "i",
                ]
            ]
        )[0]
        if "m" not in (result.get("created") or {}):
            failure = (result.get("notCreated") or {}).get("m") or {}
            raise JmapError(
                failure.get("type", "importFailed"), failure.get("description", "")
            )
        return result["created"]["m"]["id"]

    def _update(self, account_id: str, email_id: str, patch: dict) -> None:
        result = self.call(
            [["Email/set", {"accountId": account_id, "update": {email_id: patch}}, "u"]]
        )[0]
        failure = (result.get("notUpdated") or {}).get(email_id)
        if failure:
            raise JmapError(failure.get("type", "setError"), failure.get("description", ""))

    def set_seen(self, account_id: str, email_id: str, seen: bool) -> None:
        self._update(account_id, email_id, {"keywords/$seen": True if seen else None})

    def add_keyword(self, account_id: str, email_id: str, keyword: str) -> None:
        self._update(account_id, email_id, {f"keywords/{keyword}": True})

    def move(self, account_id: str, email_id: str, mailbox_id: str) -> None:
        self._update(account_id, email_id, {"mailboxIds": {mailbox_id: True}})

    def changes(self, account_id: str, since_state: str) -> Changes:
        result = self.call(
            [["Email/changes", {"accountId": account_id, "sinceState": since_state}, "c"]]
        )[0]
        return Changes(
            created=result["created"],
            updated=result["updated"],
            destroyed=result["destroyed"],
            new_state=result["newState"],
            has_more=result["hasMoreChanges"],
        )

    def get_states(self, account_id: str, email_ids: list) -> dict:
        """Current flags and mailboxes, by email id. Destroyed ids are left out."""
        states = {}
        for start in range(0, len(email_ids), GET_CHUNK):
            result = self.call(
                [
                    [
                        "Email/get",
                        {
                            "accountId": account_id,
                            "ids": email_ids[start : start + GET_CHUNK],
                            "properties": ["keywords", "mailboxIds"],
                        },
                        "g",
                    ]
                ]
            )[0]
            for email in result["list"]:
                states[email["id"]] = _email_state(email)
        return states

    def _search(self, account_id: str, condition: dict, properties: list):
        """Every email matching a filter, page by page. Those without the Unity
        Connection header are left out."""
        position = 0
        while True:
            query, emails = self.call(
                [
                    [
                        "Email/query",
                        {
                            "accountId": account_id,
                            "filter": condition,
                            "position": position,
                            "limit": QUERY_PAGE,
                        },
                        "q",
                    ],
                    [
                        "Email/get",
                        {
                            "accountId": account_id,
                            "#ids": {
                                "resultOf": "q",
                                "name": "Email/query",
                                "path": "/ids",
                            },
                            "properties": [CUC_HEADER, *properties],
                        },
                        "g",
                    ],
                ]
            )
            for email in emails["list"]:
                key = (email.get(CUC_HEADER) or "").strip()
                if key:
                    yield key, email
            if not query["ids"]:
                return
            position += len(query["ids"])

    def find_tagged(self, account_id: str, keyword: str) -> dict:
        """Emails carrying a keyword, as a map of Unity Connection key to email id."""
        return {
            key: email["id"]
            for key, email in self._search(account_id, {"hasKeyword": keyword}, [])
        }

    def find_from(self, account_id: str, sender: str) -> dict:
        """Emails from a sender, as a map of Unity Connection key to {email id: state}.

        The way to find an email that lost its keyword: filters on a header, even
        Message-ID, find nothing on Stalwart. The search behind this one is filled
        a moment after an email arrives, so the newest can be missing.
        """
        found: dict = {}
        emails = self._search(account_id, {"from": sender}, ["keywords", "mailboxIds"])
        for key, email in emails:
            found.setdefault(key, {})[email["id"]] = _email_state(email)
        return found
