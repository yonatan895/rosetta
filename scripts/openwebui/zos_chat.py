"""One Docs-path turn for the zos-read phase (ADR-0012), run inside the lane's client pod.

    kubectl exec -i pod/zos-read-client -- python3 - ARGS_JSON < zos_chat.py

ARGS_JSON: question, tag (64 hex), markers, secret ("file" | "wrong" | "none"), secret_file; with
statement_file (the mounted key) the user's groups are stated and signed as the Pipe does, without
it no groups are stated.
Streams one POST /v1/chat in the docs Pipe's shape and prints one ZOS_CHAT line of facts and
counts: never a secret value, and of the answer only a first line that is a z/OS line.
"""
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
import urllib.error
import urllib.request

MARKER = '[z/OS observation]'
ZOS_LINE_PREFIXES = (MARKER, "z/OS read of ")
PATH = "/v1/chat"


def group_statement(key: str, groups: list[str], path: str, audit: str, body: bytes) -> str:
    """The docs Pipe's x-rosetta-groups value for one request (checked by rosetta.agent.user_groups)."""
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    stated = base64.urlsafe_b64encode(json.dumps({"groups": groups}).encode()).decode()
    signed = "\n".join(("v1", stamp, nonce, path, audit, hashlib.sha256(body).hexdigest(), stated))
    return ".".join(("v1", stamp, nonce, stated, hmac.new(key.encode(), signed.encode(), hashlib.sha256).hexdigest()))


args = json.loads(sys.argv[1])
headers = {"content-type": "application/json", "accept": "text/event-stream"}
if args.get("tag"):
    headers["x-zos-audit-tag"] = args["tag"]
mode = args.get("secret", "none")
out: dict = {"status": None, "done": False, "pipe_secret": mode}
if mode == "file":
    try:
        with open(args["secret_file"], encoding="ascii") as fh:
            value = fh.read().strip()
    except (OSError, KeyError, UnicodeDecodeError):
        value = ""
    if value:
        headers["x-zos-pipe-secret"] = value
    else:
        out["error"] = "pipe_secret_unreadable"
elif mode == "wrong":
    headers["x-zos-pipe-secret"] = secrets.token_urlsafe(32)
elif mode != "none":
    out["error"] = "pipe_secret_mode"
body = json.dumps({"messages": [{"role": "user", "content": args["question"]}], "stream": True}).encode()
stated: list[str] | None = None
if "statement_file" in args:
    try:
        with open(args["statement_file"], encoding="ascii") as fh:
            statement_key = fh.read().strip()
    except (OSError, UnicodeDecodeError):
        statement_key = ""
    if statement_key:
        stated = args["groups"]
        headers["x-rosetta-groups"] = group_statement(statement_key, stated, PATH, headers["x-zos-audit-tag"], body)
    else:
        out["error"] = "statement_key_unreadable"
request = urllib.request.Request(args.get("url", "http://rag-agent:8080") + PATH, data=body,
                                 headers=headers, method="POST")
parts: list[str] = []
final: dict = {}


def stream() -> None:
    try:
        with urllib.request.urlopen(request, timeout=240) as response:
            out["status"] = response.status
            for raw in response:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data: "):
                    continue
                data = line[len("data: "):]
                if data == "[DONE]":
                    out["done"] = True
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if isinstance(chunk.get("error"), dict):  # the turn failed after its headers
                    code = chunk["error"].get("code")
                    out["error"] = code[:40] if isinstance(code, str) and code.isidentifier() else "stream_error"
                    continue
                choice = (chunk.get("choices") or [{}])[0]
                delta = (choice.get("delta") or {}).get("content")
                if delta:
                    parts.append(delta)
                if choice.get("finish_reason"):
                    final.clear()
                    final.update(choice)
    except urllib.error.HTTPError as exc:
        out["status"] = exc.code
    except OSError as exc:
        out["error"] = type(exc).__name__


if "error" not in out:  # a secret or key that cannot be read sends no request
    stream()
text = "".join(parts)
first = text.split("\n", 1)[0]
out.update(
    groups=stated,
    first_line=first[:400] if first.startswith(ZOS_LINE_PREFIXES) else "",
    marker_in_content=MARKER in text,
    fixture_seen=sorted(m for m in args.get("markers") or [] if m and m in text),
    content_chars=len(text),
    finish_reason=final.get("finish_reason"),
    citations=len(final.get("citations") or []),
    zos_observation=final.get("zos_observation"),
    feedback_suppressed=final.get("feedback_suppressed"),
)
print("ZOS_CHAT " + json.dumps(out, sort_keys=True))
