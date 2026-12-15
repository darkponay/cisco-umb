"""The errors about secrets (passwords, keys). The secrets themselves are set on the config page
and kept in the database (store.secret): never in a file, nor in the environment.
"""

from __future__ import annotations


class SecretError(Exception):
    """A secret is missing, empty, unreadable or cannot be one."""


class SecretRefused(Exception):
    """A server refused a password. Every refused attempt counts toward the
    account's lockout, so it is not sent again at once: CUCM's not before
    soap.AuthGuard's pause has passed (see `retry_in` on soap.CucmAuthError);
    one with no `retry_in` not until the service restarts."""
