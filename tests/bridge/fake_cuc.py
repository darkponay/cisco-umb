"""A stand-in for Unity Connection, for tests only.

It follows Cisco's documentation and the CiscoDevNet samples, plus the undelete
call as a version 15 server answered it. A test passing against it proves the
bridge matches my reading of those sources, not that a real server behaves the
same way. See docs/NOT-TESTED.md.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import uuid
import xml.etree.ElementTree as ElementTree
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen

SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"
EVENT = "{http://unity.cisco.com/messageeventservice/event}"
EVENT1 = "{http://event.messageeventservice.unity.cisco.com}"


def mulaw_wav(seconds: float = 0.1) -> bytes:
    frames = bytes(0xFF for _ in range(int(8000 * seconds)))
    fmt = (7).to_bytes(2, "little") + (1).to_bytes(2, "little")
    fmt += (8000).to_bytes(4, "little") + (8000).to_bytes(4, "little")
    fmt += (1).to_bytes(2, "little") + (8).to_bytes(2, "little")
    body = b"WAVEfmt " + (16).to_bytes(4, "little") + fmt
    body += b"data" + len(frames).to_bytes(4, "little") + frames
    return b"RIFF" + len(body).to_bytes(4, "little") + body


class FakeCuc:
    def __init__(self, user="svc-bridge", password="test-only"):
        self.credential = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.users: dict = {}
        self.messages: dict = {}
        self.audio: dict = {}
        self.requests: list = []
        self.subscriptions: list = []
        self.sent: list = []
        self.fail: dict = {}
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=b"", kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, payload, status=200):
                self._send(status, json.dumps(payload).encode())

            def _dispatch(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                parts = urlsplit(self.path)
                query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
                with fake.lock:
                    fake.requests.append((method, parts.path, query, body))
                    for (verb, pattern), status in list(fake.fail.items()):
                        if verb == method and re.search(pattern, parts.path):
                            self._send(status)
                            return
                    if self.headers.get("Authorization") != f"Basic {fake.credential}":
                        self._send(401)
                        return
                    fake.route(self, method, unquote(parts.path), query, body)

            def do_GET(self):
                self._dispatch("GET")

            def do_PUT(self):
                self._dispatch("PUT")

            def do_POST(self):
                self._dispatch("POST")

            def do_DELETE(self):
                self._dispatch("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def add_user(self, alias, extension, email, display=""):
        object_id = str(uuid.uuid4())
        self.users[object_id] = {
            "ObjectId": object_id,
            "Alias": alias,
            "DtmfAccessId": extension,
            "DisplayName": display or alias,
            "EmailAddress": email,
        }
        self.messages[object_id] = {}
        return object_id

    def add_message(self, user_id, **fields):
        key = str(uuid.uuid4())
        msg_id = f"0:{key}"
        message = {
            "MsgId": msg_id,
            "URI": f"/vmrest/messages/{msg_id}",
            "Subject": "Message from outside (0612345678)",
            "Read": "false",
            "Dispatch": "false",
            "Secure": "false",
            "Priority": "Normal",
            "Sensitivity": "Normal",
            "MsgType": "Voice",
            "ArrivalTime": "1793354400000",
            "Duration": "3340",
            "FromSub": "false",
            "CallerId": {"CallerNumber": "0612345678", "CallerName": ""},
            "folder": "inbox",
        }
        message.update(fields)
        self.messages[user_id][key] = message
        self.audio[key] = mulaw_wav()
        return key

    def mwi(self, user_id) -> bool:
        return any(
            message["folder"] == "inbox" and message["Read"] != "true"
            for message in self.messages[user_id].values()
        )

    def calls(self, method, pattern):
        return [r for r in self.requests if r[0] == method and re.search(pattern, r[1])]

    def event(self, url, event_type, user_id, key):
        alias = self.users[user_id]["Alias"]
        body = (
            f'<?xml version="1.0" ?><messageEvent subscriptionId="s" eventType="{event_type}"'
            f' eventTime="11:15:40 PM 10/30/2008" mailboxId="{alias}" displayName="x" USN="1">'
            f'<messageInfo messageId="{key}" receiveTime="t" uid="1" msgType="Voice"'
            ' priority="Normal-Priority" sender="x" callerAni="1"/></messageEvent>'
        ).encode()
        urlopen(Request(url, body, {"Content-Type": "text/xml"}), timeout=5).read()

    def route(self, handler, method, path, query, body):
        if path == "/vmrest/users" and method == "GET":
            self._users(handler, query)
        elif path.startswith("/vmrest/users/") and method == "GET":
            user = self.users.get(path.rsplit("/", 1)[-1])
            handler._json(user) if user else handler._send(404)
        elif path == "/vmrest/mailbox/folders/inbox/messages" and method == "GET":
            self._inbox(handler, query)
        elif path == "/vmrest/mailbox/folders/deleted/messages" and method == "GET":
            self._deleted(handler, query)
        elif path == "/vmrest/messages" and method == "POST":
            self._send_message(handler, query, body)
        elif re.fullmatch(r"/vmrest/messages/[^/]+/attachments/\d+", path) and method == "GET":
            key = path.split("/")[3].rsplit(":", 1)[-1]
            data = self.audio.get(key)
            handler._send(200, data, "audio/wav") if data else handler._send(404)
        elif path.startswith("/vmrest/messages/"):
            self._message(handler, method, path, query, body)
        elif path.startswith("/messageeventservice/") and method == "POST":
            self._subscribe(handler, body)
        else:
            handler._send(404)

    def _users(self, handler, query):
        users = list(self.users.values())
        expression = query.get("query", "")
        match = re.fullmatch(r"\((\w+) is (.+)\)", expression)
        if match:
            field = {"alias": "Alias", "dtmfaccessid": "DtmfAccessId", "emailaddress": "EmailAddress"}[
                match.group(1).lower()
            ]
            users = [u for u in users if u[field].lower() == match.group(2).lower()]
        self._list(handler, "User", users, query)

    def _list(self, handler, name, items, query):
        size = int(query.get("rowsperpage", 25))
        page = int(query.get("pagenumber", 1))
        chunk = items[(page - 1) * size : page * size]
        payload = {"@total": str(len(items))}
        if len(chunk) == 1:
            payload[name] = chunk[0]
        elif chunk:
            payload[name] = chunk
        handler._json(payload)

    def _inbox(self, handler, query):
        user_id = query.get("userobjectid")
        if user_id not in self.messages:
            handler._send(404)
            return
        items = [
            {k: v for k, v in m.items() if k != "folder" and k not in m.get("ListOmit", ())}
            for m in self.messages[user_id].values()
            if m["folder"] == "inbox" and m["MsgType"].lower() == query.get("type", "voice")
        ]
        self._list(handler, "Message", items, query)

    def _deleted(self, handler, query):
        if "type" in query:
            handler._send(400)
            return
        items = [
            {k: v for k, v in m.items() if k != "folder"}
            for m in self.messages.get(query.get("userobjectid"), {}).values()
            if m["folder"] == "deleted"
        ]
        self._list(handler, "Message", items, query)

    def _message(self, handler, method, path, query, body):
        user_id = query.get("userobjectid")
        key = path.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        message = self.messages.get(user_id, {}).get(key)
        if message is None:
            handler._send(404)
        elif method == "GET":
            detail = {k: v for k, v in message.items() if k != "folder"}
            detail["Attachments"] = {
                "Attachment": {
                    "URI": f"{message['URI']}/attachments/0",
                    "contentType": "audio/wav; name=voicemessage.wav",
                }
            }
            handler._json(detail)
        elif method == "PUT":
            read = ElementTree.fromstring(body).findtext("Read")
            if read is not None:
                message["Read"] = read
            handler._send(204)
        elif method == "DELETE":
            message["folder"] = "deleted"
            handler._send(204)
        elif method == "POST" and query.get("method") == "undelete":
            kind = handler.headers.get("Content-Type", "")
            if message["folder"] != "deleted" or body or kind != "application/xml":
                handler._send(400)
                return
            message["folder"] = "inbox"
            handler._send(202)
        else:
            handler._send(405)

    def _send_message(self, handler, query, body):
        kind = handler.headers.get("Content-Type", "")
        boundary = kind.partition("boundary=")[2].encode()
        parts = [p for p in body.split(b"--" + boundary) if p.strip(b"-\r\n")]
        if not kind.startswith("multipart/form-data") or len(parts) != 3:
            handler._send(400)
            return
        if any(b"content-disposition" in p.lower().split(b"\r\n\r\n")[0] for p in parts):
            handler._send(400)
            return
        message, recipients, audio = (p.strip(b"\r\n").partition(b"\r\n\r\n")[2] for p in parts)
        sender = query.get("userobjectid")
        if sender not in self.users:
            handler._send(404)
            return
        target = json.loads(recipients)["Recipient"][0]["Address"]["UserGuid"]
        if target not in self.users:
            handler._send(404)
            return
        self.sent.append(
            {"sender": sender, "recipient": target, "message": json.loads(message), "audio": audio}
        )
        handler._send(201)

    def _subscribe(self, handler, body):
        subscribe = ElementTree.fromstring(body).find(f"{SOAP}Body/{EVENT}subscribe")
        if subscribe is None:
            handler._send(500, b"<fault/>", "text/xml")
            return
        self.subscriptions.append(
            {
                "users": [i.text for i in subscribe.find(f"{EVENT}resourceIdList")],
                "url": subscribe.find(f"{EVENT}callbackServiceInfo/{EVENT1}callbackServiceUrl").text,
                "expiration": subscribe.findtext(f"{EVENT}expiration"),
            }
        )
        handler._send(
            200,
            f'<soapenv:Envelope xmlns:soapenv="{SOAP[1:-1]}"><soapenv:Body>'
            "<subscribeResponse/></soapenv:Body></soapenv:Envelope>".encode(),
            "text/xml",
        )
