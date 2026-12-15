"""The settings the config page sets (config.PAGE_SETTINGS), as its pages show and read them.

Each setting has a label, a kind of field, what the page says when a value is refused (its
placeholders filled where shown: filled(), field_text()), and three conversions that agree
with each other:
    shown(cfg, key)      the value a Config holds, as stored in the database (JSON)
    as_text(field, v)    that value as the form shows it
    parse(field, text)   what was typed, as it would be stored (FieldProblem if it cannot be)
so that parse(as_text(shown(...))) gives the same value back: a setting the admin did not
touch is never seen as changed. check() then validates a value as config.py does (with the
page's own message), and whole() the complete configuration it would give.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ciscoumb import config as config_mod
from ciscoumb.config import Config, ConfigError
from ciscoumb.cucm import soap
from ciscoumb.cucm.admins import MAX_NAME, MAX_REFRESH_SECONDS, name_problem
from ciscoumb.plural import plural

AXL_VERSION_RE = re.compile(r"^[0-9]{1,2}\.[0-9]{1,2}$")
TEXT_MAX = 255
LIST_MAX = 50  # names, addresses or prefixes in one list
MAX_PEM_SHOWN = 2 * config_mod.MAX_PEM
CR, LF, CRLF = "\r", "\n", "\r\n"
LIMITS = {"max_name": MAX_NAME, "max_seconds": MAX_REFRESH_SECONDS}  # the placeholders of the fields' texts


def refused(count: int) -> str:
    """What a page says when `count` values are refused."""
    return plural("{count} value to correct (marked under the fields).",
                  "{count} values to correct (marked under the fields).", count).format(count=count)


class FieldProblem(Exception):
    """A value typed on a page cannot be used: `message` says why."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.message = message


@dataclass(frozen=True)
class Field:
    key: str  # "section.name", as config.PAGE_SETTINGS
    label: str
    kind: str  # "text", "int", "lines" (one per line), "words" (spaces, commas or lines), "choice", "bool", "pem"
    note: str  # under the field: what it is ({max_name}, {max_seconds}: LIMITS)
    error: str  # when a value is refused (as the note)
    choices: tuple[tuple[str, str], ...] = ()  # (value, as the page names it)
    required: bool = False
    size: int = 40
    placeholder: str = ""

    @property
    def name(self) -> str:
        """The form field's name ("cucm.publisher" -> "cucm-publisher")."""
        return self.key.replace(".", "-").replace("_", "-")


YES_NO = (("1", "Yes"), ("0", "No"))
LIST_RULE = ("One name per line ({max_name} characters at most), without quotation marks, backslashes or control "
             "characters.")
CHOOSE = "Choose one of the values offered."

