"""scripts/airgap/long_answer_check.sh and .py: the verdict on one browser connection held for a long time.

The server is a socket pair that speaks what Open WebUI's /ws/socket.io speaks to a browser."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time

import pytest
from scripts.airgap import long_answer_check

from tests.helpers_airgap import make_bin_tree, system_path

OPENED = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"


def _frame(payload: bytes, opcode: int = 1) -> bytes:
    size = bytes([len(payload)]) if len(payload) < 126 else bytes([126]) + len(payload).to_bytes(2, "big")
    return bytes([0x80 | opcode]) + size + payload


HELLO = _frame(b"0" + json.dumps({"sid": "s" * 120, "pingInterval": 100, "pingTimeout": 200}).encode())


def _checked(seconds: float, *sent: bytes, signs: int = 0, then_silent: bool = False):
    """The verdict on a server that sends `sent`, then `signs` signs of life 50 ms apart, then ends the
    connection or keeps it open and silent; and what the client sent."""
    client, server = socket.socketpair()
    client.settimeout(5)
    received = []

    def serve():
        with server:
            received.append(server.recv(4096))
            server.sendall(b"".join(sent))
            for _ in range(signs):
                time.sleep(0.05)
                try:
                    server.sendall(_frame(b"2"))
                    received.append(server.recv(64))
                except OSError:
                    return
            if then_silent:
                server.settimeout(5)
                while server.recv(64):
                    pass

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with client:
            return long_answer_check.check(client, "owui.example", seconds), received
    finally:
        thread.join(10)


def test_a_connection_that_still_brings_data_after_the_time_passes_and_each_sign_is_answered():
    (code, verdict), received = _checked(0.2, OPENED, HELLO, signs=20)
    assert code == 0 and "LONG_ANSWER_CHECK_PASSED=true" in verdict
    assert received[0].startswith(b"GET /ws/socket.io/?EIO=4&transport=websocket HTTP/1.1\r\nHost: owui.example\r\n")
    answers = [data for data in received[1:] if data]
    assert len(answers) >= 4
    # One masked text frame that holds "3", Open WebUI's expected reply.
    assert all(data[:2] == b"\x81\x81" and data[6] ^ data[2] == ord("3") for data in answers)


@pytest.mark.parametrize(("server", "ended"), [
    pytest.param({"signs": 2}, "was cut", id="cut"),
    pytest.param({"then_silent": True}, "brought nothing more", id="open-but-silent"),
])
def test_a_connection_that_ends_before_the_time_fails(server, ended):
    (code, verdict), _ = _checked(30, OPENED, HELLO, **server)
    assert code == 1 and f"{ended} after 0 seconds; 30 are needed. Leave LONG_ANSWER_CHECK_PASSED unset." in verdict


@pytest.mark.parametrize("sent", [
    pytest.param((b"HTTP/1.1 403 Forbidden\r\n\r\n",), id="refused"),
    pytest.param((OPENED, _frame(b"hello")), id="another-program"),
    pytest.param((), id="ended-at-once"),
])
def test_a_connection_that_never_opened_is_no_verdict_on_long_answers(sent):
    with pytest.raises(long_answer_check.NotChecked):
        _checked(30, *sent)


@pytest.mark.parametrize(("route", "want"), [
    pytest.param("600", (0, "owui.example 630"), id="above-the-route"),
    pytest.param("120", (0, "owui.example 330"), id="never-below-300"),
    pytest.param("0600", (0, "owui.example 630"), id="a-leading-zero-is-decimal"),
    pytest.param("3601", (2, "ROUTE_TIMEOUT_S must be an integer from 1 to 3600"), id="above-the-range"),
    pytest.param("10m", (2, "LONG ANSWER CHECK NOT DONE: stopped at the inputs"), id="not-a-number"),
])
def test_the_command_holds_the_connection_longer_than_any_permitted_answer(tmp_path, route, want):
    make_bin_tree(tmp_path, ["common.sh", "long_answer_check.sh"])
    done = subprocess.run(
        ["sh", str(tmp_path / "scripts/airgap/long_answer_check.sh")], cwd=tmp_path, capture_output=True, text=True,
        timeout=60, check=False, env={"PATH": system_path(tmp_path / "bin"), "AIRGAP_DRYRUN": "1",
                                      "NAMESPACE": "ns", "OPENWEBUI_HOST": "owui.example", "ROUTE_TIMEOUT_S": route})
    assert done.returncode == want[0] and want[1] in done.stdout + done.stderr, done.stderr
