"""The same scenarios against a real Stalwart server, plus an end-to-end run.

Skipped unless LIVE_STALWART_URL is set. Point it only at a throwaway instance:
the tests delete every email in the test account. Environment:

  LIVE_STALWART_URL       http://127.0.0.1:18081
  LIVE_API_KEY            key of the service account, with `impersonate`
  LIVE_DOMAIN             the test domain
  LIVE_ALICE_PASSWORD     password of alice@<domain>, a normal user
  LIVE_BOB_PASSWORD       password of bob@<domain>, a normal user
  LIVE_HOOK_PORT          port the MTA hook on that server points at
  LIVE_HOOK_TOKEN         X-Bridge-Token value the hook sends
  LIVE_SMTP_PORT          submission port without TLS, optional
"""

from __future__ import annotations

import base64
import email
import email.policy
import json
import os
import smtplib
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from email.message import EmailMessage

from ciscoumb.bridge.httpc import HttpClient
from ciscoumb.bridge.jmap import JmapClient, JmapError
from ciscoumb.bridge.mime import KEYWORD

from .fake_cuc import FakeCuc
from .scenarios import ScenarioBase
from .test_units import pcm_wav

URL = os.environ.get("LIVE_STALWART_URL", "")
KEY = os.environ.get("LIVE_API_KEY", "")
DOMAIN = os.environ.get("LIVE_DOMAIN", "vmbridge.test")
MAIL = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"]
SUBMIT = MAIL + ["urn:ietf:params:jmap:submission"]


class UserSession:
    """A normal user acting on their own mailbox, as a mail client would."""

    def __init__(self, name: str, password: str):
        self.address = f"{name}@{DOMAIN}"
        token = base64.b64encode(f"{self.address}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}"}
        session = json.loads(self._request(f"{URL}/jmap/session"))
        self.account = next(iter(session["accounts"]))
        self.roles = {
            box["role"]: box["id"]
            for box in self.call([["Mailbox/get", {"accountId": self.account, "ids": None}, "m"]])[0]["list"]
            if box.get("role")
        }

    def _request(self, url, data=None, content_type="application/json"):
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = content_type
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as reply:
            return reply.read()

    def call(self, methods, using=MAIL):
        payload = json.dumps({"using": using, "methodCalls": methods}).encode()
        responses = json.loads(self._request(f"{URL}/jmap/", payload))["methodResponses"]
        for name, result, _ in responses:
            if name == "error":
                raise JmapError(result.get("type", "error"), result.get("description", ""))
        return [result for _, result, _ in responses]

    def update(self, email_id, patch):
        result = self.call(
            [["Email/set", {"accountId": self.account, "update": {email_id: patch}}, "u"]]
        )[0]
        assert email_id in result.get("updated", {}), result

    def get(self, email_id):
        return self.call(
            [["Email/get", {"accountId": self.account, "ids": [email_id]}, "g"]]
        )[0]["list"][0]

    def raw(self, email_id):
        blob = self.get(email_id)["blobId"]
        return self._request(f"{URL}/jmap/download/{self.account}/{blob}/m.eml")

    def query(self, keyword):
        return self.call(
            [["Email/query", {"accountId": self.account, "filter": {"hasKeyword": keyword}}, "q"]]
        )[0]["ids"]

    def replace(self, email_id, role):
        """Moves an email as classic Outlook does: a new one, and the old one gone."""
        keywords = {"$seen": True} if "$seen" in self.get(email_id)["keywords"] else {}
        upload = f"{URL}/jmap/upload/{self.account}/"
        blob = json.loads(self._request(upload, self.raw(email_id), "message/rfc822"))["blobId"]
        created = self.call(
            [
                [
                    "Email/import",
                    {
                        "accountId": self.account,
                        "emails": {
                            "m": {
                                "blobId": blob,
                                "mailboxIds": {self.roles[role]: True},
                                "keywords": keywords,
                            }
                        },
                    },
                    "i",
                ]
            ]
        )[0]["created"]["m"]["id"]
        self.call([["Email/set", {"accountId": self.account, "destroy": [email_id]}, "d"]])
        # The search fills a moment later, well within the time between two passes.
        search = {"accountId": self.account, "filter": {"from": f"voicemail@{DOMAIN}"}}
        deadline = time.monotonic() + 10
        while created not in self.call([["Email/query", search, "q"]])[0]["ids"]:
            assert time.monotonic() < deadline, "the copy never reached the search"
            time.sleep(0.02)
        return created

    def empty(self):
        ids = self.call([["Email/query", {"accountId": self.account, "limit": 500}, "q"]])[0]["ids"]
        if ids:
            self.call([["Email/set", {"accountId": self.account, "destroy": ids}, "d"]])

    def send(self, to, subject, wav=None):
        """Email/set plus EmailSubmission/set, the path Bulwark uses."""
        identity = self.call([["Identity/get", {"accountId": self.account}, "i"]], SUBMIT)[0]["list"][0]
        draft = {
            "mailboxIds": {self.roles["sent"]: True},
            "from": [{"email": self.address}],
            "to": [{"email": to}],
            "subject": subject,
            "bodyValues": {"t": {"value": "voir pièce jointe"}},
            "textBody": [{"partId": "t", "type": "text/plain"}],
        }
        if wav is not None:
            upload = f"{URL}/jmap/upload/{self.account}/"
            blob = json.loads(self._request(upload, wav, "audio/wav"))["blobId"]
            draft["attachments"] = [
                {"blobId": blob, "type": "audio/wav", "name": "message.wav", "disposition": "attachment"}
            ]
        results = self.call(
            [
                ["Email/set", {"accountId": self.account, "create": {"e": draft}}, "e"],
                [
                    "EmailSubmission/set",
                    {
                        "accountId": self.account,
                        "create": {"s": {"emailId": "#e", "identityId": identity["id"]}},
                    },
                    "s",
                ],
            ],
            SUBMIT,
        )
        return results[1]


