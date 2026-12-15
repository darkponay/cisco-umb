"""CUNI notifications: SOAP subscribe, and parsing of the events CUC posts back.

The subscribe envelope is the one from Cisco's cuni_notification_logger.py
sample. Subscribing again with the same callback URL replaces the previous
subscription, so renewal is simply another subscribe.
"""

from __future__ import annotations

import datetime
import logging
import threading
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from xml.parsers import expat
from xml.sax.saxutils import escape

from ciscoumb.bridge.config import Config
from ciscoumb.bridge.cuc import CucClient
from ciscoumb.bridge.httpc import HttpError
from ciscoumb.bridge.sync import Bridge

log = logging.getLogger(__name__)

SERVICE_PATH = "/messageeventservice/services/MessageEventService"
MAX_USERS = 500
MAX_EVENT_BYTES = 1 << 20


class CuniError(Exception):
    pass


@dataclass
class Event:
    event_type: str
    mailbox_id: str
    message_ids: list


def subscribe_envelope(aliases: list, callback_url: str, expires: datetime.datetime) -> str:
    users = "".join(f"<even:string>{escape(alias)}</even:string>" for alias in aliases)
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
        ' xmlns:even="http://unity.cisco.com/messageeventservice/event"'
        ' xmlns:even1="http://event.messageeventservice.unity.cisco.com">'
        "<soapenv:Header/><soapenv:Body><even:subscribe><even:resourceType/>"
        "<even:eventTypeList><even:string>ALL_EVENTS</even:string></even:eventTypeList>"
        f"<even:resourceIdList>{users}</even:resourceIdList>"
        "<even:callbackServiceInfo>"
        f"<even1:callbackServiceUrl>{escape(callback_url)}</even1:callbackServiceUrl>"
        "</even:callbackServiceInfo>"
        f"<even:expiration>{expires.isoformat(timespec='seconds')}</even:expiration>"
        "<even:keepAliveInterval>1</even:keepAliveInterval>"
        "</even:subscribe></soapenv:Body></soapenv:Envelope>"
    )


def _refuse_dtd(*_) -> None:
    raise CuniError("refused XML document")


def _parse(body: bytes) -> ElementTree.Element:
    if len(body) > MAX_EVENT_BYTES:
        raise CuniError("refused XML document")
    # Checked by a parser and not by searching the bytes, which UTF-16 would escape.
    checker = expat.ParserCreate()
    checker.StartDoctypeDeclHandler = _refuse_dtd
    try:
        checker.Parse(body, True)
        return ElementTree.fromstring(body)
    except (expat.ExpatError, ElementTree.ParseError) as err:
        raise CuniError("invalid XML document") from err


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_event(body: bytes) -> Event:
    root = _parse(body)
    event = root if _local(root.tag) == "messageEvent" else None
    if event is None:
        event = next(
            (item for item in root.iter() if _local(item.tag) == "messageEvent"), None
        )
    if event is None:
        raise CuniError("no messageEvent in document")
    return Event(
        event_type=event.get("eventType", ""),
        mailbox_id=event.get("mailboxId", ""),
        message_ids=[
            item.get("messageId", "")
            for item in event.iter()
            if _local(item.tag) == "messageInfo"
        ],
    )


def check_soap_response(body: bytes) -> None:
    root = _parse(body)
    for item in root.iter():
        if _local(item.tag) == "Fault":
            text = "".join(item.itertext()).strip()
            raise CuniError(f"subscribe refused: {text[:200]}")


def subscribe(cuc: CucClient, aliases: list, callback_url: str, lifetime_hours: int) -> None:
    expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        hours=lifetime_hours
    )
    check_soap_response(
        cuc.soap(SERVICE_PATH, subscribe_envelope(aliases, callback_url, expires))
    )


class Subscriber(threading.Thread):
    """Keeps the CUNI subscription alive. Failures only cost latency, never data."""

    def __init__(self, config: Config, cuc: CucClient, bridge: Bridge, stop: threading.Event):
        super().__init__(name="cuni", daemon=True)
        self.config = config
        self.cuc = cuc
        self.bridge = bridge
        self.stop_event = stop
        self.last_aliases: tuple = ()
        self.last_error = ""

    def _aliases(self) -> tuple:
        return tuple(sorted(box.user.alias for box in self.bridge.mailboxes.values())[:MAX_USERS])

    def renew(self) -> bool:
        aliases = self._aliases()
        if not aliases:
            return False
        if len(self.bridge.mailboxes) > MAX_USERS:
            log.warning("CUNI covers %d of %d users", MAX_USERS, len(self.bridge.mailboxes))
        try:
            subscribe(
                self.cuc,
                list(aliases),
                self.config.cuni_callback_url,
                self.config.cuni_lifetime_hours,
            )
        except (HttpError, CuniError) as err:
            self.last_error = str(err)
            log.warning("CUNI subscribe failed, polling only: %s", err)
            return False
        self.last_aliases = aliases
        self.last_error = ""
        log.info("CUNI subscription renewed for %d users", len(aliases))
        return True

    def run(self) -> None:
        renew_every = self.config.cuni_renew_hours * 3600
        next_renew = 0.0
        waited = 0.0
        while not self.stop_event.wait(30):
            waited += 30
            if self._aliases() != self.last_aliases or waited >= next_renew:
                if self.renew():
                    next_renew = waited + renew_every
