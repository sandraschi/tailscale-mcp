"""The metrics server must not listen on the network unless asked to (Windows Firewall prompt)."""

from unittest.mock import MagicMock

import pytest

from tailscalemcp import __main__ as entry


@pytest.mark.parametrize(("env", "addr"), [(None, "127.0.0.1"), ("192.0.2.1", "192.0.2.1")])
def test_metrics_server_bind_address(monkeypatch, env, addr):
    calls = []
    monkeypatch.setattr(entry, "start_http_server", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(entry, "Info", MagicMock())
    monkeypatch.delenv("PROMETHEUS_HOST", raising=False)
    if env:
        monkeypatch.setenv("PROMETHEUS_HOST", env)

    entry.setup_prometheus_metrics(19091)

    assert calls == [((19091,), {"addr": addr})]