@unittest.skipUnless(URL and KEY, "LIVE_STALWART_URL and LIVE_API_KEY are not set")
class LiveSync(ScenarioBase, unittest.TestCase):
    def prepare_mail(self):
        self.mail = JmapClient(URL, KEY, HttpClient(timeout=30))
        self.user = UserSession("alice", os.environ["LIVE_ALICE_PASSWORD"])
        self.user.empty()

    def voicemails(self):
        return self.user.query(KEYWORD)

    def message(self, email_id):
        return email.message_from_bytes(self.user.raw(email_id), policy=email.policy.default)

    def is_seen(self, email_id):
        return "$seen" in self.user.get(email_id)["keywords"]

    def in_trash(self, email_id):
        return self.user.roles["trash"] in self.user.get(email_id)["mailboxIds"]

    def user_marks_seen(self, email_id, seen):
        self.user.update(email_id, {"keywords/$seen": True if seen else None})

    def user_trashes(self, email_id):
        self.user.update(email_id, {"mailboxIds": {self.user.roles["trash"]: True}})

    def user_restores(self, email_id):
        self.user.update(email_id, {"mailboxIds": {self.user.roles["inbox"]: True}})

    def user_destroys(self, email_id):
        self.user.call([["Email/set", {"accountId": self.user.account, "destroy": [email_id]}, "d"]])

    def user_replaces(self, email_id, role):
        return self.user.replace(email_id, role)

    def test_a_normal_user_cannot_reach_another_mailbox(self):
        bob = UserSession("bob", os.environ["LIVE_BOB_PASSWORD"])
        with self.assertRaises(JmapError):
            bob.call([["Email/query", {"accountId": self.user.account}, "q"]])


