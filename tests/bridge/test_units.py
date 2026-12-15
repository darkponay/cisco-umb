import base64
import contextlib
import datetime
import http.server
import io
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email import message_from_bytes, policy
from unittest import mock

from ciscoumb.bridge import audio
from ciscoumb.bridge import hook as hook_module
from ciscoumb.bridge import web as web_module
from ciscoumb.bridge.check import check
from ciscoumb.bridge.config import Config, ConfigError, load_config
from ciscoumb.bridge.cuc import CucClient, CucMessage, CucUser, message_key, parse_message
from ciscoumb.bridge.cuni import (
    CuniError,
    Subscriber,
    check_soap_response,
    parse_event,
    subscribe,
    subscribe_envelope,
)
from ciscoumb.bridge.hook import MtaHook, find_wav
from ciscoumb.bridge.httpc import HttpClient, HttpError
from ciscoumb.bridge.jmap import CUC_HEADER, EmailState, JmapClient
from ciscoumb.bridge.mime import caller_label, format_duration, render
from ciscoumb.bridge.store import Store
from ciscoumb.bridge.sync import Bridge
from ciscoumb.bridge.web import build_server

from .fake_cuc import FakeCuc, mulaw_wav
from .fake_mail import FakeMail


def pcm_wav(rate=44100, channels=2, seconds=0.05, bits=16):
    count = int(rate * seconds) * channels
    if bits == 16:
        frames = struct.pack(f"<{count}h", *([1000] * count))
    else:
        frames = bytes([200] * count)
    block = channels * bits // 8
    fmt = struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * block, block, bits)
    body = b"WAVEfmt " + fmt + b"data" + struct.pack("<I", len(frames)) + frames
    return b"RIFF" + struct.pack("<I", len(body)) + body