FIELDS: dict[str, Field] = {f.key: f for f in (
    Field("cucm.publisher", "CUCM Publisher", "text",
          "The publisher's name (FQDN), as written in its Tomcat certificate, or its IP address. Cisco UMB sends its "
          "AXL requests there (port 8443).",
          "Type the publisher's name (FQDN) or IP address, without https://, port or path.",
          required=True, size=40, placeholder="cucm-pub.example.net"),
    Field("cucm.api_user", "Cisco UMB AXL Account", "text",
          "Cisco UMB's CUCM application user (AXL), to read who is an administrator (see the README, “CUCM "
          "setup”).",
          "Type the user ID of a CUCM application user ({max_name} characters at most, without quotation marks, "
          "backslashes, “:” or control characters).",
          required=True, size=30, placeholder="cisco-umb-api"),
    Field("cucm.axl_version", "AXL Version", "text",
          "The AXL schema version: CUCM's (15.0 for CUCM 15) or an older one.",
          "The AXL version is written like 15.0 or 14.0.", required=True, size=6, placeholder="15.0"),
    Field("cucm.ca_pem", "CUCM Certificate", "pem",
          "CUCM's Tomcat certificate (self-signed), or the one of the authority that signed it, in PEM format. "
          "Empty: the system's authorities.",
          "Paste one or more certificates in PEM format (-----BEGIN CERTIFICATE----- … -----END "
          "CERTIFICATE-----)."),
    Field("web.login_domain", "Login Domain", "text",
          "Added to a user ID typed without “@” on the login page: “dupont” for dupont@example.net. Empty: users "
          "type their full CUCM user ID.",
          "A domain name like example.net, or nothing.", size=30, placeholder="example.net"),
    Field("web.timezone", "Time Zone", "text",
          "The time zone of the times shown on these pages, for example Europe/Paris. Empty: the server's.",
          "An IANA time zone like Europe/Paris, or nothing.", size=30, placeholder="Europe/Paris"),
    Field("web.admin_groups", "Administration Groups", "lines",
          "The CUCM access control groups whose members (application or end users) administer Cisco UMB: one per "
          "line.",
          LIST_RULE, size=40),
    Field("web.admin_users", "Administrator Accounts", "lines",
          "CUCM accounts that administer Cisco UMB whatever their groups: one per line.",
          LIST_RULE, size=40),
    Field("web.admin_refresh_seconds", "Administrator Refresh (seconds)", "int",
          "The interval between two readings of the administrator list in CUCM (30 to {max_seconds}).",
          "A number of seconds from 30 to {max_seconds}.", size=6),
)}
assert set(FIELDS) == set(config_mod.PAGE_SETTINGS), "every page setting has a field"


def field_text(message: str) -> str:
    """One of a field's texts (its note or error), LIMITS filled in."""
    return message.format(**LIMITS) if message else message


def filled(field: Field) -> Field:
    """`field` as a page shows it: its texts with LIMITS filled in."""
    return dataclasses.replace(field, note=field_text(field.note), error=field_text(field.error))


def filled_fields() -> dict[str, Field]:
    """FIELDS as a page shows them (filled())."""
    return {key: filled(f) for key, f in FIELDS.items()}


def shown(cfg: Config, key: str) -> Any:
    """The value `cfg` holds for this setting, as the database would keep it."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)
    if isinstance(value, tuple):
        return list(value)
    return value


def as_text(field: Field, value: Any) -> str:
    """A stored value as its form field shows it."""
    if field.kind in ("lines", "words"):
        return "\n".join(str(v) for v in value or ())
    if field.kind == "bool":
        return "1" if value else "0"
    return "" if value is None else str(value)


def parse(field: Field, text: str) -> Any:
    """What was typed in a field, as it would be stored. FieldProblem if it cannot be."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if field.kind == "pem":
        return text.strip()  # as config.py keeps it
    if field.kind in ("lines", "words"):
        parts = text.split("\n") if field.kind == "lines" else re.split(r"[\s,;]+", text)
        values: list[str] = []
        for part in parts:
            part = _clean(part)
            if part and part.casefold() not in {v.casefold() for v in values}:
                values.append(part)
        if len(values) > LIST_MAX:
            raise FieldProblem(field.key, "{max} values at most.".format(max=LIST_MAX))
        return values
    value = _clean(text)
    if len(value) > TEXT_MAX:
        raise FieldProblem(field.key, "{max} characters at most.".format(max=TEXT_MAX))
    if field.kind == "int":
        if not re.fullmatch(r"[0-9]{1,8}", value):
            raise FieldProblem(field.key, field_text(field.error))
        return int(value)
    if field.kind in ("choice", "bool"):
        if value not in {c for c, _name in field.choices}:
            raise FieldProblem(field.key, field_text(field.error))
        return value == "1" if field.kind == "bool" else value
    if field.key == "web.login_domain":
        value = value.lstrip("@")
    return value


