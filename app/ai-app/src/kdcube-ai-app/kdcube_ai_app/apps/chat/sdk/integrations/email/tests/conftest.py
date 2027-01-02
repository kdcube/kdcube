"""No mail test leaves the machine: a forgotten stand-in must fail here, never at a provider's server."""

import socket

import pytest

_HERE = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def _only_this_machine(monkeypatch):
    connect = socket.socket.connect

    def only_here(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in _HERE:
            raise OSError(f"a test tried to reach {address[0]}")
        return connect(self, address)

    def lookup(host, *args, **kwargs):
        if host not in _HERE:
            raise OSError(f"a test tried to look up {host}")
        return find(host, *args, **kwargs)

    find = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", only_here)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