@unittest.skipUnless(URL and KEY, "LIVE_STALWART_URL and LIVE_API_KEY are not set")
class EndToEnd(unittest.TestCase):
    """The real process, a real Stalwart, and the fake Unity Connection."""

    @classmethod
    def setUpClass(cls):
        cls.port = int(os.environ.get("LIVE_HOOK_PORT", "18787"))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cuc = FakeCuc()
        cls.alice_id = cls.cuc.add_user("alice", "1001", f"alice@{DOMAIN}", "Alice Martin")
        cls.bob_id = cls.cuc.add_user("bob", "1002", f"bob@{DOMAIN}", "Bob Durand")
        cls.alice = UserSession("alice", os.environ["LIVE_ALICE_PASSWORD"])
        cls.alice.empty()
        secret = "live-cuni-secret"
        cls.cuni_url = f"http://127.0.0.1:{cls.port}/cuni/{secret}"
        env = {
            **os.environ,
            "CUC_URL": cls.cuc.url,
            "CUC_USER": "svc-bridge",
            "CUC_PASSWORD": "test-only",
            "STALWART_URL": URL,
            "STALWART_API_KEY": KEY,
            "VOICEMAIL_ADDRESS": f"voicemail@{DOMAIN}",
            "SYNC_USERS": "alice,bob",
            "DB_PATH": os.path.join(cls.tmp.name, "bridge.sqlite3"),
            "LISTEN_HOST": "127.0.0.1",
            "LISTEN_PORT": str(cls.port),
            "POLL_SECONDS": "1",
            "CUC_POLL_SECONDS": "300",
            "HOOK_TOKEN": os.environ.get("LIVE_HOOK_TOKEN", ""),
            "CUNI_CALLBACK_URL": cls.cuni_url,
            "CUNI_SECRET": secret,
        }
        # src layout: without an install, the child finds the package through PYTHONPATH too.
        if "PYTHONPATH" in os.environ:
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        cls.log = open(os.path.join(cls.tmp.name, "bridge.log"), "w+", encoding="utf-8")
        cls.process = subprocess.Popen(
            [sys.executable, "-m", "ciscoumb.bridge"], env=env, stdout=cls.log, stderr=cls.log
        )
        cls.addClassCleanup(cls.stop)
        cls.wait_for(cls.healthy, "bridge did not become healthy")

    @classmethod
    def stop(cls):
        cls.process.terminate()
        cls.process.wait(timeout=20)
        cls.log.close()
        cls.cuc.close()
        cls.tmp.cleanup()

    @staticmethod
    def wait_for(condition, message, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.25)
        raise AssertionError(message)

    @classmethod
    def healthy(cls):
        try:
            url = f"http://127.0.0.1:{cls.port}/health"
            with urllib.request.urlopen(url, timeout=2) as reply:
                return json.load(reply)["mailboxes"] == 2
        except (urllib.error.URLError, OSError):
            return False

    def new_voicemail(self):
        before = set(self.alice.query(KEYWORD))
        key = self.cuc.add_message(self.alice_id)
        self.cuc.event(self.cuni_url, "NEW_MESSAGE", self.alice_id, key)
        fresh = self.wait_for(
            lambda: set(self.alice.query(KEYWORD)) - before, "voicemail never reached the mailbox"
        )
        return key, fresh.pop()

    def test_1_voicemail_lamp_and_delete_cycle(self):
        key, email_id = self.new_voicemail()
        self.assertTrue(self.cuc.mwi(self.alice_id))

        self.alice.update(email_id, {"keywords/$seen": True})
        self.wait_for(lambda: not self.cuc.mwi(self.alice_id), "lamp stayed on after reading in mail")

        self.alice.update(email_id, {"keywords/$seen": None})
        self.wait_for(lambda: self.cuc.mwi(self.alice_id), "lamp stayed off after marking unread")

        self.cuc.messages[self.alice_id][key]["Read"] = "true"
        self.cuc.event(self.cuni_url, "SAVED_MESSAGE", self.alice_id, key)
        self.wait_for(
            lambda: "$seen" in self.alice.get(email_id)["keywords"],
            "heard on the phone did not reach the mailbox",
        )

        self.alice.update(email_id, {"mailboxIds": {self.alice.roles["trash"]: True}})
        self.wait_for(
            lambda: self.cuc.messages[self.alice_id][key]["folder"] == "deleted",
            "trash in mail did not delete on Unity Connection",
        )

    def test_2_cuni_subscription_was_made(self):
        self.wait_for(lambda: self.cuc.subscriptions, "no CUNI subscription", timeout=40)
        self.assertEqual(sorted(self.cuc.subscriptions[-1]["users"]), ["alice", "bob"])

    def test_3_email_to_voicemail_through_the_hook(self):
        count = len(self.cuc.sent)
        result = self.alice.send(f"voicemail+1002@{DOMAIN}", "Réponse vocale", pcm_wav())
        self.assertIn("s", result.get("created", {}), result)
        self.wait_for(lambda: len(self.cuc.sent) > count, "hook did not send the voice message")
        sent = self.cuc.sent[-1]
        self.assertEqual((sent["sender"], sent["recipient"]), (self.alice_id, self.bob_id))
        self.assertEqual(sent["message"]["Subject"], "Réponse vocale")

    def test_4_email_without_wav_tells_the_sender(self):
        result = self.alice.send(f"voicemail+1002@{DOMAIN}", "Oubli")
        self.assertIn("s", result.get("notCreated", {}), result)
        self.assertIn("WAV", result["notCreated"]["s"]["description"])

    def test_5_ordinary_mail_still_flows(self):
        result = self.alice.send(f"bob@{DOMAIN}", "Bonjour")
        self.assertIn("s", result.get("created", {}), result)

    @unittest.skipUnless(os.environ.get("LIVE_SMTP_PORT"), "LIVE_SMTP_PORT is not set")
    def test_6_email_to_voicemail_over_smtp_submission(self):
        """The path Outlook uses, as opposed to JMAP for Bulwark."""
        message = EmailMessage()
        message["From"] = self.alice.address
        message["To"] = f"voicemail+1002@{DOMAIN}"
        message["Subject"] = "Par SMTP"
        message.set_content("voir pièce jointe")
        message.add_attachment(pcm_wav(), maintype="audio", subtype="wav", filename="m.wav")
        count = len(self.cuc.sent)
        with smtplib.SMTP("127.0.0.1", int(os.environ["LIVE_SMTP_PORT"]), timeout=30) as smtp:
            smtp.login(self.alice.address, os.environ["LIVE_ALICE_PASSWORD"])
            smtp.send_message(message)
        self.wait_for(lambda: len(self.cuc.sent) > count, "SMTP path did not reach the hook")
        self.assertEqual(self.cuc.sent[-1]["message"]["Subject"], "Par SMTP")

    def test_7_a_client_that_replaces_emails_keeps_the_pair(self):
        """What classic Outlook does to an email it moves, in the real process."""
        key, email_id = self.new_voicemail()
        message = self.cuc.messages[self.alice_id][key]
        # Created and destroyed between two passes, the email would not be in the
        # change log, and with CUC_POLL_SECONDS at 300 nothing else starts a comparison.
        time.sleep(2.5)
        copy_id = self.alice.replace(email_id, "trash")
        self.wait_for(lambda: message["folder"] == "deleted", "delete did not reach the phone")
        self.wait_for(lambda: not self.cuc.mwi(self.alice_id), "lamp stayed on after the delete")
        self.alice.replace(copy_id, "inbox")
        self.wait_for(lambda: message["folder"] == "inbox", "restore did not reach the phone")
        self.wait_for(lambda: self.cuc.mwi(self.alice_id), "lamp stayed off after the restore")


if __name__ == "__main__":
    unittest.main()
