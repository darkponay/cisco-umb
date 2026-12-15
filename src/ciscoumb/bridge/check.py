"""Preflight check: python -m ciscoumb.bridge.check <alias> [--toggle-read]

Read-only unless --toggle-read is given. Prints each step, so the output can be
pasted when asking for help. It never prints a secret.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from ciscoumb.bridge import audio
from ciscoumb.bridge.config import ConfigError, load_config
from ciscoumb.bridge.cuc import CucClient, CucMessage
from ciscoumb.bridge.httpc import HttpClient
from ciscoumb.bridge.jmap import JmapClient


def step(label: str, action):
    try:
        result = action()
    except Exception as err:  # Any failure is a result here, to report and move on.
        print(f"FAIL {label}: {err}")
        return None
    print(f"OK   {label}: {result[1]}")
    return result[0]


def describe_audio(data: bytes) -> str:
    try:
        wav = audio.parse_wav(data)
    except audio.AudioError as err:
        return f"{len(data)} bytes, {err}"
    names = {audio.FORMAT_PCM: "PCM", audio.FORMAT_MULAW: "mu-law", audio.FORMAT_ALAW: "A-law"}
    name = names.get(wav.format_tag, f"format {wav.format_tag}")
    return f"{len(data)} bytes, {name}, {wav.rate} Hz, {wav.bits} bit"


def toggle_read(cuc: CucClient, user_id: str, message: CucMessage) -> bool:
    """Flip Read on one message, confirm it stuck, and put it back."""
    target = not message.read
    print(f"     Read is {message.read}, setting it to {target}")
    if not cuc.set_read(user_id, message.msg_id, target):
        print("FAIL message not found")
        return False
    time.sleep(3)
    after = cuc.get_message(user_id, message.msg_id).read
    print(f"     Unity Connection now reports Read = {after}")
    print("     Check the phone lamp now. Restoring in 20 seconds.")
    time.sleep(20)
    cuc.set_read(user_id, message.msg_id, message.read)
    if after != target:
        print("FAIL the PUT was accepted but Read did not change")
        return False
    print("OK   Read can be changed through CUMI")
    return True


def check(config, cuc, mail, alias: str, toggle: bool) -> int:
    addresses = step(
        "Stalwart key and account lookup",
        lambda: (lambda found: (found, f"{len(found)} accounts"))(mail.addresses()),
    )
    users = step(
        "Unity Connection user lookup",
        lambda: (lambda found: (found, f"{len(found)} users"))(cuc.list_users((alias,))),
    )
    if addresses is None or users is None:
        return 1
    if not users:
        print(f"FAIL no Unity Connection user has alias {alias}")
        return 1
    user = users[0]
    address = config.address_for(user.alias, user.email)
    print(f"     {user.alias} has extension {user.extension or 'none'}, address {address}")
    account = addresses.get(address)
    if account is None:
        print(f"FAIL no Stalwart account for {address}: log in once, or set USER_MAP")
        return 1
    roles = step(
        "Impersonation: read the user's mailboxes",
        lambda: (lambda found: (found, ", ".join(sorted(found))))(mail.mailbox_ids(account)),
    )
    if roles is None or "inbox" not in roles or "trash" not in roles:
        print("FAIL the mailbox has no inbox or trash folder")
        return 1
    messages = step(
        "Delegate access: list the Unity Connection inbox",
        lambda: (lambda found: (found, f"{len(found)} voice messages"))(
            cuc.list_inbox(user.object_id)
        ),
    )
    if messages is None:
        return 1
    if not messages:
        print("     Leave a voicemail for this user to test the rest")
        return 0

    newest = max(messages, key=lambda message: message.arrival_ms)
    detail = step(
        "Read one message",
        lambda: (lambda found: (found, f"{len(found.attachments)} attachments"))(
            cuc.get_message(user.object_id, newest.msg_id)
        ),
    )
    if detail is None:
        return 1
    for uri, content_type in detail.attachments:
        step(
            f"Attachment {content_type}",
            lambda uri=uri: (None, describe_audio(cuc.fetch_attachment(user.object_id, uri))),
        )
    if toggle and not toggle_read(cuc, user.object_id, newest):
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alias", help="Unity Connection alias of a test user")
    parser.add_argument(
        "--toggle-read",
        action="store_true",
        help="flip Read on the newest message and restore it (changes the MWI lamp)",
    )
    arguments = parser.parse_args()
    try:
        config = load_config(dict(os.environ))
    except ConfigError as err:
        print(f"configuration error: {err}", file=sys.stderr)
        return 2
    cuc = CucClient(
        config.cuc_url,
        config.cuc_user,
        config.cuc_password,
        HttpClient(config.cuc_verify_tls, config.cuc_ca_file),
    )
    mail = JmapClient(
        config.stalwart_url,
        config.stalwart_api_key,
        HttpClient(config.stalwart_verify_tls, config.stalwart_ca_file),
    )
    return check(config, cuc, mail, arguments.alias.lower(), arguments.toggle_read)


if __name__ == "__main__":
    sys.exit(main())