def parse_lenient(field: Field, text: str) -> Any:
    """What was typed in a refused field, to show it again as typed (not stored)."""
    text = text.replace(CRLF, LF).replace(CR, LF)
    if field.kind == "pem":
        return text.strip()[:MAX_PEM_SHOWN]
    if field.kind in ("lines", "words"):
        return [_clean(p)[:TEXT_MAX] for p in text.split(LF) if _clean(p)][:LIST_MAX * 2]
    return _clean(text)[:TEXT_MAX]


def _clean(text: str) -> str:
    """One value as typed: no control characters, white space at its ends dropped."""
    return "".join(c for c in text if ord(c) >= 32 and ord(c) != 127).strip()


def check(field: Field, value: Any, path: Path) -> None:
    """Validate one value as config.py does, with the page's own message (FieldProblem)."""
    if field.required and value in ("", [], None):
        raise FieldProblem(field.key, field_text(field.error))
    if field.key == "cucm.axl_version" and not AXL_VERSION_RE.fullmatch(str(value)):
        raise FieldProblem(field.key, field_text(field.error))
    if field.key == "cucm.api_user" and (name_problem(value) is not None or ":" in value):
        raise FieldProblem(field.key, field_text(field.error))
    if field.kind == "lines" and any(name_problem(v) is not None for v in value):
        bad = next(v for v in value if name_problem(v) is not None)
        raise FieldProblem(field.key, "“{name}”: {error}".format(name=bad[:MAX_NAME], error=field_text(field.error)))
    if field.kind == "pem" and value:  # every certificate field (CUCM's, Unity Connection's)
        if len(value) > config_mod.MAX_PEM or "-----BEGIN CERTIFICATE-----" not in value:
            raise FieldProblem(field.key, field_text(field.error))
        try:
            soap.tls_context(value)
        except soap.CucmError:
            raise FieldProblem(field.key, "This text is not a readable PEM certificate: paste the whole certificate, "
                                          "the -----BEGIN CERTIFICATE----- and -----END CERTIFICATE----- lines "
                                          "included.")
    try:
        config_mod.parse({}, path, {field.key: value})
    except ConfigError:
        raise FieldProblem(field.key, field_text(field.error)) from None


def problems(values: Mapping[str, Any], path: Path) -> dict[str, str]:
    """{key: the page's message} for the values that cannot be used, each checked on its own."""
    out = {}
    for key, value in values.items():
        try:
            check(FIELDS[key], value, path)
        except FieldProblem as problem:
            out[key] = problem.message
    return out


def whole(path: Path, overrides: Mapping[str, Any]) -> Config:
    """The configuration the file and these settings give, validated as at start (ConfigError)."""
    return config_mod.load(path, {k: v for k, v in overrides.items() if v is not None})


# Problems of the configuration as a whole, as the pages say them (and the field they concern).
WHOLE_PROBLEMS = (
    ("web.admin_groups and web.admin_users are both empty", "web.admin_groups",
     "The administration groups and accounts are both empty: nobody could log in to the configuration site."),
)


def whole_problem(exc: ConfigError) -> tuple[str | None, str]:
    """(the field it concerns or None, the page's message) for a refused configuration."""
    text = str(exc)
    for fragment, key, message in WHOLE_PROBLEMS:
        if fragment in text:
            return key, message
    return None, "The complete configuration is refused ({reason}).".format(reason=text)


def startable(cfg: Config) -> str | None:
    """Why the service could not start normally with `cfg` (the page's message), or None. The
    same settings as cli.setup_needs (its password is never unset by a page)."""
    if not cfg.cucm_set:
        return ("The CUCM publisher and Cisco UMB's AXL account must stay set: without them, Cisco UMB would restart "
                "in setup mode.")
    return None


def digest(settings: Mapping[str, Any], keys: Iterable[str], extra: object = None) -> str:
    """A short digest of the settings a page shows (and of `extra`, e.g. when the password
    was set): a page saved over settings changed since it was shown is refused."""
    shown_now = {k: settings.get(k) for k in sorted(keys)}
    text = json.dumps([shown_now, extra], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:20]
