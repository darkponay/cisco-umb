import threading
import time
import unittest

from ciscoumb.bridge.jmap import JmapError
from ciscoumb.bridge.mime import KEYWORD
from ciscoumb.bridge.sync import Plan, plan_changes

from .fake_mail import FakeMail
from .scenarios import ScenarioBase


class InMemorySync(ScenarioBase, unittest.TestCase):
    def prepare_mail(self):
        self.mail = FakeMail()
        self.account = self.mail.add_account(self.address)

    def _emails(self):
        return self.mail.accounts[self.account]["emails"]

    def voicemails(self):
        return [e for e, item in self._emails().items() if KEYWORD in item["keywords"]]

    def message(self, email_id):
        return self.mail.message(self.account, email_id)

    def is_seen(self, email_id):
        return "$seen" in self._emails()[email_id]["keywords"]

    def in_trash(self, email_id):
        return "trash" in self._emails()[email_id]["mailboxes"]

    def user_marks_seen(self, email_id, seen):
        self.mail.set_seen(self.account, email_id, seen)

    def user_trashes(self, email_id):
        self.mail.move(self.account, email_id, "trash")

    def user_restores(self, email_id):
        self.mail.move(self.account, email_id, "inbox")

    def user_destroys(self, email_id):
        self.mail.destroy(self.account, email_id)

    def user_replaces(self, email_id, role):
        copy_id = self.mail.copy(self.account, email_id, role)
        self.mail.destroy(self.account, email_id)
        return copy_id

    def detached_copy(self):
        """Replaced in a way the search missed: what emails moved by Outlook left in
        the database before the bridge could follow them."""
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "trash")
        self.mail.unsearchable.add(copy_id)
        self.run_pass(2)
        self.assertTrue(self.key_of(key).detached)
        self.mail.unsearchable.clear()
        return key, copy_id, self.cuc_server.messages[self.user_id][key]

    def test_copy_missing_from_the_search_is_found_on_the_second_look(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "trash")
        self.mail.unsearchable.add(copy_id)
        self.run_pass()
        message = self.cuc_server.messages[self.user_id][key]
        self.assertEqual(message["folder"], "inbox")
        self.mail.unsearchable.clear()
        self.run_pass()
        self.assertEqual(message["folder"], "deleted")
        link = self.key_of(key)
        self.assertEqual(link.email_id, copy_id)
        self.assertFalse(link.detached)

    def test_restored_copy_missing_from_the_search_is_found_on_the_second_look(self):
        key, copy_id, message = self.replaced_voicemail()
        back_id = self.user_replaces(copy_id, "inbox")
        self.mail.unsearchable.add(back_id)
        self.run_pass()
        self.mail.unsearchable.clear()
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertEqual(self.key_of(key).email_id, back_id)

    def test_of_two_copies_the_one_out_of_trash_wins(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.mail.copy(self.account, email_id, "trash")
        kept = self.mail.copy(self.account, email_id, "inbox")
        self.mail.destroy(self.account, email_id)
        self.run_pass(2)
        self.assertEqual(self.key_of(key).email_id, kept)
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "inbox")

    def test_copy_beside_its_original_changes_nothing(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        email_id = self.only_email()
        self.mail.copy(self.account, email_id, "sent")
        self.run_pass(2)
        self.assertEqual(self.key_of(key).email_id, email_id)

    def test_nothing_is_searched_while_every_email_is_there(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        searches = self.mail.searches
        self.user_trashes(self.only_email())
        self.run_pass(3)
        self.assertEqual(self.mail.searches, searches)

    def test_a_replaced_email_is_noticed_without_waiting_for_the_poll(self):
        self.bridge = self.make_bridge(
            cuc_poll_seconds=3600, db_path=self.bridge.config.db_path + "2"
        )
        self.bridge.refresh_mailboxes()
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass(2)
        copy_id = self.user_replaces(self.only_email(), "trash")
        self.run_pass()
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_a_new_copy_gets_its_own_two_looks(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        first = self.user_replaces(self.only_email(), "sent")
        self.mail.unsearchable.add(first)
        self.run_pass()
        self.mail.unsearchable.clear()
        original = self.mail.add_keyword

        def refuse(*_):
            raise JmapError("serverFail")

        self.mail.add_keyword = refuse
        self.bridge.run_pass()
        self.mail.add_keyword = original
        second = self.user_replaces(first, "sent")
        self.mail.unsearchable.add(second)
        self.run_pass()
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "inbox")
        self.mail.unsearchable.clear()
        self.run_pass()
        self.assertEqual(self.key_of(key).email_id, second)

    def test_interrupted_import_moved_by_a_client_is_not_imported_again(self):
        key = self.cuc_server.add_message(self.user_id)
        original = self.bridge.store.finish_import

        def crash(*_):
            raise RuntimeError("killed")

        self.bridge.store.finish_import = crash
        self.bridge.run_pass()
        self.bridge.store.finish_import = original
        email_id = self.only_email()
        copy_id = self.user_replaces(email_id, "sent")
        self.run_pass(2)
        self.assertEqual(self.voicemails(), [copy_id])
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_failed_search_counts_as_no_look_at_all(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "trash")
        original = self.mail.find_from

        def fail(*_):
            raise JmapError("serverFail")

        self.mail.find_from = fail
        for _ in range(3):
            self.bridge.run_pass()
            self.assertEqual(self.bridge.pass_failures, 1)
        message = self.cuc_server.messages[self.user_id][key]
        self.assertEqual(message["folder"], "inbox")
        self.assertEqual(self.key_of(key).missing, 0)
        self.mail.find_from = original
        self.run_pass()
        self.assertEqual(message["folder"], "deleted")
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_refused_keyword_is_tried_again(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        copy_id = self.user_replaces(self.only_email(), "trash")
        original = self.mail.add_keyword

        def refuse(*_):
            raise JmapError("serverFail")

        self.mail.add_keyword = refuse
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.mail.add_keyword = original
        self.run_pass()
        self.assertEqual(self.mail.find_tagged(self.account, KEYWORD), {key: copy_id})
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["folder"], "deleted")

    def test_detached_copy_in_trash_is_followed_with_nothing_to_do(self):
        key, copy_id, message = self.detached_copy()
        self.run_pass()
        link = self.key_of(key)
        self.assertEqual(link.email_id, copy_id)
        self.assertFalse(link.detached)
        self.assertEqual(message["folder"], "deleted")
        self.assertFalse(self.cuc_server.calls("POST", key))
        back_id = self.user_replaces(copy_id, "inbox")
        self.run_pass(2)
        self.assertEqual(message["folder"], "inbox")
        self.assertEqual(self.key_of(key).email_id, back_id)

    def test_detached_email_back_in_the_inbox_is_restored_in_one_pass(self):
        key, copy_id, message = self.detached_copy()
        self.user_replaces(copy_id, "inbox")
        self.run_pass()
        self.assertEqual(message["folder"], "inbox")
        self.assertTrue(self.cuc_server.mwi(self.user_id))
        self.assertFalse(self.key_of(key).detached)

    def test_detached_pair_undeleted_by_hand_settles_without_an_undelete(self):
        key, copy_id, message = self.detached_copy()
        back_id = self.user_replaces(copy_id, "inbox")
        message["folder"] = "inbox"
        self.run_pass(2)
        link = self.key_of(key)
        self.assertEqual(link.email_id, back_id)
        self.assertFalse(link.detached or link.deleted)
        self.assertFalse(self.cuc_server.calls("POST", key))
        self.user_marks_seen(back_id, True)
        self.run_pass()
        self.assertEqual(message["Read"], "true")

    def test_detached_email_stays_followed_when_its_first_sync_fails(self):
        key, copy_id, message = self.detached_copy()
        back_id = self.user_replaces(copy_id, "inbox")
        self.cuc_server.fail[("POST", key)] = 500
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertFalse(self.key_of(key).detached)
        self.cuc_server.fail.clear()
        self.run_pass()
        self.assertEqual(message["folder"], "inbox")
        self.assertEqual(self.key_of(key).email_id, back_id)

    def test_detached_rows_are_followed_when_the_search_recovers(self):
        key, copy_id, _ = self.detached_copy()
        original = self.mail.find_from

        def fail(*_):
            raise JmapError("serverFail")

        self.mail.find_from = fail
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.mail.find_from = original
        self.run_pass()
        self.assertEqual(self.key_of(key).email_id, copy_id)

    def test_detached_link_without_a_copy_stays_detached(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_destroys(self.only_email())
        self.run_pass(4)
        self.assertTrue(self.key_of(key).detached)

    def test_lost_change_log_falls_back_to_a_full_check(self):
        key = self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.user_marks_seen(self.only_email(), True)
        self.mail.lost_log = True
        self.run_pass()
        self.assertEqual(self.cuc_server.messages[self.user_id][key]["Read"], "true")

    def test_wake_forces_a_cuc_listing(self):
        self.bridge = self.make_bridge(
            cuc_poll_seconds=3600, db_path=self.bridge.config.db_path + "2"
        )
        self.bridge.refresh_mailboxes()
        self.run_pass()
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        self.assertEqual(self.voicemails(), [])
        self.bridge.wake(self.alias.upper())
        self.run_pass()
        self.only_email()

    def test_changed_account_never_deletes_on_cuc(self):
        kept = self.cuc_server.add_message(self.user_id)
        heard = self.cuc_server.add_message(self.user_id, Read="true")
        self.run_pass()
        other = self.mail.add_account("martin@vmbridge.test")
        self.bridge = self.make_bridge(
            user_map={"alice": "martin@vmbridge.test"},
            db_path=self.bridge.config.db_path,
        )
        self.bridge.refresh_mailboxes()
        self.run_pass(3)
        self.assertEqual(self.cuc_server.messages[self.user_id][kept]["folder"], "inbox")
        self.assertEqual(self.cuc_server.messages[self.user_id][heard]["folder"], "inbox")
        self.assertFalse(self.cuc_server.calls("DELETE", "/vmrest/messages/"))
        self.assertEqual(len(self.mail.accounts[other]["emails"]), 2)
        self.assertEqual(len(self.voicemails()), 2)

    def test_changing_account_and_back_does_not_duplicate(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        path = self.bridge.config.db_path
        other = self.mail.add_account("martin@vmbridge.test")
        self.bridge = self.make_bridge(user_map={"alice": "martin@vmbridge.test"}, db_path=path)
        self.bridge.refresh_mailboxes()
        self.run_pass()
        self.bridge = self.make_bridge(db_path=path)
        self.bridge.refresh_mailboxes()
        self.run_pass(2)
        self.assertEqual(len(self.voicemails()), 1)
        self.assertEqual(len(self.mail.accounts[other]["emails"]), 1)

    def test_failed_recovery_after_moving_back_does_not_duplicate(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        path = self.bridge.config.db_path
        self.mail.add_account("martin@vmbridge.test")
        self.bridge = self.make_bridge(user_map={"alice": "martin@vmbridge.test"}, db_path=path)
        self.bridge.refresh_mailboxes()
        self.run_pass()
        self.bridge = self.make_bridge(db_path=path)
        self.bridge.refresh_mailboxes()
        original = self.mail.find_tagged

        def fail_once(*args):
            self.mail.find_tagged = original
            raise JmapError("serverFail")

        self.mail.find_tagged = fail_once
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.run_pass(2)
        self.assertEqual(len(self.voicemails()), 1)

    def test_moving_back_after_a_stay_that_left_no_links_does_not_duplicate(self):
        self.cuc_server.add_message(self.user_id)
        self.run_pass()
        path = self.bridge.config.db_path
        other = self.mail.add_account("martin@vmbridge.test")
        self.bridge = self.make_bridge(user_map={"alice": "martin@vmbridge.test"}, db_path=path)
        self.bridge.refresh_mailboxes()
        original = self.mail.find_tagged

        def refuse(account_id, keyword):
            if account_id == other:
                raise JmapError("forbidden")
            return original(account_id, keyword)

        self.mail.find_tagged = refuse
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.bridge = self.make_bridge(db_path=path)
        self.bridge.refresh_mailboxes()
        self.run_pass(2)
        self.assertEqual(len(self.voicemails()), 1)

    def test_one_unreadable_account_does_not_stop_the_others(self):
        second = self.cuc_server.add_user("bob", "1002", "bob@vmbridge.test")
        account = self.mail.add_account("bob@vmbridge.test")
        bridge = self.make_bridge(
            sync_users=("alice", "bob"), db_path=self.bridge.config.db_path + "5"
        )
        original = self.mail.mailbox_ids

        def refuse(account_id):
            if account_id == self.account:
                raise JmapError("forbidden")
            return original(account_id)

        self.mail.mailbox_ids = refuse
        with self.assertRaises(JmapError):
            bridge.refresh_mailboxes()
        self.assertEqual(list(bridge.mailboxes), ["bob"])
        self.cuc_server.add_message(second)
        bridge.run_pass()
        self.assertEqual(len(self.mail.accounts[account]["emails"]), 1)

    def test_recreated_cuc_user_is_picked_up_without_a_restart(self):
        self.cuc_server.users[self.user_id]["ObjectId"] = "new-id"
        self.cuc_server.users["new-id"] = self.cuc_server.users.pop(self.user_id)
        self.cuc_server.messages["new-id"] = self.cuc_server.messages.pop(self.user_id)
        self.bridge.refresh_mailboxes()
        self.assertEqual(self.bridge.mailboxes["alice"].user.object_id, "new-id")

    def test_unexpected_error_for_one_user_leaves_the_others_running(self):
        second = self.cuc_server.add_user("bob", "1002", "bob@vmbridge.test")
        account = self.mail.add_account("bob@vmbridge.test")
        self.bridge = self.make_bridge(
            sync_users=("alice", "bob"), db_path=self.bridge.config.db_path
        )
        self.bridge.refresh_mailboxes()
        self.cuc_server.add_message(second)

        def explode(*_):
            raise AttributeError("unexpected shape")

        original = self.mail.changes
        self.mail.changes = lambda account_id, since: (
            explode() if account_id == self.account else original(account_id, since)
        )
        self.bridge.run_pass()
        self.assertEqual(self.bridge.pass_failures, 1)
        self.assertEqual(len(self.mail.accounts[account]["emails"]), 1)

    def test_shutdown_stops_the_loop_at_once(self):
        bridge = self.make_bridge(poll_seconds=60, db_path=self.bridge.config.db_path)
        runner = threading.Thread(target=bridge.run_forever)
        runner.start()
        deadline = time.monotonic() + 5
        while bridge.last_pass == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        bridge.shutdown()
        runner.join(5)
        self.assertFalse(runner.is_alive())

    def test_directory_failure_is_reported(self):
        self.cuc_server.fail[("GET", "/vmrest/users")] = 503
        bridge = self.make_bridge(poll_seconds=60, db_path=self.bridge.config.db_path)
        runner = threading.Thread(target=bridge.run_forever)
        runner.start()
        deadline = time.monotonic() + 5
        while bridge.last_pass == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        bridge.shutdown()
        runner.join(5)
        self.assertFalse(bridge.directory_ok)
        self.assertIn("directory", bridge.last_error)

    def test_unknown_stalwart_account_is_skipped(self):
        self.cuc_server.add_user("nobody", "1009", "nobody@vmbridge.test")
        bridge = self.make_bridge(
            sync_users=("alice", "nobody"), db_path=self.bridge.config.db_path + "3"
        )
        bridge.refresh_mailboxes()
        self.assertEqual(list(bridge.mailboxes), ["alice"])

    def test_user_map_overrides_the_address(self):
        other = self.mail.add_account("martin@vmbridge.test")
        bridge = self.make_bridge(
            user_map={"alice": "martin@vmbridge.test"},
            db_path=self.bridge.config.db_path + "4",
        )
        bridge.refresh_mailboxes()
        self.assertEqual(bridge.mailboxes["alice"].account_id, other)


class PlanTable(unittest.TestCase):
    def test_every_combination(self):
        # last_read, last_deleted, cuc_read, cuc_deleted, mail_seen, mail_deleted
        cases = [
            ((False, False, False, False, False, False), Plan(False, False)),
            ((False, False, True, False, False, False), Plan(True, False, mail_seen=True)),
            ((False, False, False, False, True, False), Plan(True, False, cuc_read=True)),
            ((True, False, False, False, True, False), Plan(False, False, mail_seen=False)),
            ((True, False, True, False, False, False), Plan(False, False, cuc_read=False)),
            ((False, False, True, False, True, False), Plan(True, False)),
            ((True, False, False, False, False, False), Plan(False, False)),
            ((False, False, False, True, False, False), Plan(False, True, mail_delete=True)),
            ((False, False, False, False, False, True), Plan(False, True, cuc_delete=True)),
            ((False, False, False, True, False, True), Plan(False, True)),
            ((False, True, False, False, False, True), Plan(False, False, mail_restore=True)),
            ((False, True, False, True, False, False), Plan(False, False, cuc_restore=True)),
            ((False, True, False, True, False, True), Plan(False, True)),
            ((False, True, False, False, False, False), Plan(False, False)),
        ]
        for arguments, expected in cases:
            with self.subTest(arguments):
                self.assertEqual(plan_changes(*arguments), expected)


if __name__ == "__main__":
    unittest.main()
