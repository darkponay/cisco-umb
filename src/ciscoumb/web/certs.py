"""The certificate chain a server presents, for “Use the Certificate Presented by …”.

Cisco UMB connects to the server's TLS port (CUCM's 8443) WITHOUT checking its certificate
(that is the point: it is not trusted yet), reads the chain the server sends, and shows each
certificate's subject, issuer, validity and SHA-256 fingerprint. The admin compares the
fingerprint with the server's own page (Cisco Unified OS Administration > Security >
Certificate Management, "tomcat") before using it: only that comparison makes the certificate
trustworthy. Nothing is sent to the server but the TLS handshake (no password).

The certificates are decoded here with a small DER reader (the standard library has no
public one): only what the page shows is read, and a certificate it cannot read is still
listed with its fingerprint.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime

CUCM_TLS_PORT = 8443
FETCH_SECONDS = 10.0
MAX_CHAIN = 10  # certificates kept from what the server sends

_NAMES = {  # attribute types as CUCM's (and OpenSSL's) pages name them
    "2.5.4.3": "CN", "2.5.4.6": "C", "2.5.4.7": "L", "2.5.4.8": "ST", "2.5.4.10": "O", "2.5.4.11": "OU",
    "2.5.4.5": "serialNumber", "1.2.840.113549.1.9.1": "emailAddress", "0.9.2342.19200300.100.1.25": "DC",
}
_STRINGS = {0x0C: "utf-8", 0x13: "ascii", 0x16: "ascii", 0x14: "latin-1", 0x1E: "utf-16-be", 0x1C: "utf-32-be"}
_SAN = "2.5.29.17"
_BASIC_CONSTRAINTS = "2.5.29.19"


class CertError(Exception):
    """The chain could not be read (the server unreachable, no TLS...). The message is in English."""


@dataclass(frozen=True)
class CertInfo:
    """One certificate of the chain, as the page shows it."""

    der: bytes
    subject: str
    issuer: str
    not_before: str  # ISO (UTC), "" when unreadable
    not_after: str
    names: tuple[str, ...]  # subjectAltName: DNS names and IP addresses
    ca: bool  # basicConstraints CA:TRUE
    readable: bool = True

    @property
    def sha256(self) -> str:
        """As CUCM and OpenSSL write it: upper-case hex pairs separated by ":"."""
        digest = hashlib.sha256(self.der).hexdigest().upper()
        return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))

    @property
    def self_signed(self) -> bool:
        return self.readable and self.subject == self.issuer

    @property
    def expired(self) -> bool:
        return bool(self.not_after) and datetime.fromisoformat(self.not_after) < datetime.now(UTC)

    @property
    def pem(self) -> str:
        return ssl.DER_cert_to_PEM_cert(self.der)


def chain_pem(chain: list[CertInfo]) -> str:
    """The certificate to trust, as a certificate field (“CUCM Certificate”) takes it: ONLY
    the one the server presented as its own (the first), the one the admin compares with
    Cisco Unified OS Administration. The others a server sends are not checked to sign it:
    someone on the way could add the server's real certificate to a chain of their own, and
    the comparison would pass on the wrong line. To trust a CA (renewals by the same CA),
    paste the CA's PEM."""
    return chain[0].pem.strip() + "\n"


