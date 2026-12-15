"""Sync scenarios. They run against the in-memory mailbox and, when configured,
against a real Stalwart server (see test_live_stalwart.py)."""

from __future__ import annotations

import os
import tempfile

from ciscoumb.bridge import audio
from ciscoumb.bridge.config import Config
from ciscoumb.bridge.cuc import CucClient
from ciscoumb.bridge.httpc import HttpClient
from ciscoumb.bridge.store import Store
from ciscoumb.bridge.sync import Bridge

from .fake_cuc import FakeCuc


class ScenarioBase:
    """Subclasses provide the mailbox side: the methods at the end of this class."""

    domain = "vmbridge.test"
    alias = "alice"
    address = "alice@vmbridge.test"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cuc_server = FakeCuc()
        self.addCleanup(self.cuc_server.close)
        self.user_id = self.cuc_server.add_user(self.alias, "1001", self.address, "Alice Martin")
        self.prepare_mail()
        self.bridge = self.make_bridge()
        self.bridge.refresh_mailboxes()
        self.box = self.bridge.mailboxes[self.alias]

    def make_config(self, **overrides):
        settings = dict(
            cuc_url=self.cuc_server.url,
            cuc_user="svc-bridge",
            cuc_password="test-only",
            stalwart_url="http://unused",
            stalwart_api_key="unused",
            voicemail_address=f"voicemail@{self.domain}",
            db_path=os.path.join(self.tmp.name, "bridge.sqlite3"),
            sync_users=(self.alias,),
            default_domain=self.domain,
            cuc_poll_seconds=0,
        )
        settings.update(overrides)
        return Config(**settings)

    def make_bridge(self, **overrides):
        config = self.make_config(**overrides)
        client = CucClient(
            config.cuc_url, config.cuc_user, config.cuc_password, HttpClient(timeout=5)
        )
        store = Store(config.db_path)
        self.addCleanup(store.close)
        return Bridge(config, client, self.mail, store)

    def run_pass(self, count=1):
        for _ in range(count):
            self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 0, self.bridge.last_error)

    def only_email(self):
        ids = self.voicemails()
        self.assertEqual(len(ids), 1)
        return ids[0]

    def key_of(self, cuc_key):
        return self.bridge.store.links(self.user_id)[cuc_key]

    # --- new messages ---

    def test_new_voicemail_arrives_with_playable_audio(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        mail = self.message(email_id)
        self.assertIn("0612345678", str(mail["From"]))
        self.assertEqual(mail["Subject"], "Message from outside (0612345678)")
        wav = next(mail.iter_attachments()).get_content()
        self.assertEqual(audio.parse_wav(wav).format_tag, audio.FORMAT_PCM)
        self.assertFalse(self.is_seen(email_id))
        self.assertTrue(self.cuc_server.mwi(self.user_id))

    def test_read_voicemail_arrives_seen(self):
        self.cuc_server.add_message(self.user_id, Read="true")
        self.run_pass()
        self.assertTrue(self.is_seen(self.only_email()))

    def test_second_pass_does_not_duplicate(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass(3)
        self.only_email()

    def test_internal_caller_gets_voice_reply_address(self):
        self.cuc_server.add_message(
            self.user_id,
            FromSub="true",
            CallerId={"CallerNumber": "1002", "CallerName": "Bob"},
        )
        self.run_pass()
        mail = self.message(self.only_email())
        self.assertEqual(str(mail["Reply-To"]), f"voicemail+1002@{self.domain}")

    def test_secure_message_is_a_decoy_without_audio(self):
        self.cuc_server.add_message(self.user_id, Secure="true")
        self.run_pass()
        mail = self.message(self.only_email())
        self.assertEqual(list(mail.iter_attachments()), [])
        self.assertFalse(self.cuc_server.calls("GET", "attachments"))

    def test_private_message_is_a_decoy_by_default(self):
        self.cuc_server.add_message(self.user_id, Sensitivity="Private")
        self.run_pass()
        self.assertEqual(list(self.message(self.only_email()).iter_attachments()), [])

    def test_confidential_and_personal_messages_are_decoys_too(self):
        self.cuc_server.add_message(self.user_id, Sensitivity="Confidential")
        self.cuc_server.add_message(self.user_id, Sensitivity="Personal")
        self.run_pass()
        for email_id in self.voicemails():
            self.assertEqual(list(self.message(email_id).iter_attachments()), [])
        self.assertFalse(self.cuc_server.calls("GET", "attachments"))

    def test_message_without_a_sensitivity_is_a_decoy(self):
        key = self.cuc_server.add_message(self.user_id)
        del self.cuc_server.messages[self.user_id][key]["Sensitivity"]
        self.run_pass()
        self.assertEqual(list(self.message(self.only_email()).iter_attachments()), [])

    def test_sensitivity_left_out_of_the_listing_comes_from_the_message(self):
        self.cuc_server.add_message(self.user_id, ListOmit=("Sensitivity",))
        self.run_pass()
        self.assertEqual(len(list(self.message(self.only_email()).iter_attachments())), 1)

    def test_hostile_caller_id_still_imports_on_one_line(self):
        for name in (
            "=?utf-8?q?a=0D=0AX:_y?=",
            "a\x0bb",
            "a\x0cb",
            "a\x1cb",
            "a\x85b",
            "a\u2028b",
            "a\r\nBcc: x@y.test",
        ):
            self.cuc_server.add_message(
                self.user_id,
                Subject="",
                CallerId={"CallerNumber": "1", "CallerName": name},
            )
        self.cuc_server.add_message(self.user_id, Subject="a\x0bb\u2028c")
        self.run_pass()
        emails = self.voicemails()
        self.assertEqual(len(emails), 8)
        for email_id in emails:
            mail = self.message(email_id)
            self.assertIsNone(mail["Bcc"])
            self.assertIsNone(mail["X"])

    def test_reply_goes_to_the_sender_not_the_phone_they_used(self):
        self.cuc_server.add_message(
            self.user_id,
            FromSub="true",
            From={"DtmfAccessId": "1002"},
            CallerId={"CallerNumber": "1500", "CallerName": "Bob"},
        )
        self.run_pass()
        mail = self.message(self.only_email())
        self.assertEqual(str(mail["Reply-To"]), f"voicemail+1002@{self.domain}")

    def test_dispatch_message_is_skipped(self):
        self.cuc_server.add_message(self.user_id, Dispatch="true")
        self.run_pass()
        self.assertEqual(self.voicemails(), [])

    # --- read state ---

    def test_heard_on_phone_marks_email_seen(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.cuc_server.messages[self.user_id][key]["Read"] = "true"
        self.run_pass()
        self.assertTrue(self.is_seen(self.only_email()))

    def test_read_in_mail_clears_the_lamp(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.user_marks_seen(self.only_email(), True)
        self.run_pass()
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["Read"], "true")
        self.assertFalse(self.cuc_server.mwi(self.user_id))

    def test_unread_in_mail_lights_the_lamp_again(self):
        self.cuc_server.add_message(self.user_id, Read="true")
        self.run_pass()
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        self.user_marks_seen(self.only_email(), False)
        self.run_pass()
        self.assertTrue(self.cuc_server.mwi(self.user_id))

    def test_a_change_is_pushed_only_once(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_marks_seen(self.only_email(), True)
        self.run_pass(4)
        self.assertEqual(len(self.cuc_server.calls("PUT", "/vmrest/messages/")), 1)

    def test_read_on_both_sides_at_once_is_not_a_conflict(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_marks_seen(self.only_email(), True)
        self.cuc_server.messages[self.user_id][key]["Read"] = "true"
        self.run_pass()
        self.assertTrue(self.is_seen(self.only_email()))
        self.assertFalse(self.cuc_server.calls("PUT", "/vmrest/messages/"))

    def test_after_reading_on_both_sides_marking_unread_sticks(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_marks_seen(email_id, True)
        self.cuc_server.messages[self.user_id][key]["Read"] = "true"
        self.run_pass()
        self.user_marks_seen(email_id, False)
        self.run_pass(2)
        self.assertFalse(self.is_seen(email_id))
        self.assertTrue(self.cuc_server.mwi(self.user_id))

    def test_after_reading_on_both_sides_unread_on_the_phone_sticks(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_marks_seen(email_id, True)
        message = self.cuc_server.messages[self.user_id][key]
        message["Read"] = "true"
        self.run_pass()
        message["Read"] = "false"
        self.run_pass(2)
        self.assertEqual(message["Read"], "false")
        self.assertFalse(self.is_seen(email_id))

    # --- deletes ---

    def test_after_deleting_on_both_sides_undelete_on_the_phone_sticks(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        self.user_trashes(email_id)
        message["folder"] = "deleted"
        self.run_pass(3)
        message["folder"] = "inbox"
        self.run_pass(3)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.in_trash(email_id))

    def test_delete_on_phone_moves_email_to_trash_after_two_listings(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.cuc_server.messages[self.user_id][key]["folder"] = "deleted"
        self.run_pass()
        self.assertFalse(self.in_trash(email_id))
        self.run_pass()
        self.assertTrue(self.in_trash(email_id))

    def test_one_empty_listing_changes_nothing(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass()
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertFalse(self.in_trash(email_id))

    def test_destroyed_email_then_one_bad_listing_still_deletes_on_cuc(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_destroys(self.only_email())
        self.run_pass()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "elsewhere"
        self.run_pass()
        self.assertFalse(self.cuc_server.calls("DELETE", "/vmrest/messages/"))
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertEqual(message["folder"], "deleted")

    def test_undelete_after_trash_was_emptied_brings_a_new_email(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertTrue(self.in_trash(email_id))
        self.user_destroys(email_id)
        self.run_pass(2)
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertNotEqual(self.only_email(), email_id)

    def test_trash_in_mail_deletes_softly_on_cuc(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_trashes(self.only_email())
        self.run_pass()
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        call = self.cuc_server.calls("DELETE", "/vmrest/messages/")[0]
        self.assertEqual(call[2]["harddelete"], "false")

    def test_destroyed_in_mail_deletes_on_cuc_and_stops_tracking(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_destroys(self.only_email())
        self.run_pass(2)
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")
        self.assertTrue(self.key_of(key).detached)

    def test_undelete_on_phone_returns_email_to_inbox(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertTrue(self.in_trash(email_id))
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertFalse(self.in_trash(email_id))

    def test_message_still_listed_just_after_delete_stays_in_trash(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_trashes(email_id)
        self.run_pass()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "inbox"
        self.run_pass()
        message["folder"] = "deleted"
        self.run_pass()
        self.assertTrue(self.in_trash(email_id))

    def trashed_voicemail(self, **fields):
        key = self.cuc_server.add_message(self.user_id, **fields)
        self.run_pass()
        email_id = self.only_email()
        self.user_trashes(email_id)
        self.run_pass(2)
        return key, email_id, self.cuc_server.messages[self.user_id][key]

    def test_restored_from_trash_in_mail_undeletes_and_lights_the_lamp(self):
        key, email_id, message = self.trashed_voicemail()
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.assertFalse(self.in_trash(email_id))
        self.assertFalse(self.is_seen(email_id))
        link = self.key_of(key)
        self.assertFalse(link.detached or link.deleted)
        call = self.cuc_server.calls("POST", key)[0]
        self.assertEqual(call[2]["method"], "undelete")
        self.assertEqual(len(self.cuc_server.calls("POST", key)), 1)

    def test_restored_read_email_keeps_the_lamp_off(self):
        _, email_id, message = self.trashed_voicemail(Read="true")
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        self.assertTrue(self.is_seen(email_id))

    def test_read_in_trash_then_restored_stays_read(self):
        _, email_id, message = self.trashed_voicemail()
        self.user_marks_seen(email_id, True)
        self.run_pass(2)
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["Read"], "true")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        self.assertTrue(self.is_seen(email_id))

    def test_unread_email_wins_over_a_message_heard_before_its_delete(self):
        _, email_id, message = self.trashed_voicemail()
        message["Read"] = "true"
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["Read"], "false")
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.assertFalse(self.is_seen(email_id))

    def test_deleted_on_the_phone_then_restored_in_mail(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertTrue(self.in_trash(email_id))
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.in_trash(email_id))

    def test_a_restored_message_can_be_deleted_and_restored_again(self):
        _, email_id, message = self.trashed_voicemail()
        for _ in range(2):
            self.user_restores(email_id)
            self.run_pass(2)
            self.assertEqual(message["folder"], "inbox")
            self.user_trashes(email_id)
            self.run_pass(2)
            self.assertEqual(message["folder"], "deleted")

    def test_read_sync_works_after_a_restore(self):
        _, email_id, message = self.trashed_voicemail()
        self.user_restores(email_id)
        self.run_pass(2)
        self.user_marks_seen(email_id, True)
        self.run_pass()
        self.assertEqual(message["Read"], "true")
        self.assertFalse(self.cuc_server.mwi(self.user_id))

    def test_restore_of_a_purged_message_stays_pending_until_trashed_again(self):
        key, email_id, _ = self.trashed_voicemail()
        del self.cuc_server.messages[self.user_id][key]
        self.user_restores(email_id)
        self.run_pass(3)
        self.assertFalse(self.in_trash(email_id))
        self.assertFalse(self.key_of(key).detached)
        self.assertFalse(self.cuc_server.calls("POST", key))
        self.user_trashes(email_id)
        self.run_pass()
        looks = len(self.cuc_server.calls("GET", "/folders/deleted/messages"))
        self.run_pass(2)
        self.assertEqual(len(self.cuc_server.calls("GET", "/folders/deleted/messages")), looks)

    def test_many_restores_read_deleted_items_once(self):
        keys = [self.cuc_server.add_message(self.user_id) for _ in range(3)]
        self.run_pass()
        emails = self.voicemails()
        for email_id in emails:
            self.user_trashes(email_id)
        self.run_pass(2)
        for email_id in emails:
            self.user_restores(email_id)
        self.run_pass()
        self.assertEqual(len(self.cuc_server.calls("GET", "/folders/deleted/messages")), 1)
        for key in keys:
            self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "inbox")

    def test_a_stale_listing_then_an_empty_deleted_items_reply_does_not_split(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_trashes(email_id)
        self.run_pass()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "inbox"
        self.run_pass()
        self.user_restores(email_id)
        message["folder"] = "elsewhere"
        self.run_pass()
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.key_of(key).detached)

    def test_opening_the_email_right_after_a_restore_sticks(self):
        _, email_id, message = self.trashed_voicemail()
        self.user_restores(email_id)
        self.run_pass()
        self.user_marks_seen(email_id, True)
        self.run_pass(2)
        self.assertEqual(message["Read"], "true")
        self.assertTrue(self.is_seen(email_id))
        self.assertFalse(self.cuc_server.mwi(self.user_id))

    def test_marking_unread_right_after_a_restore_sticks(self):
        _, email_id, message = self.trashed_voicemail(Read="true")
        self.user_restores(email_id)
        self.run_pass()
        self.user_marks_seen(email_id, False)
        self.run_pass(2)
        self.assertEqual(message["Read"], "false")
        self.assertFalse(self.is_seen(email_id))
        self.assertTrue(self.cuc_server.mwi(self.user_id))

    def test_hearing_it_on_the_phone_right_after_a_restore_sticks(self):
        _, email_id, message = self.trashed_voicemail()
        self.user_restores(email_id)
        self.run_pass()
        message["Read"] = "true"
        self.run_pass(2)
        self.assertEqual(message["Read"], "true")
        self.assertTrue(self.is_seen(email_id))

    def test_read_state_survives_a_restore_that_was_trashed_again_at_once(self):
        _, email_id, message = self.trashed_voicemail()
        self.user_restores(email_id)
        self.run_pass()
        self.user_trashes(email_id)
        self.run_pass(2)
        self.user_marks_seen(email_id, True)
        self.run_pass()
        message["folder"] = "inbox"
        self.run_pass(3)
        self.assertEqual(message["Read"], "true")
        self.assertTrue(self.is_seen(email_id))

    def test_refused_restore_stays_pending_and_is_tried_again(self):
        key, email_id, message = self.trashed_voicemail()
        self.cuc_server.fail[("POST", key)] = 400
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertFalse(self.key_of(key).detached)
        self.assertEqual(message["folder"], "deleted")
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertEqual(message["folder"], "inbox")

    def test_undelete_refused_because_the_phone_got_there_first_keeps_syncing(self):
        key, email_id, message = self.trashed_voicemail()
        self.cuc_server.fail[("POST", key)] = 400
        self.user_restores(email_id)
        self.run_pass()
        self.cuc_server.fail.clear()
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertFalse(self.key_of(key).detached or self.key_of(key).deleted)
        self.user_trashes(email_id)
        self.run_pass()
        self.assertEqual(message["folder"], "deleted")

    def test_a_pending_restore_waits_for_the_next_listing(self):
        key, email_id, _ = self.trashed_voicemail()
        del self.cuc_server.messages[self.user_id][key]
        self.bridge = self.make_bridge(cuc_poll_seconds=3600)
        self.bridge.refresh_mailboxes()
        self.run_pass()
        self.user_restores(email_id)
        self.run_pass(3)
        self.assertEqual(len(self.cuc_server.calls("GET", "/folders/deleted/messages")), 1)

    def test_a_failing_deleted_items_read_is_tried_once_per_comparison(self):
        for _ in range(3):
            self.cuc_server.add_message(self.user_id)
        self.run_pass()
        emails = self.voicemails()
        for email_id in emails:
            self.user_trashes(email_id)
        self.run_pass(2)
        self.cuc_server.fail[("GET", "/folders/deleted/messages")] = 503
        for email_id in emails:
            self.user_restores(email_id)
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertEqual(len(self.cuc_server.calls("GET", "/folders/deleted/messages")), 1)

    def test_one_empty_deleted_items_listing_keeps_the_restore_pending(self):
        key, email_id, message = self.trashed_voicemail()
        message["folder"] = "elsewhere"
        self.user_restores(email_id)
        self.run_pass()
        self.assertFalse(self.key_of(key).detached)
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.key_of(key).detached)

    def test_undelete_on_the_phone_during_a_restore_keeps_syncing(self):
        key, email_id, message = self.trashed_voicemail()
        message["folder"] = "elsewhere"
        self.user_restores(email_id)
        self.run_pass()
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertFalse(self.key_of(key).detached or self.key_of(key).deleted)
        self.assertFalse(self.cuc_server.calls("POST", key))
        self.user_marks_seen(email_id, True)
        self.run_pass()
        self.assertEqual(message["Read"], "true")

    def test_read_state_after_a_restore_does_not_wait_for_the_listing(self):
        key, email_id, message = self.trashed_voicemail()
        self.user_marks_seen(email_id, True)
        self.run_pass()
        self.bridge = self.make_bridge(cuc_poll_seconds=3600)
        self.bridge.refresh_mailboxes()
        self.run_pass()
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertEqual(message["Read"], "true")

    def test_failed_restore_is_retried(self):
        key, email_id, message = self.trashed_voicemail()
        for status in (500, 401, 403, 408, 409, 429):
            self.cuc_server.fail[("POST", key)] = status
            self.user_restores(email_id)
            self.bridge.run_pass()
            self.assertEqual(self.bridge.pass_failures, 1)
            self.assertFalse(self.key_of(key).detached)
            self.assertEqual(message["folder"], "deleted")
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertEqual(message["folder"], "inbox")

    def test_deleted_items_outage_keeps_the_restore_pending(self):
        key, email_id, message = self.trashed_voicemail()
        self.cuc_server.fail[("GET", "/folders/deleted/messages")] = 503
        self.user_restores(email_id)
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertFalse(self.key_of(key).detached)
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertEqual(message["folder"], "inbox")

    # --- failures ---

    # --- emails replaced by a mail client, as classic Outlook moves them ---

    def replaced_voicemail(self, role="trash", **fields):
        key = self.cuc_server.add_message(self.user_id, **fields)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), role)
        self.run_pass(2)
        return key, copy_id, self.cuc_server.messages[self.user_id][key]

    def test_email_replaced_into_trash_deletes_softly_and_keeps_the_pair(self):
        key, copy_id, message = self.replaced_voicemail()
        self.assertEqual(message["folder"], "deleted")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        link = self.key_of(key)
        self.assertEqual(link.email_id, copy_id)
        self.assertTrue(link.deleted)
        self.assertFalse(link.detached)

    def test_replaced_email_gets_its_keyword_back(self):
        _, copy_id, _ = self.replaced_voicemail()
        self.assertEqual(self.voicemails(), [copy_id])

    def test_email_replaced_out_of_trash_undeletes_and_lights_the_lamp(self):
        key, copy_id, message = self.replaced_voicemail()
        back_id = self.user_replaces(copy_id, "inbox")
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.assertFalse(self.is_seen(back_id))
        link = self.key_of(key)
        self.assertEqual(link.email_id, back_id)
        self.assertFalse(link.detached or link.deleted)

    def test_read_email_replaced_out_of_trash_keeps_the_lamp_off(self):
        _, copy_id, message = self.replaced_voicemail(Read="true")
        back_id = self.user_replaces(copy_id, "inbox")
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        self.assertTrue(self.is_seen(back_id))

    def test_email_replaced_into_another_folder_keeps_the_voicemail(self):
        _, copy_id, message = self.replaced_voicemail("sent")
        self.assertEqual(message["folder"], "inbox")
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.assertFalse(self.cuc_server.calls("DELETE", "/vmrest/messages/"))
        self.assertEqual(self.voicemails(), [copy_id])

    def test_read_state_follows_a_replaced_email(self):
        _, copy_id, message = self.replaced_voicemail("sent")
        self.user_marks_seen(copy_id, True)
        self.run_pass(2)
        self.assertEqual(message["Read"], "true")
        self.assertFalse(self.cuc_server.mwi(self.user_id))
        message["Read"] = "false"
        self.run_pass(2)
        self.assertFalse(self.is_seen(copy_id))

    def test_delete_on_the_phone_moves_a_replaced_email_to_trash(self):
        _, copy_id, message = self.replaced_voicemail("sent")
        message["folder"] = "deleted"
        self.run_pass(2)
        self.assertTrue(self.in_trash(copy_id))

    def test_undelete_on_the_phone_brings_back_a_replaced_email(self):
        _, copy_id, message = self.replaced_voicemail()
        message["folder"] = "inbox"
        self.run_pass(2)
        self.assertFalse(self.in_trash(copy_id))

    def test_replaced_email_can_go_back_and_forth(self):
        key, email_id, message = self.replaced_voicemail()
        for _ in range(2):
            email_id = self.user_replaces(email_id, "inbox")
            self.run_pass(2)
            self.assertEqual(message["folder"], "inbox")
            email_id = self.user_replaces(email_id, "trash")
            self.run_pass(2)
            self.assertEqual(message["folder"], "deleted")
        self.assertEqual(self.key_of(key).email_id, email_id)
        self.assertEqual(self.voicemails(), [email_id])

    def test_replaced_email_is_not_imported_again(self):
        self.replaced_voicemail("sent")
        self.run_pass(3)
        self.only_email()

    def test_database_rebuilt_after_a_replace_does_not_duplicate(self):
        key, copy_id, _ = self.replaced_voicemail("sent")
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "new.sqlite3"))
        self.bridge.refresh_mailboxes()
        self.run_pass(2)
        self.assertEqual(self.voicemails(), [copy_id])
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_database_lost_with_an_untagged_copy_does_not_duplicate(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "sent")
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "new.sqlite3"))
        self.bridge.refresh_mailboxes()
        self.run_pass(2)
        self.assertEqual(self.voicemails(), [copy_id])
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_database_lost_with_an_untagged_copy_in_trash_keeps_the_delete(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "trash")
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "new.sqlite3"))
        self.bridge.refresh_mailboxes()
        self.run_pass(3)
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")
        self.assertEqual(self.voicemails(), [copy_id])

    def test_destroyed_copy_deletes_on_cuc_and_stops_tracking(self):
        key, copy_id, message = self.replaced_voicemail("sent")
        self.user_destroys(copy_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "deleted")
        self.assertTrue(self.key_of(key).detached)

    def test_cuc_outage_changes_nothing_then_recovers(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.cuc_server.fail[("GET", "/inbox/messages")] = 503
        self.bridge.run_pass()
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertFalse(self.in_trash(email_id))
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertFalse(self.in_trash(email_id))

    def test_failed_read_update_is_retried(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_marks_seen(self.only_email(), True)
        self.cuc_server.fail[("PUT", "/vmrest/messages/")] = 500
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertFalse(self.cuc_server.mwi(self.user_id))

    def test_message_gone_from_cuc_during_read_update_is_harmless(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_marks_seen(self.only_email(), True)
        self.cuc_server.fail[("PUT", key)] = 404
        self.run_pass()
        self.assertEqual(len(self.voicemails()), 1)

    def test_lost_database_is_rebuilt_without_duplicates(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_marks_seen(email_id, True)
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "new.sqlite3"))
        self.bridge.refresh_mailboxes()
        self.run_pass(2)
        self.assertEqual(self.voicemails(), [email_id])
        self.assertFalse(self.cuc_server.mwi(self.user_id) and self.key_of(key).read)

    def test_changes_in_mail_while_the_database_was_lost_are_kept(self):
        trashed = self.cuc_server.add_message(self.user_id)
        read = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        by_key = {self.bridge.store.links(self.user_id)[k].email_id: k for k in (trashed, read)}
        for email_id, key in by_key.items():
            if key == trashed:
                self.user_trashes(email_id)
            else:
                self.user_marks_seen(email_id, True)
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "new.sqlite3"))
        self.bridge.refresh_mailboxes()
        self.run_pass(3)
        messages = self.cuc_server.messages[self.user_id]
        self.assertEqual(messages[trashed]["folder"], "deleted")
        self.assertEqual(messages[read]["Read"], "true")
        self.assertFalse(self.cuc_server.mwi(self.user_id))

    def new_bridge(self):
        self.bridge = self.make_bridge(db_path=os.path.join(self.tmp.name, "rebuilt.sqlite3"))
        self.bridge.refresh_mailboxes()

    def test_undelete_after_a_rebuild_restores_the_email(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass(2)
        self.new_bridge()
        self.run_pass(3)
        message["folder"] = "inbox"
        self.run_pass(3)
        self.assertEqual(message["folder"], "inbox")
        self.assertFalse(self.in_trash(email_id))
        self.assertFalse(self.cuc_server.calls("DELETE", "/vmrest/messages/"))

    def test_undelete_after_a_rebuild_and_emptied_trash_imports_again(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        message = self.cuc_server.messages[self.user_id][key]
        message["folder"] = "deleted"
        self.run_pass(2)
        self.new_bridge()
        self.run_pass()
        self.user_destroys(email_id)
        self.run_pass(3)
        message["folder"] = "inbox"
        self.run_pass(3)
        self.assertEqual(message["folder"], "inbox")
        self.assertNotEqual(self.only_email(), email_id)
        self.assertFalse(self.cuc_server.calls("DELETE", "/vmrest/messages/"))

    def test_restore_in_mail_after_a_rebuild_uses_the_real_message_id(self):
        key, email_id, message = self.trashed_voicemail()
        self.new_bridge()
        self.run_pass(2)
        self.user_restores(email_id)
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertTrue(self.cuc_server.calls("POST", f"/0:{key}$"))

    def test_one_bad_listing_after_a_rebuild_does_not_undo_a_delete_in_mail(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.user_trashes(email_id)
        message = self.cuc_server.messages[self.user_id][key]
        self.new_bridge()
        message["folder"] = "elsewhere"
        self.run_pass()
        message["folder"] = "inbox"
        self.run_pass(3)
        self.assertEqual(message["folder"], "deleted")
        self.assertTrue(self.in_trash(email_id))

    def test_delete_in_mail_during_an_interrupted_import_is_kept(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        store = self.bridge.store
        store.forget(self.user_id, key)
        store.begin_import(self.user_id, key, f"0:{key}", self.box.account_id)
        self.user_trashes(email_id)
        self.run_pass(3)
        self.assertTrue(self.in_trash(email_id))
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")

    def test_crash_during_import_does_not_duplicate(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        store = self.bridge.store
        store.forget(self.user_id, key)
        store.begin_import(self.user_id, key, f"0:{key}", self.box.account_id)
        self.run_pass()
        self.assertEqual(self.voicemails(), [email_id])
        self.assertEqual(self.key_of(key).email_id, email_id)

    def test_failed_import_is_retried(self):
        self.cuc_server.add_message(self.user_id)
        self.cuc_server.fail[("GET", "attachments")] = 500
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertEqual(self.voicemails(), [])
        self.cuc_server.fail.clear()
        self.run_pass()
        self.only_email()

    def test_failing_update_does_not_block_new_messages(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        first = self.only_email()
        self.user_marks_seen(first, True)
        self.cuc_server.fail[("PUT", "/vmrest/messages/")] = 403
        self.cuc_server.add_message(self.user_id)
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertEqual(len(self.voicemails()), 2)

    def test_truncated_audio_is_imported_as_it_came(self):
        key = self.cuc_server.add_message(self.user_id)
        self.cuc_server.audio[key] = b"RIFF\x10\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x07\x00"
        self.run_pass()
        attachment = next(self.message(self.only_email()).iter_attachments())
        self.assertEqual(attachment.get_content(), self.cuc_server.audio[key])

    def test_one_bad_message_does_not_block_the_next(self):
        bad = self.cuc_server.add_message(self.user_id)
        self.cuc_server.add_message(self.user_id)
        self.cuc_server.fail[("GET", f"{bad}/attachments")] = 500
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.only_email()
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertEqual(len(self.voicemails()), 2)

    # --- the mailbox side, implemented by subclasses ---

    def prepare_mail(self):
        raise NotImplementedError

    def voicemails(self):
        raise NotImplementedError

    def message(self, email_id):
        raise NotImplementedError

    def is_seen(self, email_id):
        raise NotImplementedError

    def in_trash(self, email_id):
        raise NotImplementedError

    def user_marks_seen(self, email_id, seen):
        raise NotImplementedError

    def user_trashes(self, email_id):
        raise NotImplementedError

    def user_restores(self, email_id):
        raise NotImplementedError

    def user_destroys(self, email_id):
        raise NotImplementedError

    def user_replaces(self, email_id, role):
        raise NotImplementedError