class AudioTests(unittest.TestCase):
    def test_mulaw_widens_to_pcm16(self):
        wav = audio.parse_wav(audio.to_pcm16(mulaw_wav(0.5)))
        self.assertEqual((wav.format_tag, wav.bits, wav.rate), (audio.FORMAT_PCM, 16, 8000))
        self.assertEqual(len(wav.frames), 8000)
        self.assertEqual(set(wav.frames), {0})

    def test_alaw_widens_to_pcm16(self):
        data = bytearray(mulaw_wav(0.5))
        data[20:22] = audio.FORMAT_ALAW.to_bytes(2, "little")
        data[44:] = bytes([0xD5, 0x55]) * 2000
        wav = audio.parse_wav(audio.to_pcm16(bytes(data)))
        self.assertEqual((wav.format_tag, wav.bits, wav.rate), (audio.FORMAT_PCM, 16, 8000))
        self.assertEqual(len(wav.frames), 8000)
        self.assertEqual(struct.unpack("<4h", wav.frames[:8]), (8, -8, 8, -8))

    def test_known_mulaw_values(self):
        self.assertEqual(audio.MULAW[0xFF], 0)
        self.assertEqual(audio.MULAW[0x80], 32124)
        self.assertEqual(audio.MULAW[0x00], -32124)

    def test_known_alaw_values(self):
        self.assertEqual(audio.ALAW[0xD5], 8)
        self.assertEqual(audio.ALAW[0x55], -8)
        self.assertEqual(audio.ALAW[0xAA], 32256)

    def test_mulaw_encode_round_trips(self):
        for sample in (0, 100, -100, 1000, -1000, 12000, -12000, 32000):
            decoded = audio.MULAW[audio._encode_mulaw(sample)]
            self.assertLess(abs(decoded - sample), max(40, abs(sample) // 16))

    def test_stereo_44k_becomes_mono_8k_mulaw(self):
        wav = audio.parse_wav(audio.to_mulaw_8k(pcm_wav()))
        self.assertEqual((wav.format_tag, wav.channels, wav.rate), (audio.FORMAT_MULAW, 1, 8000))
        self.assertAlmostEqual(len(wav.frames), 400, delta=2)
        self.assertLess(abs(audio.MULAW[wav.frames[10]] - 1000), 60)

    def test_8_bit_pcm_is_accepted(self):
        wav = audio.parse_wav(audio.to_mulaw_8k(pcm_wav(8000, 1, 0.1, 8)))
        self.assertEqual(wav.rate, 8000)

    def test_mulaw_8k_passes_through_untouched(self):
        data = mulaw_wav()
        self.assertIs(audio.to_mulaw_8k(data), data)

    def test_truncated_header_is_refused_cleanly(self):
        with self.assertRaises(audio.AudioError):
            audio.parse_wav(b"RIFF\x10\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x07\x00")

    def test_duration_comes_from_the_header(self):
        self.assertAlmostEqual(audio.duration_seconds(mulaw_wav(2)), 2)
        self.assertAlmostEqual(audio.duration_seconds(pcm_wav(44100, 2, 1)), 1, places=2)

    def test_g711_duration_ignores_a_false_sample_size(self):
        data = bytearray(mulaw_wav(2))
        data[34:36] = (16).to_bytes(2, "little")
        self.assertAlmostEqual(audio.duration_seconds(bytes(data)), 2)

    def test_no_samples_is_refused(self):
        empty = mulaw_wav(0)
        with self.assertRaises(audio.AudioError):
            audio.to_mulaw_8k(empty)
        with self.assertRaises(audio.AudioError):
            audio.to_mulaw_8k(pcm_wav(8000, 1, 0))

    def test_a_zero_rate_is_refused(self):
        with self.assertRaises(audio.AudioError):
            audio.duration_seconds(pcm_wav(0, 1, 0, 8))

    def test_not_a_wav_is_refused(self):
        with self.assertRaises(audio.AudioError):
            audio.to_mulaw_8k(b"ID3 this is an mp3")

    def test_unknown_data_passes_through_widening(self):
        self.assertEqual(audio.to_pcm16(b"garbage"), b"garbage")

    def test_g729_is_kept_as_is(self):
        fmt = struct.pack("<IHHIIHH", 16, 0x8300, 1, 8000, 1000, 10, 1)
        body = b"WAVEfmt " + fmt + b"data" + struct.pack("<I", 4) + b"abcd"
        data = b"RIFF" + struct.pack("<I", len(body)) + body
        self.assertEqual(audio.to_pcm16(data), data)
        with self.assertRaises(audio.AudioError):
            audio.to_mulaw_8k(data)


USER = CucUser("u1", "alice", "1001", "alice@d.test", "Alice Martin")


class MimeTests(unittest.TestCase):
    def build(self, message, audio_parts=(), **kwargs):
        rendered = render(
            message, USER, "alice@d.test", "voicemail@d.test", "fr", list(audio_parts), **kwargs
        )
        return rendered, message_from_bytes(rendered.raw, policy=policy.default)

    def test_headers(self):
        message = CucMessage(msg_id="0:k1", caller_number="0612345678", arrival_ms=1793354400000)
        rendered, mail = self.build(message)
        self.assertEqual(mail["Message-ID"], "<cuc-k1@d.test>")
        self.assertEqual(mail["X-CUC-Message-Id"], "k1")
        self.assertEqual(mail["Subject"], "Message vocal de 0612345678")
        self.assertEqual(rendered.received_at, "2026-10-30T10:00:00Z")
        self.assertEqual(rendered.keywords, ["$voicemail"])

    def test_non_ascii_caller_survives(self):
        _, mail = self.build(CucMessage(msg_id="k", caller_name="Hélène Dûpont"))
        self.assertIn("Hélène Dûpont", str(mail["From"]))
        self.assertIn("Hélène Dûpont", mail.get_content())

    def test_header_injection_is_neutralised(self):
        _, mail = self.build(CucMessage(msg_id="k", subject="a\r\nBcc: x@y", caller_name="b\nX: y"))
        self.assertIsNone(mail["Bcc"])
        self.assertIsNone(mail["X"])

    def test_urgent_is_flagged(self):
        _, mail = self.build(CucMessage(msg_id="k", urgent=True))
        self.assertEqual(mail["Importance"], "high")

    def test_transcript_goes_in_the_body(self):
        _, mail = self.build(CucMessage(msg_id="k"), transcript="Rappelle-moi")
        self.assertIn("Rappelle-moi", mail.get_body().get_content())

    def test_secure_ignores_audio_even_if_given(self):
        _, mail = self.build(CucMessage(msg_id="k", secure=True), [("a.wav", b"x")])
        self.assertEqual(list(mail.iter_attachments()), [])

    def test_private_can_be_synced_when_allowed(self):
        _, mail = self.build(
            CucMessage(msg_id="k", private=True), [("a.wav", b"x")], decoy_private=False
        )
        self.assertEqual(len(list(mail.iter_attachments())), 1)

    def test_outside_caller_has_no_reply_address(self):
        _, mail = self.build(CucMessage(msg_id="k", caller_number="0612345678"))
        self.assertIsNone(mail["Reply-To"])

    def test_labels(self):
        self.assertEqual(format_duration(3340), "0:03")
        self.assertEqual(format_duration(125000), "2:05")
        message = CucMessage(msg_id="k", caller_name="Bob", caller_number="1002")
        self.assertEqual(caller_label(message, "en"), "Bob (1002)")
        self.assertEqual(caller_label(CucMessage(msg_id="k"), "en"), "unknown caller")


class CucParseTests(unittest.TestCase):
    def test_cisco_documented_message(self):
        message = parse_message(
            {
                "Subject": "Message from user1 (1001)",
                "Read": "true",
                "Dispatch": "false",
                "Secure": "false",
                "Priority": "Normal",
                "Sensitivity": "Normal",
                "Attachments": {
                    "Attachment": {
                        "URI": "/vmrest/messages/0:b4/attachments/0",
                        "contentType": "audio/wav; name=voicemessage.wav",
                    }
                },
                "MsgId": "0:b4",
                "CallerId": {"CallerNumber": "1001", "CallerName": "user1"},
                "ArrivalTime": "1522069679000",
                "Duration": "3340",
                "FromSub": "true",
                "MsgType": "Voice",
            }
        )
        self.assertTrue(message.read and message.from_user)
        self.assertEqual(message.key, "b4")
        self.assertEqual(message.caller_name, "user1")
        self.assertEqual(message.attachments[0][0], "/vmrest/messages/0:b4/attachments/0")

    def test_key_ignores_the_index_prefix(self):
        self.assertEqual(message_key("0:abc"), message_key("7:abc"))
        self.assertEqual(message_key("abc"), "abc")

    def test_json_booleans_work_too(self):
        self.assertTrue(parse_message({"Read": True}).read)
        self.assertFalse(parse_message({"Read": False}).read)


class CucClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeCuc()
        self.addCleanup(self.server.close)
        self.client = CucClient(self.server.url, "svc-bridge", "test-only", HttpClient(timeout=5))
        self.user = self.server.add_user("alice", "1001", "Alice@D.test")

    def test_single_user_arrives_as_object_and_still_works(self):
        users = self.client.list_users()
        self.assertEqual([u.alias for u in users], ["alice"])
        self.assertEqual(users[0].email, "alice@d.test")

    def test_paging_reads_everything(self):
        for _ in range(250):
            self.server.add_message(self.user)
        self.assertEqual(len(self.client.list_inbox(self.user)), 250)
        pages = self.server.calls("GET", "inbox/messages")
        self.assertEqual(len(pages), 3)

    def test_empty_inbox(self):
        self.assertEqual(self.client.list_inbox(self.user), [])

    def test_failure_on_a_later_page_raises(self):
        for _ in range(150):
            self.server.add_message(self.user)
        original = self.server._inbox

        def fail_second(handler, query):
            if query.get("pagenumber") == "2":
                handler._send(500)
            else:
                original(handler, query)

        self.server._inbox = fail_second
        with self.assertRaises(HttpError):
            self.client.list_inbox(self.user)

    def test_connection_dropped_mid_body_is_a_normal_failure(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def answer():
            connection, _ = listener.accept()
            with connection:
                connection.recv(4096)
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort")

        threading.Thread(target=answer, daemon=True).start()
        port = listener.getsockname()[1]
        with self.assertRaises(HttpError) as caught:
            HttpClient(timeout=5).request("GET", f"http://127.0.0.1:{port}/x")
        self.assertEqual(caught.exception.status, 0)

    def test_failure_reason_is_kept(self):
        with self.assertRaises(HttpError) as caught:
            HttpClient(timeout=1).request("GET", "http://127.0.0.1:9/x")
        self.assertRegex(str(caught.exception), r"status 0: .+")

    def test_redirect_is_a_failure_and_is_not_followed(self):
        hits = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        self.addCleanup(target.server_close)
        self.addCleanup(target.shutdown)
        location = f"http://127.0.0.1:{target.server_address[1]}/login"

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        source = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=source.serve_forever, daemon=True).start()
        self.addCleanup(source.server_close)
        self.addCleanup(source.shutdown)
        url = f"http://127.0.0.1:{source.server_address[1]}/vmrest/messages"
        with self.assertRaises(HttpError) as caught:
            HttpClient(timeout=5).request("POST", url, {"Authorization": "Basic x"}, b"{}")
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(hits, [])

    def test_an_empty_page_before_the_total_is_not_a_complete_list(self):
        for _ in range(120):
            self.server.add_message(self.user)
        original = self.server._inbox

        def empty_second_page(handler, query):
            if query.get("pagenumber") == "2":
                handler._json({"@total": "120"})
            else:
                original(handler, query)

        self.server._inbox = empty_second_page
        with self.assertRaises(HttpError):
            self.client.list_inbox(self.user)

    def test_a_total_that_counts_hidden_types_is_not_an_error(self):
        for _ in range(3):
            self.server.add_message(self.user)
        original = self.server._list

        def inflate(handler, name, items, query):
            if name != "Message":
                original(handler, name, items, query)
            elif query.get("pagenumber") == "1":
                handler._json({"@total": "4", "Message": items})
            else:
                handler._json({"@total": "4"})

        self.server._list = inflate
        self.assertEqual(len(self.client.list_inbox(self.user)), 3)

    def test_a_server_sending_fewer_rows_than_asked_is_read_to_the_end(self):
        for _ in range(150):
            self.server.add_message(self.user)
        original = self.server._list

        def cap(handler, name, items, query):
            original(handler, name, items, {**query, "rowsperpage": "50"})

        self.server._list = cap
        self.assertEqual(len(self.client.list_inbox(self.user)), 150)

    def deleted_message(self):
        key = self.server.add_message(self.user)
        self.server.messages[self.user][key]["folder"] = "deleted"
        return key

    def test_list_deleted_reads_every_page(self):
        keys = [self.deleted_message() for _ in range(150)]
        self.assertEqual({m.key for m in self.client.list_deleted(self.user)}, set(keys))

    def test_undelete_moves_the_message_back_with_an_empty_xml_post(self):
        key = self.deleted_message()
        self.assertTrue(self.client.undelete_message(self.user, f"0:{key}"))
        self.assertEqual(self.server.messages[self.user][key]["folder"], "inbox")
        _, path, query, body = self.server.calls("POST", key)[0]
        self.assertEqual(path, f"/vmrest/messages/0:{key}")
        self.assertEqual((query["method"], query["userobjectid"], body), ("undelete", self.user, b""))

    def test_undelete_reports_a_refusal_and_raises_on_anything_else(self):
        key = self.deleted_message()
        for status in (400, 404, 410):
            self.server.fail[("POST", key)] = status
            self.assertFalse(self.client.undelete_message(self.user, f"0:{key}"))
        for status in (401, 403, 408, 409, 429, 500, 503):
            self.server.fail[("POST", key)] = status
            with self.assertRaises(HttpError):
                self.client.undelete_message(self.user, f"0:{key}")

    def test_exact_multiples_of_the_page_size_need_no_extra_request(self):
        for _ in range(100):
            self.server.add_message(self.user)
        self.assertEqual(len(self.client.list_inbox(self.user)), 100)
        self.assertEqual(len(self.server.calls("GET", "inbox/messages")), 1)

    def test_wrong_password_raises_401(self):
        client = CucClient(self.server.url, "svc-bridge", "wrong", HttpClient(timeout=5))
        with self.assertRaises(HttpError) as caught:
            client.list_users()
        self.assertEqual(caught.exception.status, 401)

    def test_unreachable_server_raises_status_0(self):
        client = CucClient("http://127.0.0.1:9", "a", "b", HttpClient(timeout=1))
        with self.assertRaises(HttpError) as caught:
            client.list_users()
        self.assertEqual(caught.exception.status, 0)

    def test_error_text_has_no_credentials_or_query(self):
        client = CucClient(self.server.url, "svc-bridge", "wrong", HttpClient(timeout=5))
        with self.assertRaises(HttpError) as caught:
            client.list_inbox(self.user)
        self.assertNotIn("wrong", str(caught.exception))
        self.assertNotIn(self.user, str(caught.exception))

    def test_delete_of_a_gone_message_is_not_an_error(self):
        self.assertFalse(self.client.delete_message(self.user, "0:gone"))

    def test_query_is_encoded_with_percent_20(self):
        self.client.find_users("(alias is alice)")
        self.assertEqual(self.server.requests[-1][2]["query"], "(alias is alice)")


class JmapSearchTests(unittest.TestCase):
    @staticmethod
    def client(*pages):
        """A client whose calls are answered with the given pages of emails."""
        client = JmapClient("http://unused", "key", HttpClient())
        replies = list(pages)
        client.requests = []

        def call(methods, using=None):
            client.requests.append(methods)
            emails = replies.pop(0)
            return [{"ids": [email["id"] for email in emails]}, {"list": emails}]

        client.call = call
        return client

    @staticmethod
    def email(email_id, key, *keywords):
        return {
            "id": email_id,
            CUC_HEADER: f" {key}",
            "keywords": {word: True for word in keywords},
            "mailboxIds": {"inbox": True},
        }

    def test_find_from_reads_every_page_and_keeps_every_copy(self):
        client = self.client(
            [self.email("e1", "k1", "$seen"), self.email("e2", "k2")],
            [self.email("e3", "k1")],
            [],
        )
        found = client.find_from("a", "voicemail@d.test")
        self.assertEqual(sorted(found["k1"]), ["e1", "e3"])
        self.assertEqual(sorted(found["k2"]), ["e2"])
        self.assertEqual(found["k1"]["e1"], EmailState(True, ("inbox",), ("$seen",)))
        self.assertFalse(found["k1"]["e3"].seen)
        queries = [request[0][1] for request in client.requests]
        self.assertEqual([query["position"] for query in queries], [0, 2, 3])
        self.assertEqual(queries[0]["filter"], {"from": "voicemail@d.test"})

    def test_find_from_leaves_out_mail_without_the_header(self):
        ordinary = {"id": "e1", CUC_HEADER: None, "keywords": {}, "mailboxIds": {"inbox": True}}
        self.assertEqual(self.client([ordinary], []).find_from("a", "voicemail@d.test"), {})

    def test_find_tagged_asks_only_for_the_header(self):
        client = self.client([{"id": "e1", CUC_HEADER: "k1"}], [])
        self.assertEqual(client.find_tagged("a", "$voicemail"), {"k1": "e1"})
        query, get = client.requests[0]
        self.assertEqual(query[1]["filter"], {"hasKeyword": "$voicemail"})
        self.assertEqual(get[1]["properties"], [CUC_HEADER])

    def test_add_keyword_leaves_the_other_keywords_alone(self):
        client = JmapClient("http://unused", "key", HttpClient())
        client._update = mock.Mock()
        client.add_keyword("a", "e1", "$voicemail")
        client._update.assert_called_once_with("a", "e1", {"keywords/$voicemail": True})


class StoreTests(unittest.TestCase):
    def test_update_records_a_new_email_id(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = Store(os.path.join(folder.name, "s.sqlite3"))
        self.addCleanup(store.close)
        store.begin_import("u", "k", "0:k", "a")
        store.finish_import("u", "k", "e1", False)
        link = store.links("u")["k"]
        link.email_id = "e2"
        store.update(link)
        self.assertEqual(store.links("u")["k"].email_id, "e2")


class CuniTests(unittest.TestCase):
    SAMPLE = (
        b'<?xml version="1.0" ?><messageEvent subscriptionId="00bd" eventType="SAVED_MESSAGE"'
        b' eventTime="11:15:40 PM 10/30/2008" mailboxId="abell" displayName="Alexander Bell"'
        b' USN="2265"><messageInfo messageId="m1" receiveTime="t" uid="1" msgType="Voice"'
        b' priority="Normal-Priority" sender="x" callerAni="1"/>'
        b'<messageInfo messageId="m2" receiveTime="t" uid="2" msgType="Voice"'
        b' priority="Urgent" sender="x" callerAni="1"/></messageEvent>'
    )

    def test_event_with_two_messages(self):
        event = parse_event(self.SAMPLE)
        self.assertEqual(event.event_type, "SAVED_MESSAGE")
        self.assertEqual(event.mailbox_id, "abell")
        self.assertEqual(event.message_ids, ["m1", "m2"])

    def test_event_in_a_namespace(self):
        body = self.SAMPLE.replace(b"<messageEvent ", b'<messageEvent xmlns="http://www.cisco.com" ')
        self.assertEqual(parse_event(body).mailbox_id, "abell")

    def test_entity_expansion_is_refused(self):
        bomb = b'<!DOCTYPE x [<!ENTITY a "b">]><messageEvent mailboxId="&a;"/>'
        with self.assertRaises(CuniError):
            parse_event(bomb)

    def test_entity_expansion_in_utf16_is_refused(self):
        bomb = '<!DOCTYPE x [<!ENTITY a "b">]><messageEvent mailboxId="&a;"/>'
        with self.assertRaises(CuniError):
            parse_event(bomb.encode("utf-16"))

    def test_garbage_is_refused(self):
        with self.assertRaises(CuniError):
            parse_event(b"not xml")

    def test_envelope_matches_cisco_sample(self):
        when = datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)
        text = subscribe_envelope(["a&b"], "http://h:1/cuni/s", when)
        self.assertIn("a&amp;b", text)
        self.assertIn("<even:expiration>2026-11-01T00:00:00+00:00</even:expiration>", text)
        self.assertIn('xmlns:even="http://unity.cisco.com/messageeventservice/event"', text)

    def test_subscribe_reaches_the_service(self):
        server = FakeCuc()
        self.addCleanup(server.close)
        client = CucClient(server.url, "svc-bridge", "test-only", HttpClient(timeout=5))
        subscribe(client, ["alice", "bob"], "http://h:1/cuni/s", 24)
        self.assertEqual(server.subscriptions[0]["users"], ["alice", "bob"])
        self.assertEqual(server.subscriptions[0]["url"], "http://h:1/cuni/s")

    def test_soap_fault_is_an_error(self):
        fault = (
            b'<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body>'
            b"<e:Fault><faultstring>unknown</faultstring></e:Fault></e:Body></e:Envelope>"
        )
        with self.assertRaises(CuniError):
            check_soap_response(fault)


def hook_payload(wav=None, to="voicemail+1002@d.test", login="alice@d.test", envelope=None):
    boundary = "b0"
    body = f'--{boundary}\r\nContent-Type: text/plain\r\n\r\nhello\r\n--{boundary}\r\n'
    if wav is not None:
        body += (
            'Content-Type: audio/wav; name="m.wav"\r\n'
            "Content-Transfer-Encoding: base64\r\n"
            'Content-Disposition: attachment; filename="m.wav"\r\n\r\n'
            f"{base64.encodebytes(wav).decode()}\r\n--{boundary}--\r\n"
        )
    else:
        body += "Content-Type: text/plain\r\n\r\nnothing\r\n--" + boundary + "--\r\n"
    payload = {
        "context": {"stage": "data", "sasl": {"login": login} if login else None},
        "envelope": {
            "from": {"address": login or "x@y.test"},
            "to": [{"address": a} for a in (envelope or ["voicemail@d.test"])],
        },
        "message": {
            "headers": [
                ["From", f" {login}\r\n"],
                ["To", f" {to}\r\n"],
                ["Subject", " =?utf-8?q?R=C3=A9ponse?=\r\n"],
                ["Content-Type", f' multipart/mixed;\r\n boundary="{boundary}"\r\n'],
            ],
            "contents": body,
            "size": len(body),
        },
    }
    return payload


class HookTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeCuc()
        self.addCleanup(self.server.close)
        self.alice = self.server.add_user("alice", "1001", "alice@d.test")
        self.bob = self.server.add_user("bob", "1002", "bob@d.test")
        self.hook = self.make_hook()

    def make_hook(self, **overrides):
        config = Config(
            cuc_url=self.server.url,
            cuc_user="svc-bridge",
            cuc_password="test-only",
            stalwart_url="http://unused",
            stalwart_api_key="unused",
            voicemail_address="voicemail@d.test",
            **overrides,
        )
        client = CucClient(config.cuc_url, config.cuc_user, config.cuc_password, HttpClient(timeout=5))
        return MtaHook(config, client)

    def test_voice_message_is_sent_and_removed_from_delivery(self):
        reply = self.hook.handle(hook_payload(pcm_wav()))
        self.assertEqual(
            reply,
            {
                "action": "accept",
                "modifications": [{"type": "deleteRecipient", "value": "voicemail@d.test"}],
            },
        )
        sent = self.server.sent[0]
        self.assertEqual((sent["sender"], sent["recipient"]), (self.alice, self.bob))
        self.assertEqual(sent["message"]["Subject"], "Réponse")
        self.assertEqual(audio.parse_wav(sent["audio"]).format_tag, audio.FORMAT_MULAW)

    def test_two_extensions_get_one_copy_each(self):
        self.server.add_user("carol", "1003", "carol@d.test")
        self.hook.handle(hook_payload(pcm_wav(), "voicemail+1002@d.test, voicemail+1003@d.test"))
        self.assertEqual(len(self.server.sent), 2)

    def test_ordinary_mail_is_left_alone(self):
        payload = hook_payload(pcm_wav(), "bob@d.test", envelope=["bob@d.test"])
        self.assertEqual(self.hook.handle(payload), {"action": "accept"})
        self.assertEqual(self.server.sent, [])

    def test_forged_to_header_without_the_envelope_recipient_is_ignored(self):
        payload = hook_payload(pcm_wav(), envelope=["bob@d.test"])
        self.assertEqual(self.hook.handle(payload), {"action": "accept"})
        self.assertEqual(self.server.sent, [])

    def test_unauthenticated_mail_is_never_sent(self):
        self.assertEqual(self.hook.handle(hook_payload(pcm_wav(), login=None)), {"action": "accept"})
        self.assertEqual(self.server.sent, [])

    def test_no_attachment_is_a_readable_rejection(self):
        reply = self.hook.handle(hook_payload())
        self.assertEqual(reply["action"], "reject")
        self.assertEqual(reply["response"]["status"], 550)
        self.assertIn("WAV", reply["response"]["message"])

    def test_unknown_extension_is_rejected(self):
        reply = self.hook.handle(hook_payload(pcm_wav(), "voicemail+9999@d.test"))
        self.assertIn("9999", reply["response"]["message"])

    def test_sender_without_cuc_user_is_rejected(self):
        reply = self.hook.handle(hook_payload(pcm_wav(), login="stranger@d.test"))
        self.assertEqual(reply["action"], "reject")
        self.assertEqual(self.server.sent, [])

    def test_same_alias_on_another_domain_cannot_send(self):
        reply = self.hook.handle(hook_payload(pcm_wav(), login="alice@other.test"))
        self.assertEqual(reply["action"], "reject")
        self.assertEqual(self.server.sent, [])

    def test_alias_taken_over_by_user_map_cannot_send(self):
        hook = self.make_hook(user_map={"alice": "a.martin@d.test"})
        reply = hook.handle(hook_payload(pcm_wav(), login="alice@d.test"))
        self.assertEqual(reply["action"], "reject")
        self.assertEqual(self.server.sent, [])

    def test_alias_fallback_needs_the_default_domain(self):
        self.server.users[self.alice]["EmailAddress"] = ""
        hook = self.make_hook(default_domain="d.test")
        self.assertEqual(hook.handle(hook_payload(pcm_wav()))["action"], "accept")
        other = hook.handle(hook_payload(pcm_wav(), login="alice@other.test"))
        self.assertEqual(other["action"], "reject")

    def test_one_bad_extension_sends_nothing(self):
        reply = self.hook.handle(
            hook_payload(pcm_wav(), "voicemail+1002@d.test, voicemail+9999@d.test")
        )
        self.assertEqual(reply["action"], "reject")
        self.assertEqual(self.server.sent, [])

    def test_failure_after_a_first_delivery_is_permanent(self):
        self.server.add_user("carol", "1003", "carol@d.test")
        original = self.server._send_message
        calls = []

        def fail_second(handler, query, body):
            calls.append(1)
            if len(calls) == 2:
                handler._send(503)
            else:
                original(handler, query, body)

        self.server._send_message = fail_second
        reply = self.hook.handle(
            hook_payload(pcm_wav(), "voicemail+1002@d.test, voicemail+1003@d.test")
        )
        self.assertEqual(reply["response"]["status"], 550)
        self.assertIn("1002", reply["response"]["message"])
        self.assertEqual(len(self.server.sent), 1)

    def test_user_map_finds_the_sender(self):
        hook = self.make_hook(user_map={"alice": "a.martin@d.test"})
        reply = hook.handle(hook_payload(pcm_wav(), login="a.martin@d.test"))
        self.assertEqual(reply["action"], "accept")

    def test_tiny_file_claiming_a_huge_length_is_refused_before_decoding(self):
        data = bytearray(pcm_wav(8000, 1, 1, 8))
        data[24:28] = (1).to_bytes(4, "little")  # 8000 samples at 1 Hz
        data[28:32] = (1).to_bytes(4, "little")
        with mock.patch("ciscoumb.bridge.audio.to_mulaw_8k") as convert:
            reply = self.hook.handle(hook_payload(bytes(data)))
        self.assertEqual(reply["response"]["status"], 550)
        self.assertIn("10 minutes", reply["response"]["message"])
        convert.assert_not_called()

    def test_g711_with_a_false_sample_size_cannot_dodge_the_limit(self):
        data = bytearray(mulaw_wav(1))
        data[24:28] = (1).to_bytes(4, "little")
        data[34:36] = (16).to_bytes(2, "little")
        with mock.patch("ciscoumb.bridge.audio.to_mulaw_8k") as convert:
            reply = self.hook.handle(hook_payload(bytes(data)))
        self.assertEqual(reply["response"]["status"], 550)
        convert.assert_not_called()

    def test_a_wav_with_no_samples_is_refused(self):
        reply = self.hook.handle(hook_payload(mulaw_wav(0)))
        self.assertEqual(reply["response"]["status"], 550)
        self.assertEqual(self.server.sent, [])

    def test_waiting_for_a_turn_stops_at_the_budget(self):
        self.assertTrue(hook_module._conversion.acquire(blocking=False))
        self.addCleanup(hook_module._conversion.release)
        with mock.patch("ciscoumb.bridge.hook.SEND_BUDGET_SECONDS", 0.05), mock.patch(
            "ciscoumb.bridge.audio.to_mulaw_8k"
        ) as convert:
            reply = self.hook.handle(hook_payload(pcm_wav()))
        self.assertEqual(reply["response"]["status"], 451)
        convert.assert_not_called()

    def test_a_to_header_that_overflows_the_parser_gets_an_answer(self):
        nested = "(" * 5000 + ")" * 5000 + " voicemail+1002@d.test"
        reply = self.hook.handle(hook_payload(pcm_wav(), nested))
        self.assertEqual(reply["response"]["status"], 451)

    def test_oversized_file_is_refused_before_decoding(self):
        with mock.patch("ciscoumb.bridge.hook.MAX_WAV_BYTES", 1000), mock.patch(
            "ciscoumb.bridge.audio.to_mulaw_8k"
        ) as convert:
            reply = self.hook.handle(hook_payload(pcm_wav()))
        self.assertIn("MB", reply["response"]["message"])
        convert.assert_not_called()

    def test_sender_is_checked_before_any_decoding(self):
        with mock.patch("ciscoumb.bridge.audio.to_mulaw_8k") as convert:
            reply = self.hook.handle(hook_payload(pcm_wav(), login="stranger@d.test"))
        self.assertEqual(reply["action"], "reject")
        convert.assert_not_called()

    def test_running_out_of_time_after_a_first_delivery_is_permanent(self):
        self.server.add_user("carol", "1003", "carol@d.test")
        original = self.server._send_message

        def spend_the_budget(handler, query, body):
            monotonic = time.monotonic() + 1000
            self.addCleanup(patcher.stop)
            patcher.start().return_value = monotonic
            original(handler, query, body)

        patcher = mock.patch("ciscoumb.bridge.hook.time.monotonic")
        self.server._send_message = spend_the_budget
        reply = self.hook.handle(
            hook_payload(pcm_wav(), "voicemail+1002@d.test, voicemail+1003@d.test")
        )
        self.assertEqual(reply["response"]["status"], 550)
        self.assertEqual(len(self.server.sent), 1)

    def test_unexpected_error_still_answers_the_sender(self):
        with mock.patch("ciscoumb.bridge.hook.find_wav", side_effect=RuntimeError("boom")):
            reply = self.hook.handle(hook_payload(pcm_wav()))
        self.assertEqual(reply["response"]["status"], 451)
        self.assertNotIn("boom", reply["response"]["message"])

    def test_unusable_wav_is_rejected(self):
        reply = self.hook.handle(hook_payload(b"RIFFxxxxWAVEnot really"))
        self.assertEqual(reply["response"]["status"], 550)

    def test_cuc_failure_asks_the_sender_to_retry(self):
        self.server.fail[("POST", "/vmrest/messages")] = 503
        reply = self.hook.handle(hook_payload(pcm_wav()))
        self.assertEqual(reply["response"]["status"], 451)

    def test_find_wav_by_file_name(self):
        payload = hook_payload(pcm_wav())
        payload["message"]["contents"] = payload["message"]["contents"].replace(
            'audio/wav; name="m.wav"', "application/octet-stream"
        )
        self.assertEqual(find_wav(payload["message"]), pcm_wav())


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cuc = FakeCuc()
        self.addCleanup(self.cuc.close)
        self.alice = self.cuc.add_user("alice", "1001", "alice@d.test")
        self.cuc.add_user("bob", "1002", "bob@d.test")
        config = Config(
            cuc_url=self.cuc.url,
            cuc_user="svc-bridge",
            cuc_password="test-only",
            stalwart_url="http://unused",
            stalwart_api_key="unused",
            voicemail_address="voicemail@d.test",
            listen_host="127.0.0.1",
            listen_port=0,
            hook_token="hook-secret",
            cuni_secret="cuni-secret",
        )
        client = CucClient(config.cuc_url, config.cuc_user, config.cuc_password, HttpClient(timeout=5))
        self.store = Store(os.path.join(self.tmp.name, "s.sqlite3"))
        self.addCleanup(self.store.close)
        self.bridge = Bridge(config, client, None, self.store)
        self.server = build_server(config, self.bridge, MtaHook(config, client))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def post(self, path, body=b"{}", headers=None):
        request = urllib.request.Request(self.base + path, body, headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_health_is_503_until_the_first_pass(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.base + "/health", timeout=5)
        self.assertEqual(caught.exception.code, 503)
        self.bridge.last_pass = 1.0
        self.bridge.directory_ok = True
        with urllib.request.urlopen(self.base + "/health", timeout=5) as reply:
            self.assertEqual(json.load(reply)["status"], "ok")

    def test_health_is_503_while_the_directory_fails(self):
        self.bridge.last_pass = 1.0
        self.bridge.directory_ok = False
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.base + "/health", timeout=5)
        self.assertEqual(caught.exception.code, 503)
        caught.exception.close()

    def test_cuni_callback_wakes_the_user(self):
        status, _ = self.post("/cuni/cuni-secret", CuniTests.SAMPLE)
        self.assertEqual(status, 200)
        self.assertIn("abell", self.bridge._woken)

    def test_cuni_callback_wrong_secret_is_404(self):
        self.assertEqual(self.post("/cuni/wrong", CuniTests.SAMPLE)[0], 404)
        self.assertEqual(self.bridge._woken, set())

    def test_cuni_garbage_is_acknowledged_and_ignored(self):
        self.assertEqual(self.post("/cuni/cuni-secret", b"nope")[0], 200)

    def test_hook_needs_the_token(self):
        self.assertEqual(self.post("/hook")[0], 403)
        self.assertEqual(self.post("/hook", b"{}", {"X-Bridge-Token": "bad"})[0], 403)

    def test_hook_is_closed_when_no_token_is_set(self):
        handler = self.server.RequestHandlerClass
        original = handler.config
        handler.config = Config(**{**vars(original), "hook_token": ""})
        self.addCleanup(setattr, handler, "config", original)
        self.assertEqual(self.post("/hook", b"{}", {"X-Bridge-Token": ""})[0], 403)

    def test_hook_returns_the_decision(self):
        body = json.dumps(hook_payload(pcm_wav(), "voicemail+1002@d.test", "alice@d.test")).encode()
        status, reply = self.post("/hook", body, {"X-Bridge-Token": "hook-secret"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply)["action"], "accept")
        self.assertEqual(len(self.cuc.sent), 1)

    def test_oversized_hook_request_gets_a_readable_rejection(self):
        with mock.patch("ciscoumb.bridge.web.MAX_HOOK_BYTES", 10):
            status, reply = self.post("/hook", b"x" * 5000, {"X-Bridge-Token": "hook-secret"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply)["response"]["status"], 552)

    def test_large_requests_take_turns(self):
        self.assertTrue(web_module._large_request.acquire(blocking=False))
        self.addCleanup(web_module._large_request.release)
        with mock.patch("ciscoumb.bridge.web.LARGE_HOOK_BYTES", 10):
            status, reply = self.post("/hook", b"x" * 5000, {"X-Bridge-Token": "hook-secret"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply)["response"]["status"], 451)

    def test_a_large_request_gives_its_turn_back(self):
        body = json.dumps(hook_payload(pcm_wav(), "bob@d.test", envelope=["bob@d.test"])).encode()
        with mock.patch("ciscoumb.bridge.web.LARGE_HOOK_BYTES", 10):
            for _ in range(2):
                reply = self.post("/hook", body, {"X-Bridge-Token": "hook-secret"})[1]
                self.assertEqual(json.loads(reply), {"action": "accept"})

    def test_hook_refuses_json_that_is_not_an_object(self):
        self.assertEqual(self.post("/hook", b"[1]", {"X-Bridge-Token": "hook-secret"})[0], 400)

    def test_trickling_client_is_cut_off(self):
        with mock.patch("ciscoumb.bridge.web.CONNECTION_SECONDS", 0.3):
            with socket.create_connection(self.server.server_address, timeout=5) as client:
                client.sendall(b"G")
                self.assertEqual(client.recv(10), b"")

    def test_health_says_nothing_about_users_or_hosts(self):
        self.bridge.last_pass = 1.0
        self.bridge.last_error = "alice: GET http://cuc.internal/x failed"
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.bridge.pass_failures = 1
            urllib.request.urlopen(self.base + "/health", timeout=5)
        body = caught.exception.read().decode()
        caught.exception.close()
        self.assertNotIn("alice", body)
        self.assertNotIn("internal", body)

    def test_malformed_request_is_answered_without_a_crash(self):
        with socket.create_connection(self.server.server_address, timeout=5) as client:
            client.sendall(b"GET / NOTHTTP\r\n\r\n")
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
        self.assertIn(b"400", reply)

    def test_idle_client_is_dropped(self):
        handler = self.server.RequestHandlerClass
        original = handler.timeout
        handler.timeout = 0.2
        self.addCleanup(setattr, handler, "timeout", original)
        with socket.create_connection(self.server.server_address, timeout=5) as client:
            self.assertEqual(client.recv(10), b"")

    def test_hook_refuses_invalid_json(self):
        self.assertEqual(self.post("/hook", b"nope", {"X-Bridge-Token": "hook-secret"})[0], 400)

    def test_unknown_paths_are_404(self):
        self.assertEqual(self.post("/other")[0], 404)


class ConfigTests(unittest.TestCase):
    BASE = {
        "CUC_URL": "https://cuc.test/",
        "CUC_USER": "svc",
        "CUC_PASSWORD": "x",
        "STALWART_URL": "https://mail.test/",
        "STALWART_API_KEY": "k",
        "VOICEMAIL_ADDRESS": "Voicemail@D.test",
    }

    def test_defaults(self):
        config = load_config(self.BASE)
        self.assertEqual(config.cuc_url, "https://cuc.test")
        self.assertEqual(config.voicemail_address, "voicemail@d.test")
        self.assertEqual(config.default_domain, "d.test")
        self.assertEqual((config.voicemail_local, config.voicemail_domain), ("voicemail", "d.test"))
        self.assertTrue(config.cuc_verify_tls)

    def test_missing_value_is_named(self):
        env = dict(self.BASE)
        del env["CUC_URL"]
        with self.assertRaisesRegex(ConfigError, "CUC_URL"):
            load_config(env)

    def test_secret_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("from-file\n")
            env = {k: v for k, v in self.BASE.items() if k != "CUC_PASSWORD"}
            env["CUC_PASSWORD_FILE"] = path
            self.assertEqual(load_config(env).cuc_password, "from-file")

    def test_lists_and_maps(self):
        config = load_config(
            {**self.BASE, "SYNC_USERS": "Alice, bob", "USER_MAP": "alice=A@D.test"}
        )
        self.assertEqual(config.sync_users, ("alice", "bob"))
        self.assertEqual(config.user_map, {"alice": "a@d.test"})

    def test_bad_values_are_refused(self):
        for extra in (
            {"USER_MAP": "nonsense"},
            {"POLL_SECONDS": "0"},
            {"POLL_SECONDS": "soon"},
            {"AUDIO_FORMAT": "flac"},
            {"CUC_VERIFY_TLS": "maybe"},
        ):
            with self.subTest(extra), self.assertRaises(ConfigError):
                load_config({**self.BASE, **extra})

    def test_secret_split_over_two_lines_is_refused_without_quoting_it(self):
        with self.assertRaises(ConfigError) as caught:
            load_config({**self.BASE, "STALWART_API_KEY": "abc\ndef"})
        self.assertNotIn("abc", str(caught.exception))

    def test_secret_file_that_is_not_utf8_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s")
            with open(path, "wb") as handle:
                handle.write(b"caf\xe9")
            env = {k: v for k, v in self.BASE.items() if k != "CUC_PASSWORD"}
            env["CUC_PASSWORD_FILE"] = path
            with self.assertRaises(ConfigError) as caught:
                load_config(env)
        self.assertNotIn("xe9", str(caught.exception))

    def test_missing_ca_file_is_a_config_error(self):
        with self.assertRaisesRegex(ConfigError, "CUC_CA_FILE"):
            load_config({**self.BASE, "CUC_CA_FILE": "/nonexistent/ca.pem"})

    def test_optional_secret_file_may_be_absent(self):
        env = {**self.BASE, "HOOK_TOKEN_FILE": "/nonexistent/hook_token"}
        self.assertEqual(load_config(env).hook_token, "")

    def test_required_secret_file_must_exist(self):
        env = {k: v for k, v in self.BASE.items() if k != "CUC_PASSWORD"}
        env["CUC_PASSWORD_FILE"] = "/nonexistent/cuc_password"
        with self.assertRaisesRegex(ConfigError, "CUC_PASSWORD_FILE"):
            load_config(env)

    def test_cuni_needs_a_secret(self):
        with self.assertRaisesRegex(ConfigError, "CUNI_SECRET"):
            load_config({**self.BASE, "CUNI_CALLBACK_URL": "http://h/cuni/x"})


class SubscriberTests(unittest.TestCase):
    def test_more_users_than_cuni_allows_subscribes_once(self):
        server = FakeCuc()
        self.addCleanup(server.close)
        client = CucClient(server.url, "svc-bridge", "test-only", HttpClient(timeout=5))
        config = Config(
            cuc_url=server.url,
            cuc_user="svc-bridge",
            cuc_password="test-only",
            stalwart_url="http://unused",
            stalwart_api_key="unused",
            voicemail_address="voicemail@d.test",
            cuni_callback_url="http://h/cuni/s",
        )
        users = [CucUser(f"u{i}", f"user{i:04}", "", "", "") for i in range(600)]
        bridge = mock.Mock(mailboxes={u.alias: mock.Mock(user=u) for u in users})
        subscriber = Subscriber(config, client, bridge, threading.Event())
        self.assertTrue(subscriber.renew())
        self.assertEqual(len(server.subscriptions[0]["users"]), 500)
        self.assertEqual(subscriber._aliases(), subscriber.last_aliases)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.cuc = FakeCuc()
        self.addCleanup(self.cuc.close)
        self.alice = self.cuc.add_user("alice", "1001", "alice@d.test")
        self.mail = FakeMail()
        self.mail.add_account("alice@d.test")
        self.config = Config(
            cuc_url=self.cuc.url,
            cuc_user="svc-bridge",
            cuc_password="test-only",
            stalwart_url="http://unused",
            stalwart_api_key="unused",
            voicemail_address="voicemail@d.test",
        )
        self.client = CucClient(self.cuc.url, "svc-bridge", "test-only", HttpClient(timeout=5))

    def run_check(self, alias="alice", toggle=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch("time.sleep"):
            code = check(self.config, self.client, self.mail, alias, toggle)
        return code, output.getvalue()

    def test_passes_with_an_empty_inbox(self):
        code, output = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn("0 voice messages", output)

    def test_reports_the_audio_format(self):
        self.cuc.add_message(self.alice)
        code, output = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn("mu-law, 8000 Hz", output)

    def test_unknown_alias_fails(self):
        self.assertEqual(self.run_check("nobody")[0], 1)

    def test_missing_mailbox_fails_with_advice(self):
        self.cuc.add_user("bob", "1002", "bob@d.test")
        code, output = self.run_check("bob")
        self.assertEqual(code, 1)
        self.assertIn("USER_MAP", output)

    def test_read_only_by_default(self):
        self.cuc.add_message(self.alice)
        self.run_check()
        self.assertFalse(self.cuc.calls("PUT", "/vmrest/"))

    def test_toggle_read_restores_the_message(self):
        key = self.cuc.add_message(self.alice)
        code, output = self.run_check(toggle=True)
        self.assertEqual(code, 0)
        self.assertIn("Read = True", output)
        self.assertEqual(self.cuc.messages[self.alice][key]["Read"], "false")

    def test_toggle_read_detects_a_put_that_does_nothing(self):
        self.cuc.add_message(self.alice)
        original = self.cuc._message

        def ignore_put(handler, method, path, query, body):
            if method == "PUT":
                handler._send(204)
            else:
                original(handler, method, path, query, body)

        self.cuc._message = ignore_put
        code, output = self.run_check(toggle=True)
        self.assertEqual(code, 1)
        self.assertIn("did not change", output)


if __name__ == "__main__":
    unittest.main()