async def presented_chain(host: str, port: int = CUCM_TLS_PORT, timeout: float = FETCH_SECONDS) -> list[CertInfo]:
    """The chain `host` presents on `port`, leaf first, read without checking it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # not trusted yet: the admin compares the fingerprint
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx), timeout)
    except TimeoutError:
        raise CertError(f"{host}:{port} did not answer within {timeout:g} seconds") from None
    except ssl.SSLError as exc:
        raise CertError(f"TLS failed with {host}:{port}: {exc.reason or exc}") from None
    except OSError as exc:
        raise CertError(f"cannot connect to {host}:{port}: {exc.strerror or exc}") from None
    try:
        tls = writer.get_extra_info("ssl_object")
        chain: list[bytes] = []
        unverified = getattr(tls, "get_unverified_chain", None)  # Python 3.13+
        if unverified is not None:
            chain = [bytes(c) for c in (unverified() or [])]
        if not chain:
            leaf = tls.getpeercert(binary_form=True) if tls is not None else None
            chain = [leaf] if leaf else []
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except (TimeoutError, OSError, ssl.SSLError):
            pass
    if not chain:
        raise CertError(f"{host}:{port} presented no certificate")
    return [describe(der) for der in chain[:MAX_CHAIN]]


# ----- a small DER reader: what the page shows of a certificate ------------------------


def describe(der: bytes) -> CertInfo:
    """Subject, issuer, validity, names and CA flag of a DER certificate. One that cannot be
    read is still described by its fingerprint (readable False)."""
    try:
        return _describe(der)
    except (ValueError, IndexError, UnicodeDecodeError):
        return CertInfo(der=der, subject="?", issuer="?", not_before="", not_after="", names=(), ca=False,
                        readable=False)


def _tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """(tag, value, next position) of the DER element at `pos`."""
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        count = length & 0x7F
        if not 1 <= count <= 4:
            raise ValueError("bad DER length")
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    end = pos + length
    if end > len(data):
        raise ValueError("truncated DER")
    return tag, data[pos:end], end


def _items(data: bytes) -> list[tuple[int, bytes]]:
    out, pos = [], 0
    while pos < len(data):
        tag, value, pos = _tlv(data, pos)
        out.append((tag, value))
    return out


def _oid(value: bytes) -> str:
    first = value[0]
    parts = [min(first // 40, 2), first - 40 * min(first // 40, 2)]
    number = 0
    for byte in value[1:]:
        number = (number << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(number)
            number = 0
    return ".".join(str(p) for p in parts)


def _text(tag: int, value: bytes) -> str:
    return value.decode(_STRINGS.get(tag, "latin-1"), errors="replace")


def _name(value: bytes) -> str:
    """A Name, as "CN=..., O=..., C=..." in its own order."""
    parts = []
    for _, rdn in _items(value):  # SET OF AttributeTypeAndValue
        for _, pair in _items(rdn):
            (oid_tag, oid), (tag, text) = _items(pair)[:2]
            key = _oid(oid)
            parts.append(f"{_NAMES.get(key, key)}={_text(tag, text)}")
    return ", ".join(parts)


def _time(tag: int, value: bytes) -> str:
    text = value.decode("ascii")
    if tag == 0x17:  # UTCTime: YYMMDDHHMMSSZ
        year = int(text[:2])
        text = f"{2000 + year if year < 50 else 1900 + year}{text[2:]}"
    moment = datetime.strptime(text.rstrip("Z")[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return moment.isoformat()


def _describe(der: bytes) -> CertInfo:
    tag, cert, _ = _tlv(der, 0)
    if tag != 0x30:
        raise ValueError("not a certificate")
    tbs = _items(_items(cert)[0][1])
    if tbs[0][0] == 0xA0:  # [0] version
        tbs = tbs[1:]
    # serialNumber, signature, issuer, validity, subject, subjectPublicKeyInfo, [1], [2], [3] extensions
    issuer = _name(tbs[2][1])
    (t1, v1), (t2, v2) = _items(tbs[3][1])[:2]
    subject = _name(tbs[4][1])
    names: list[str] = []
    ca = False
    for ext_tag, ext in tbs[6:]:
        if ext_tag != 0xA3:
            continue
        for _, extension in _items(_items(ext)[0][1]):
            parts = _items(extension)
            key, payload = _oid(parts[0][1]), parts[-1][1]
            if key == _SAN:
                for name_tag, name in _items(_items(payload)[0][1]):
                    if name_tag == 0x82:  # dNSName
                        names.append(name.decode("ascii", errors="replace"))
                    elif name_tag == 0x87 and len(name) in (4, 16):  # iPAddress
                        names.append(str(ipaddress.ip_address(name)))
            elif key == _BASIC_CONSTRAINTS:
                inner = _items(_items(payload)[0][1])
                ca = bool(inner) and inner[0][0] == 0x01 and inner[0][1] != b"\x00"
    return CertInfo(der=der, subject=subject, issuer=issuer, not_before=_time(t1, v1), not_after=_time(t2, v2),
                    names=tuple(names), ca=ca)
