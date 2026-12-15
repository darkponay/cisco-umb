#!/usr/bin/env python3
"""Prepares Stalwart for the bridge. Standard library only, one file.

Reads STALWART_URL and STALWART_TOKEN (an administrator API key) from the
environment, which is what ~/.stalwart-cli.env already exports.

  stalwart_setup.py key  --address voicemail@example.com --out secrets/stalwart_api_key
  stalwart_setup.py hook --address voicemail@example.com --url http://10.0.0.1:8787/hook \
                         --token-file secrets/hook_token

`key` gives the account the permissions the bridge needs and writes a new API
key to a mode 600 file. `hook` creates or updates the MTA hook for email to
voicemail. Neither prints a secret.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.error
import urllib.request

USING = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]

# What the account itself needs on top of the normal user role.
# The unlimited ones matter: uploads are capped at 50 MB an hour per account, which
# a backlog of voicemail reaches quickly, and one key polls every mailbox.
ACCOUNT_PERMISSIONS = [
    "impersonate",
    "sysAccountGet",
    "sysAccountQuery",
    "unlimitedUploads",
    "unlimitedRequests",
]

# The key can do this and nothing else, even if the account can do more.
KEY_PERMISSIONS = [
    "authenticate",
    "impersonate",
    "unlimitedUploads",
    "unlimitedRequests",
    "sysAccountGet",
    "sysAccountQuery",
    "jmapMailboxGet",
    "jmapEmailGet",
    "jmapEmailQuery",
    "jmapEmailChanges",
    "jmapEmailUpdate",
    "jmapEmailImport",
    "jmapBlobUpload",
]


class Stalwart:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def call(self, *methods) -> list:
        calls = [[name, args, str(index)] for index, (name, args) in enumerate(methods)]
        payload = json.dumps({"using": USING, "methodCalls": calls}).encode()
        request = urllib.request.Request(f"{self.url}/jmap/", payload, self.headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                responses = json.load(reply)["methodResponses"]
        except urllib.error.HTTPError as err:
            sys.exit(f"Stalwart answered HTTP {err.code}: check STALWART_TOKEN")
        except urllib.error.URLError as err:
            sys.exit(f"cannot reach Stalwart: {err.reason}")
        for name, result, _ in responses:
            if name == "error":
                sys.exit(f"Stalwart refused: {result.get('description') or result.get('type')}")
        return [result for _, result, _ in responses]

    def set_one(self, method: str, args: dict, kind: str, key: str):
        result = self.call((method, args))[0]
        failure = (result.get(f"not{kind}") or {}).get(key)
        if failure:
            sys.exit(f"{method} failed: {failure.get('description') or failure.get('type')}")
        return result[kind.lower()][key]

    def find_account(self, address: str) -> dict:
        position = 0
        while True:
            ids = self.call(
                ("x:Account/query", {"filter": {"@type": "User"}, "position": position, "limit": 500})
            )[0]["ids"]
            if not ids:
                sys.exit(f"no account {address}: log in with it once so Stalwart knows it")
            accounts = self.call(
                ("x:Account/get", {"ids": ids, "properties": ["emailAddress", "permissions"]})
            )[0]["list"]
            for account in accounts:
                if (account.get("emailAddress") or "").lower() == address.lower():
                    return account
            position += len(ids)


def write_secret(path: str, value: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")


def merged_permissions(current: dict) -> dict | None:
    """The account's permissions with ours added, or None if nothing is missing."""
    if current.get("@type") == "Replace":
        sys.exit("this account uses Replace permissions: add the needed ones by hand")
    enabled = dict(current.get("enabledPermissions") or {})
    if all(enabled.get(name) for name in ACCOUNT_PERMISSIONS):
        return None
    enabled.update(dict.fromkeys(ACCOUNT_PERMISSIONS, True))
    return {
        "@type": "Merge",
        "enabledPermissions": enabled,
        "disabledPermissions": current.get("disabledPermissions") or {},
    }


def create_key(stalwart: Stalwart, address: str, out: str) -> None:
    if os.path.exists(out):
        sys.exit(f"{out} already exists: delete it first to issue a new key")
    account = stalwart.find_account(address)
    permissions = merged_permissions(account.get("permissions") or {})
    if permissions:
        stalwart.set_one(
            "x:Account/set",
            {"update": {account["id"]: {"permissions": permissions}}},
            "Updated",
            account["id"],
        )
        print(f"permissions added to {address}")
    created = stalwart.set_one(
        "x:ApiKey/set",
        {
            "accountId": account["id"],
            "create": {
                "k": {
                    "description": "Unity Connection bridge",
                    "permissions": {
                        "@type": "Replace",
                        "permissions": dict.fromkeys(KEY_PERMISSIONS, True),
                    },
                }
            },
        },
        "Created",
        "k",
    )
    write_secret(out, created["secret"])
    print(f"API key {created['id']} written to {out}")


def hook_object(address: str, url: str, token: str) -> dict:
    expression = (
        f"!is_empty(authenticated_as) && contains(recipients, '{address.lower()}')"
    )
    return {
        "url": url,
        "stages": {"data": True},
        "enable": {"match": {}, "else": expression},
        "httpHeaders": {"X-Bridge-Token": token},
        "tempFailOnError": True,
        "timeout": 120000,
    }


def create_hook(stalwart: Stalwart, address: str, url: str, token_file: str) -> None:
    if os.path.exists(token_file):
        with open(token_file, encoding="utf-8") as handle:
            token = handle.read().strip()
    else:
        token = secrets.token_urlsafe(32)
        write_secret(token_file, token)
        print(f"hook token written to {token_file}")
    ids = stalwart.call(("x:MtaHook/query", {}))[0]["ids"]
    hooks = stalwart.call(("x:MtaHook/get", {"ids": ids, "properties": ["url"]}))[0]["list"]
    same = next((hook for hook in hooks if hook.get("url") == url), None)
    body = hook_object(address, url, token)
    if same:
        stalwart.set_one(
            "x:MtaHook/set", {"update": {same["id"]: body}}, "Updated", same["id"]
        )
        print(f"hook {same['id']} updated")
    else:
        created = stalwart.set_one("x:MtaHook/set", {"create": {"h": body}}, "Created", "h")
        print(f"hook {created['id']} created")
    stalwart.set_one(
        "x:Action/set", {"create": {"r": {"@type": "ReloadSettings"}}}, "Created", "r"
    )
    print("settings reloaded")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    key = commands.add_parser("key", help="create the service API key")
    key.add_argument("--address", required=True)
    key.add_argument("--out", required=True)
    hook = commands.add_parser("hook", help="create or update the MTA hook")
    hook.add_argument("--address", required=True)
    hook.add_argument("--url", required=True)
    hook.add_argument("--token-file", required=True)
    arguments = parser.parse_args()

    url = os.environ.get("STALWART_URL")
    token = os.environ.get("STALWART_TOKEN")
    if not url or not token:
        sys.exit("STALWART_URL and STALWART_TOKEN must be set")
    stalwart = Stalwart(url, token)
    if arguments.command == "key":
        create_key(stalwart, arguments.address, arguments.out)
    else:
        create_hook(stalwart, arguments.address, arguments.url, arguments.token_file)


if __name__ == "__main__":
    main()
