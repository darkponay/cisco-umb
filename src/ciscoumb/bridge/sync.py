"""The sync engine, the counterpart of Unity Connection's Mailbox Sync service.

Each pass reads both sides, compares them with the last agreed state in the
store, and pushes only what changed. Polling stays the source of truth: CUNI
events only make a pass start sooner, because Cisco does not queue them.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from ciscoumb.bridge import audio
from ciscoumb.bridge.config import Config
from ciscoumb.bridge.cuc import CucClient, CucMessage, CucUser
from ciscoumb.bridge.jmap import EmailState, JmapClient, JmapError
from ciscoumb.bridge.mime import KEYWORD, has_decoy, render
from ciscoumb.bridge.store import Link, Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Plan:
    """What to do for one message, and the state both sides agree on afterwards."""

    read: bool
    deleted: bool
    mail_seen: bool | None = None
    cuc_read: bool | None = None
    mail_delete: bool = False
    mail_restore: bool = False
    cuc_delete: bool = False
    cuc_restore: bool = False


def plan_changes(
    last_read: bool,
    last_deleted: bool,
    cuc_read: bool,
    cuc_deleted: bool,
    mail_seen: bool,
    mail_deleted: bool,
) -> Plan:
    """Three-way merge of one message, as a pure function.

    When both sides moved to the same value nothing needs pushing, but the new
    value must still be recorded. A stale last state would make the next change
    on either side look like the other side's, and it would be reverted.
    """
    read = last_read
    mail_seen_to = cuc_read_to = None
    if not cuc_deleted and not mail_deleted:
        if cuc_read == mail_seen:
            read = cuc_read
        elif mail_seen == last_read:
            mail_seen_to = read = cuc_read
        else:
            cuc_read_to = read = mail_seen

    if cuc_deleted == mail_deleted:
        return Plan(read, cuc_deleted, mail_seen_to, cuc_read_to)
    if cuc_deleted and not last_deleted:
        return Plan(read, True, mail_delete=True)
    if mail_deleted and not last_deleted:
        return Plan(read, True, cuc_delete=True)
    if not cuc_deleted and last_deleted:
        # Undeleted on the phone: follow it in the mailbox.
        return Plan(read, False, mail_restore=True)
    # Restored from Trash in the mail client: follow it on the phone.
    return Plan(read, False, cuc_restore=True)


@dataclass
class Mailbox:
    user: CucUser
    address: str
    account_id: str
    inbox_id: str
    trash_id: str
    last_cuc_poll: float = 0
    deleted_items: dict | None = None  # Read at most once per comparison.


def best_copy(box: Mailbox, copies: dict) -> str:
    """The email to follow among several for one message. One out of Trash means
    the message is still wanted."""
    return min(copies, key=lambda email_id: box.trash_id in copies[email_id].mailbox_ids)


class Bridge:
    def __init__(self, config: Config, cuc: CucClient, mail: JmapClient, store: Store):
        self.config = config
        self.cuc = cuc
        self.mail = mail
        self.store = store
        self.mailboxes: dict = {}
        self._wake = threading.Event()
        self._woken: set = set()
        self._wake_lock = threading.Lock()
        self.stopping = threading.Event()
        self.last_pass = 0.0
        self.last_error = ""
        self.pass_failures = 0
        self.directory_ok = False

    def wake(self, alias: str) -> None:
        with self._wake_lock:
            self._woken.add(alias.lower())
        self._wake.set()

    def shutdown(self) -> None:
        self.stopping.set()
        self._wake.set()

    def refresh_mailboxes(self) -> None:
        """Rebuild the list of mailboxes. A failure stays with its user: the
        others are kept, and the last failure is raised at the end."""
        wanted = self.config.sync_users
        addresses = self.mail.addresses()
        current = {}
        failure = None
        for user in self.cuc.list_users(wanted):
            alias = user.alias.lower()
            address = self.config.address_for(user.alias, user.email)
            account_id = addresses.get(address)
            if account_id is None:
                if wanted:
                    log.warning("user %s has no Stalwart account yet", user.alias)
                continue
            known = self.mailboxes.get(alias)
            if known and known.account_id == account_id:
                known.user = user
                current[alias] = known
                continue
            try:
                roles = self.mail.mailbox_ids(account_id)
            except Exception as err:
                log.error("mailboxes of %s could not be read: %s", user.alias, err)
                failure = err
                if known:
                    current[alias] = known
                continue
            if "inbox" not in roles or "trash" not in roles:
                log.warning("user %s has no inbox or trash folder", user.alias)
                continue
            current[alias] = Mailbox(
                user, address, account_id, roles["inbox"], roles["trash"]
            )
        self.mailboxes = current
        log.info("syncing %d mailboxes", len(current))
        if failure is not None:
            raise failure

    def _prepare(self, box: Mailbox) -> None:
        """First pass for an account, or the first after a crash, a lost database
        or a user moving to another account."""
        user_id = box.user.object_id
        links = self.store.links(user_id)
        # A link only means something in its own account. Its email ids do not
        # exist anywhere else, and seen from there they would look destroyed.
        moved = [link for link in links.values() if link.account_id != box.account_id]
        if moved:
            log.warning("%s changed account, relinking %d messages", box.user.alias, len(moved))
            # Cleared first, so a failure below comes back here on the next pass.
            for account_id in {box.account_id, *(link.account_id for link in moved)}:
                self.store.forget_email_state(account_id)
            for link in moved:
                self.store.forget(user_id, link.key)
                del links[link.key]
        pending = any(link.email_id is None for link in links.values())
        known = self.store.email_state(box.account_id) is not None
        if known and not pending:
            return
        state = self.mail.email_state(box.account_id)
        found = self.mail.find_tagged(box.account_id, KEYWORD)
        # A copy made by a client has no keyword until it is followed.
        copies = self.mail.find_from(box.account_id, self.config.voicemail_address)
        for key, emails in copies.items():
            found.setdefault(key, best_copy(box, emails))
        for key, link in links.items():
            if link.email_id is None and key not in found:
                self.store.forget(user_id, key)
        states = self.mail.get_states(box.account_id, list(found.values()))
        for key, email_id in found.items():
            link = links.get(key)
            if link is not None and link.email_id is not None:
                continue
            current = states.get(email_id)
            if current is None:
                continue
            self.store.add_recovered(
                user_id,
                key,
                link.msg_id if link else "",
                box.account_id,
                email_id,
                # A pending import still holds the last agreed state, the true one.
                link.read if link else current.seen,
                link.deleted if link else box.trash_id in current.mailbox_ids,
            )
        if not known:
            self.store.set_email_state(box.account_id, state)

    def _mail_changed(self, box: Mailbox) -> tuple:
        """Whether a linked email changed since the last pass, and the new state.

        The change log only decides when to look sooner. It cannot be the source
        of truth: an email created and destroyed between two calls is not
        reported at all, as RFC 8620 allows.
        """
        since = self.store.email_state(box.account_id)
        changed: set = set()
        try:
            while True:
                changes = self.mail.changes(box.account_id, since)
                changed.update(changes.created, changes.updated, changes.destroyed)
                since = changes.new_state
                if not changes.has_more:
                    break
        except JmapError as err:
            if err.kind not in ("cannotCalculateChanges", "invalidArguments"):
                raise
            log.warning("change log lost for account %s", box.account_id)
            return True, self.mail.email_state(box.account_id)
        linked = self.store.links(box.user.object_id).values()
        return any(link.email_id in changed for link in linked), since

    def _apply(self, box: Mailbox, link: Link, plan: Plan) -> None:
        """Carry out a plan. State is recorded only after every action succeeded."""
        user_id = box.user.object_id
        read = plan.read
        if plan.cuc_restore:
            if box.deleted_items is None:
                box.deleted_items = {}  # If this read fails, the others wait with it.
                box.deleted_items = {m.key: m for m in self.cuc.list_deleted(user_id)}
            # Looked up here, because link.msg_id can be a placeholder after a rebuild.
            message = box.deleted_items.get(link.key)
            if message is None or not self.cuc.undelete_message(user_id, message.msg_id):
                # Neither proves it is gone for good, so this stays pending. It settles
                # when the message turns up or the email goes back to Trash.
                log.info("message %s could not be restored yet", link.key)
                return
            log.info("message %s restored on Unity Connection", link.key)
            box.last_cuc_poll = 0  # The next pass brings the read states together.
            # Agreed on what Unity Connection holds, so that an email reading
            # differently counts as a change in mail and wins on the next pass.
            read = message.read
        if plan.mail_seen is not None:
            self.mail.set_seen(box.account_id, link.email_id, plan.mail_seen)
        if plan.cuc_read is not None and not self.cuc.set_read(
            user_id, link.msg_id, plan.cuc_read
        ):
            return  # Already gone from Unity Connection: the next listing shows it.
        if plan.mail_delete:
            self.mail.move(box.account_id, link.email_id, box.trash_id)
        if plan.mail_restore:
            self.mail.move(box.account_id, link.email_id, box.inbox_id)
        if plan.cuc_delete:
            self.cuc.delete_message(user_id, link.msg_id)
        link.read = read
        link.deleted = plan.deleted
        link.missing = link.unlisted = 0

    def _audio_for(self, box: Mailbox, detail: CucMessage) -> tuple:
        user_id = box.user.object_id
        parts = []
        transcript = ""
        attachments = detail.attachments or [
            (f"/vmrest/messages/{detail.msg_id}/attachments/0", "audio/wav")
        ]
        for uri, content_type in attachments:
            kind = content_type.split(";", 1)[0].strip().lower()
            if kind.startswith("audio/"):
                data = self.cuc.fetch_attachment(user_id, uri)
                if self.config.audio_format == "pcm16":
                    data = audio.to_pcm16(data)
                name = "voicemessage.wav" if not parts else f"voicemessage{len(parts) + 1}.wav"
                parts.append((name, data))
            elif kind.startswith("text/") and not transcript:
                transcript = self.cuc.fetch_attachment(user_id, uri).decode("utf-8", "replace")
        return parts, transcript

    def _import(self, box: Mailbox, listed: CucMessage) -> None:
        user_id = box.user.object_id
        # Decided on the full message: a listing may leave fields out, and a
        # missing Sensitivity counts as private.
        detail = self.cuc.get_message(user_id, listed.msg_id)
        detail.read = listed.read
        detail.msg_id = detail.msg_id or listed.msg_id
        detail.secure = detail.secure or listed.secure
        decoy = has_decoy(detail, self.config.decoy_private)
        parts, transcript = ([], "") if decoy else self._audio_for(box, detail)
        rendered = render(
            detail,
            box.user,
            box.address,
            self.config.voicemail_address,
            self.config.language,
            parts,
            transcript,
            self.config.decoy_private,
        )
        keywords = list(rendered.keywords)
        if listed.read:
            keywords.append("$seen")
        self.store.begin_import(user_id, listed.key, listed.msg_id, box.account_id)
        email_id = self.mail.import_email(
            box.account_id, rendered.raw, box.inbox_id, keywords, rendered.received_at
        )
        self.store.finish_import(user_id, listed.key, email_id, listed.read)
        log.info("imported message %s for %s", listed.key, box.user.alias)

    def _sync_link(
        self,
        box: Mailbox,
        link: Link,
        listed: CucMessage | None,
        current: EmailState | None,
    ) -> None:
        if current is not None and KEYWORD not in current.keywords:
            # A copy comes without it, and a rebuild finds emails by it.
            self.mail.add_keyword(box.account_id, link.email_id, KEYWORD)
        # A delete is acted on only when a second look agrees: one empty listing
        # is no proof, and a fresh delete can still be listed once. The listing
        # and the mailbox are counted apart, because each needs its own second look.
        passes = self.config.missing_passes
        odd_listing = (listed is None) != link.deleted or (listed is None and not link.msg_id)
        link.unlisted = link.unlisted + 1 if odd_listing else 0
        link.missing = link.missing + 1 if current is None else 0
        if current is None:
            log.info("email of message %s is gone, look %d", link.key, link.missing)
        if (odd_listing and link.unlisted < passes) or (current is None and link.missing < passes):
            self.store.update(link)
            box.last_cuc_poll = 0
            return
        if listed is not None:
            if not link.msg_id:
                # First sight since the database was rebuilt from the mailbox, so
                # what happened meanwhile is unknown. Read wins, as does a delete in
                # mail: with the message still listed, it cannot have come from here.
                link.deleted = False
                link.read = listed.read and bool(current and current.seen)
            link.msg_id = listed.msg_id
        elif not link.msg_id:
            # Rebuilt from the mailbox, with no message in the inbox.
            if current is None:
                self.store.forget(link.user_id, link.key)
                return
            if link.deleted:
                # A settled delete. Marked as seen, so that if the message comes
                # back it reads as undeleted on the phone. It is replaced by the
                # real id before any call can use it: a listing brings it, and a
                # restore looks up its own in Deleted Items.
                link.msg_id = link.key
                link.unlisted = 0
            self.store.update(link)
            return
        plan = plan_changes(
            last_read=link.read,
            last_deleted=link.deleted,
            cuc_read=listed.read if listed else link.read,
            cuc_deleted=listed is None,
            mail_seen=current.seen if current else link.read,
            mail_deleted=current is None or box.trash_id in current.mailbox_ids,
        )
        if current is None and not plan.cuc_delete:
            # The email is gone for good and Unity Connection has nothing to do.
            # Forgotten, not detached: if the message comes back, it is imported.
            self.store.forget(link.user_id, link.key)
            return
        if current is None:
            plan = Plan(plan.read, plan.deleted, cuc_delete=True)
            link.detached = True
        self._apply(box, link, plan)
        self.store.update(link)

    def _follow_copies(self, box: Mailbox, links: dict, states: dict) -> None:
        """Move links from emails that are gone onto the copies that replaced them.

        Classic Outlook moves an email over IMAP by replacing it: the new one has
        another id and no keyword, and keeps its headers. Without this, every move
        would look like the email being destroyed. Detached links count as gone, in
        case their copy only turned up after the second look.
        """
        gone = [
            link
            for link in links.values()
            if link.email_id and link.email_id not in states
        ]
        if not gone:
            return
        found = self.mail.find_from(box.account_id, self.config.voicemail_address)
        for link in gone:
            copies = found.get(link.key)
            if not copies:
                continue
            email_id = best_copy(box, copies)
            log.info("message %s now follows email %s", link.key, email_id)
            link.email_id = email_id
            link.detached = False
            link.missing = 0
            self.store.update(link)
            states[email_id] = copies[email_id]

    def sync_mailbox(self, box: Mailbox) -> None:
        """Compare both sides in full, then push what changed.

        A failure stays with its message: the others are still handled, and the
        last failure is raised at the end so the pass reports it.
        """
        user_id = box.user.object_id
        inbox = {
            message.key: message
            for message in self.cuc.list_inbox(user_id)
            if not message.dispatch
        }
        box.last_cuc_poll = time.monotonic()
        box.deleted_items = None
        links = self.store.links(user_id)
        tracked = [link for link in links.values() if link.email_id and not link.detached]
        states = self.mail.get_states(box.account_id, [link.email_id for link in tracked])
        self._follow_copies(box, links, states)

        failure = None
        for link in links.values():
            if not link.email_id or link.detached:
                continue
            try:
                self._sync_link(box, link, inbox.get(link.key), states.get(link.email_id))
            except Exception as err:
                log.error("sync of message %s failed: %s", link.key, err)
                failure = err
        for key, listed in inbox.items():
            if key not in links:
                try:
                    self._import(box, listed)
                except Exception as err:
                    log.error("import of message %s failed: %s", key, err)
                    failure = err
        if failure is not None:
            raise failure

    def sync_user(self, box: Mailbox, woken: bool = False) -> None:
        self._prepare(box)
        changed, new_state = self._mail_changed(box)
        due = time.monotonic() - box.last_cuc_poll >= self.config.cuc_poll_seconds
        if changed or due or woken:
            self.sync_mailbox(box)
        # Stored last: after a failure the next pass looks again straight away.
        self.store.set_email_state(box.account_id, new_state)

    def run_pass(self) -> None:
        with self._wake_lock:
            woken = self._woken
            self._woken = set()
        self._wake.clear()
        failed = 0
        for alias, box in list(self.mailboxes.items()):
            if self.stopping.is_set():
                break
            try:
                self.sync_user(box, alias in woken)
            except Exception as err:  # One user must never stop the others.
                failed += 1
                self.last_error = f"{alias}: {err}"
                log.error("sync failed for %s: %s", alias, err)
        self.pass_failures = failed
        self.last_pass = time.time()

    def run_forever(self) -> None:
        next_refresh = 0.0
        while not self.stopping.is_set():
            if time.monotonic() >= next_refresh:
                try:
                    self.refresh_mailboxes()
                    self.directory_ok = True
                    next_refresh = time.monotonic() + self.config.user_refresh_seconds
                except Exception as err:
                    self.directory_ok = False
                    self.last_error = f"directory: {err}"
                    log.error("user refresh failed: %s", err)
                    next_refresh = time.monotonic() + self.config.poll_seconds
            self.run_pass()
            if not self.stopping.is_set():
                self._wake.wait(self.config.poll_seconds)
