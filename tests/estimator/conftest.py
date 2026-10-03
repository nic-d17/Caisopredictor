"""Fixtures for the durable forecaster tests: the harness's anchor fixture, and sockets
blocked in the test process itself, so a unit test whose stub does not reach the network
function fails here rather than calling OASIS or Open-Meteo. Subprocesses started by the
harness block their own sockets."""

import socket

import pytest
from est_harness import anchor_tree

__all__ = ["anchor_tree"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise RuntimeError("network access is blocked in the forecaster tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
