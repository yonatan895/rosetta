#!/usr/bin/env python3
"""Does the way from Open WebUI to a browser carry an answer that takes longer than 300 seconds?

    long_answer_check.py HOST[:PORT] SECONDS     run by long_answer_check.sh (docs/deploy.md#long-answer-check)

A browser gets a running answer over one WebSocket (/ws/socket.io), on which Open WebUI sends a sign of
life at least every 25 seconds, also while the model is silent. This opens the same connection through the Route,
answers each sign as a browser does, and passes when one still arrives after SECONDS. The connection
needs no sign-in, none is sent, and no question is asked. Stdlib only. Exit 0 passed, 1 failed,
2 not checked."""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import sys
import time
from typing import BinaryIO

PATH = "/ws/socket.io/?EIO=4&transport=websocket"
CONNECT_S = 15.0
FRAME_MAX = 1 << 20
TEXT, CLOSE, PING, PONG = 1, 8, 9, 10


class NotChecked(Exception):
    """The check did not start; the text says why."""


def send(sock: socket.socket, opcode: int, payload: bytes) -> None:
    """One short frame, masked as a client's must be."""
    mask = os.urandom(4)
    sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask
                 + bytes(byte ^ mask[at % 4] for at, byte in enumerate(payload)))


def receive(stream: BinaryIO) -> tuple[int, bytes]:
    """The next frame as (opcode, payload); EOFError when the connection has ended."""
    def exactly(count: int) -> bytes:
        data = stream.read(count)
        if data is None or len(data) < count:
            raise EOFError
        return data

    first, second = exactly(2)
    size = second & 0x7F
    if size == 126:
        size = struct.unpack("!H", exactly(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", exactly(8))[0]
    if size > FRAME_MAX:
        raise EOFError
    return first & 0x0F, exactly(size)


def open_connection(sock: socket.socket, stream: BinaryIO, host: str) -> float:
    """The browser's WebSocket; returns the longest silence, in seconds, that the server announces."""
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET {PATH} HTTP/1.1\r\nHost: {host}\r\nOrigin: https://{host}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    status = stream.readline(1024).split()
    if len(status) < 2 or not status[0].startswith(b"HTTP/"):
        raise NotChecked(f"https://{host} did not answer as a web server")
    if status[1] != b"101":
        code = status[1].decode("ascii", "replace")[:3]
        raise NotChecked(f"https://{host} answered HTTP {code} instead of opening the connection that a browser gets "
                         "its answers on (/ws/socket.io)")
    while stream.readline(8192).strip():
        pass
    _, hello = receive(stream)
    try:
        told = json.loads(hello[1:]) if hello[:1] == b"0" else {}
        return min(120.0, (told["pingInterval"] + told["pingTimeout"]) / 1000)
    except (ValueError, KeyError, TypeError):
        raise NotChecked(f"https://{host} opened a connection, but not Open WebUI's") from None


def hold(sock: socket.socket, stream: BinaryIO, silence_s: float, seconds: float) -> tuple[bool, float, str]:
    """(whether something still arrived after `seconds`, when it ended, how it ended)."""
    start = time.monotonic()
    sock.settimeout(silence_s)
    try:
        while True:
            opcode, payload = receive(stream)
            if opcode == CLOSE:
                return False, time.monotonic() - start, "was closed"
            if opcode == PING:
                send(sock, PONG, payload[:125])
            elif opcode == TEXT and payload[:1] == b"2":
                send(sock, TEXT, b"3")
            if time.monotonic() - start >= seconds:
                return True, time.monotonic() - start, ""
    except socket.timeout:  # noqa: UP041 - an alias of TimeoutError only from Python 3.10
        return False, time.monotonic() - start, "brought nothing more"
    except (OSError, EOFError):
        return False, time.monotonic() - start, "was cut"


def check(sock: socket.socket, host: str, seconds: float) -> tuple[int, str]:
    """(exit code, verdict) over an open connection to the Route."""
    with sock.makefile("rb") as stream:
        try:
            silence_s = open_connection(sock, stream, host)
        except (OSError, EOFError):
            raise NotChecked(f"https://{host} ended the connection before it was open") from None
        lasted, ended, how = hold(sock, stream, silence_s, seconds)
    if lasted:
        return 0, (f"LONG ANSWER CHECK PASSED: one browser connection to https://{host} still brought data after "
                   f"{int(ended)} seconds, so the Route and what stands before it do not cut an answer of that length. "
                   "Set LONG_ANSWER_CHECK_PASSED=true.")
    return 1, (f"LONG ANSWER CHECK FAILED: the browser connection to https://{host} {how} after {int(ended)} seconds; "
               f"{int(seconds)} are needed. Leave LONG_ANSWER_CHECK_PASSED unset. If Open WebUI was restarted meanwhile, "
               "run this again; otherwise ask the platform team which router, load balancer or proxy ends a connection "
               "after that time.")


def connect(host: str) -> socket.socket:
    name, _, port = host.partition(":")
    try:
        plain = socket.create_connection((name, int(port or 443)), timeout=CONNECT_S)
        return ssl.create_default_context().wrap_socket(plain, server_hostname=name)
    except ssl.SSLCertVerificationError:
        raise NotChecked(f"this machine does not trust the certificate of https://{host}: name the site's CA file in "
                         "SSL_CERT_FILE") from None
    except (OSError, ValueError):
        raise NotChecked(f"cannot connect to https://{host} from this machine") from None


def main(argv: list[str]) -> int:
    host, seconds = argv[0], float(argv[1])
    try:
        with connect(host) as sock:
            code, verdict = check(sock, host, seconds)
    except (NotChecked, KeyboardInterrupt) as why:
        code, verdict = 2, (f"LONG ANSWER CHECK NOT DONE: {str(why) or 'it was interrupted'}. This says nothing about "
                            "long answers.")
    print(verdict)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
