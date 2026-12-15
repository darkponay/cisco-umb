"""In-memory stand-in for JmapClient, so the sync tests run without a server."""

from __future__ import annotations

import email
import email.policy

from ciscoumb.bridge.jmap import Changes, EmailState, JmapError


class FakeMail:
    def __init__(self):
        self.accounts: dict = {}
        self.imports = 0
        self.lost_log = False
        self.unsearchable: set = set()  # Not yet in the search behind find_from.
        self.searches = 0

    def add_account(self, address):
        account_id = f"a{len(self.accounts)}"
        self.accounts[account_id] = {
            "address": address,
            "emails": {},
            "log": [],
        }
        return account_id

    def _state(self, account):
        return str(len(account["log"]))

    def addresses(self):
        return {a["address"]: account_id for account_id, a in self.accounts.items()}

    def mailbox_ids(self, account_id):
        return {"inbox": "inbox", "trash": "trash", "sent": "sent"}

    def email_state(self, account_id):
        return self._state(self.accounts[account_id])

    def import_email(self, account_id, raw, mailbox_id, keywords, received_at):
        account = self.accounts[account_id]
        email_id = f"e{len(account['emails'])}-{self.imports}"
        self.imports += 1
        account["emails"][email_id] = {
            "raw": raw,
            "keywords": set(keywords),
            "mailboxes": {mailbox_id},
        }
        account["log"].append(("created", email_id))
        return email_id

    def message(self, account_id, email_id):
        return email.message_from_bytes(
            self.accounts[account_id]["emails"][email_id]["raw"], policy=email.policy.default
        )

    def _touch(self, account_id, email_id):
        self.accounts[account_id]["log"].append(("updated", email_id))

    def set_seen(self, account_id, email_id, seen):
        keywords = self.accounts[account_id]["emails"][email_id]["keywords"]
        keywords.add("$seen") if seen else keywords.discard("$seen")
        self._touch(account_id, email_id)

    def add_keyword(self, account_id, email_id, keyword):
        self.accounts[account_id]["emails"][email_id]["keywords"].add(keyword)
        self._touch(account_id, email_id)

    def move(self, account_id, email_id, mailbox_id):
        self.accounts[account_id]["emails"][email_id]["mailboxes"] = {mailbox_id}
        self._touch(account_id, email_id)

    def destroy(self, account_id, email_id):
        del self.accounts[account_id]["emails"][email_id]
        self.accounts[account_id]["log"].append(("destroyed", email_id))

    def copy(self, account_id, email_id, mailbox_id):
        """A new email with the same bytes and read state, and no custom keywords."""
        item = self.accounts[account_id]["emails"][email_id]
        keywords = item["keywords"] & {"$seen"}
        return self.import_email(account_id, item["raw"], mailbox_id, keywords, "")

    def changes(self, account_id, since_state):
        if self.lost_log:
            self.lost_log = False
            raise JmapError("cannotCalculateChanges")
        account = self.accounts[account_id]
        entries = account["log"][int(since_state):]
        born = {e for kind, e in entries if kind == "created"}
        gone = {e for kind, e in entries if kind == "destroyed"}
        # As RFC 8620 says and Stalwart does: created and then updated is only
        # "created", and created and then destroyed is not reported at all.
        created = [e for kind, e in entries if kind == "created" and e not in gone]
        destroyed = [e for kind, e in entries if kind == "destroyed" and e not in born]
        updated = [
            e
            for kind, e in entries
            if kind == "updated" and e not in gone and e not in born
        ]
        return Changes(created, list(dict.fromkeys(updated)), destroyed, self._state(account), False)

    def _email_state(self, item):
        keywords = tuple(item["keywords"])
        return EmailState("$seen" in keywords, tuple(item["mailboxes"]), keywords)

    def get_states(self, account_id, email_ids):
        emails = self.accounts[account_id]["emails"]
        return {e: self._email_state(emails[e]) for e in email_ids if e in emails}

    def find_tagged(self, account_id, keyword):
        found = {}
        for email_id, item in self.accounts[account_id]["emails"].items():
            if keyword in item["keywords"]:
                found[self.message(account_id, email_id)["X-CUC-Message-Id"]] = email_id
        return found

    def find_from(self, account_id, sender):
        self.searches += 1
        found = {}
        for email_id, item in self.accounts[account_id]["emails"].items():
            message = self.message(account_id, email_id)
            if sender in str(message["From"]) and email_id not in self.unsearchable:
                found.setdefault(message["X-CUC-Message-Id"], {})[email_id] = self._email_state(item)
        return found
