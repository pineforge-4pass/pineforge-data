"""Use real HTTPS and real elapsed time to distinguish silence from a slow reply."""

import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from time import monotonic, sleep

import pytest

from pineforge_data.fetch import house


@pytest.mark.parametrize("steps", [
    pytest.param([4, 3.5, 0, "ok"], id="disconnects-and-backoff"),
    pytest.param(["limit", 0, "ok"], id="rate-wait-then-disconnect"),
    pytest.param(["slow"], id="slow-body"),
    pytest.param(["ok"], id="fast"),
])
def test_network_retry_notice(monkeypatch, steps):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("COINBASE")
    monkeypatch.setattr(adapter.source, "HOSTS", ["localhost"])
    monkeypatch.setattr(adapter.source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(loopback.Proxy, "timeout", 20)
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    original = loopback.Origin.do_GET
    received = []
    announced = []

    class Notices(io.StringIO):
        def write(self, words):
            if "Trying again." in words:
                announced.append(monotonic())
            return super().write(words)

    notices = Notices()
    monkeypatch.setattr(sys, "stderr", notices)

    def respond(handler):
        step = steps[len(received)]
        received.append(monotonic())
        if step == "ok":
            return original(handler)
        handler.server.calls.append(handler.path)
        handler.close_connection = True
        if step == "limit":
            handler.send_response(429)
            handler.send_header("Retry-After", "10")
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"{}")
        elif step == "slow":
            # Headers have arrived; keep making progress for over ten seconds.
            body = json.dumps([product]).encode()
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            for i in range(2):
                handler.wfile.write(body[i:i + 1])
                sleep(5.25)
            handler.wfile.write(body[2:])
        else:
            sleep(step)  # Disconnect without sending even the status line.

    monkeypatch.setattr(loopback.Origin, "do_GET", respond)
    with loopback.server({"/products": (200, [product])}) as calls:
        found = core.markets(adapter, "MIST")
    assert [item["tv"] for item in found] == ["MISTUSD"]
    assert calls == ["/products"] * len(steps)
    said = notices.getvalue()
    if steps[0] == "limit":
        assert received[1] - received[0] >= 10
        assert said == "Coinbase asked us to wait. Retrying in 10 seconds.\n"
    elif len(steps) == 4:
        # Neither failed connection alone reaches the threshold, even summed.
        assert said == "No answer from localhost yet. Trying again.\n"
        assert received[0] + 10 <= announced[0] <= received[2]
    else:
        assert said == ""
