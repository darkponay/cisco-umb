from ciscoumb.net import parse_ip
from ciscoumb.proxy import client_ip

TRUSTED = frozenset({parse_ip("127.0.0.1"), parse_ip("::1")})


def test_direct_request_uses_the_peer():
    assert client_ip("10.1.1.1", None, TRUSTED) == "10.1.1.1"
    assert client_ip("10.1.1.1", "6.6.6.6", TRUSTED) == "10.1.1.1"  # untrusted peer: header ignored


def test_through_apache_only_the_last_address_counts():
    assert client_ip("127.0.0.1", "10.1.1.1", TRUSTED) == "10.1.1.1"
    assert client_ip("127.0.0.1", "6.6.6.6, 10.1.1.1", TRUSTED) == "10.1.1.1"
    # A local program going through Apache: never walk back to the forged address.
    assert client_ip("::1", "10.1.1.1, 127.0.0.1", TRUSTED) == "127.0.0.1"


def test_unix_socket():
    assert client_ip(None, "10.1.1.1", TRUSTED, via_socket=True) == "10.1.1.1"
    assert client_ip(None, None, TRUSTED, via_socket=True) is None


def test_unusable_values():
    assert client_ip("127.0.0.1", "garbage", TRUSTED) is None
    assert client_ip(None, "10.1.1.1", TRUSTED) is None
    assert client_ip("127.0.0.1", "", TRUSTED) is None  # from Apache but without a client address
