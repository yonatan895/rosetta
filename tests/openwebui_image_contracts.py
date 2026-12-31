"""Open WebUI contracts that run inside the pinned upstream image.

Not collected by default; needs Docker and the images.txt digest (never pulled here, ~1 GB),
else it skips. CI runs it in its own job that refuses skips. Locally, under the heavy lock:
  flock ~/.cache/agent-tmp/mainframe-rag-heavy.lock mfr-pytest <worktree> <this file>"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FILES = REPO / "charts" / "rosetta" / "files" / "openwebui"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"owui_{name}", FILES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ca_trust = _load("ca_trust")


def _cert(tmp_path, name):
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    return key, crt


def _drop_line(pem):
    """One full 64-character body line missing: still valid base64."""
    lines = pem.splitlines(keepends=True)
    body = [i for i, line in enumerate(lines) if len(line.strip()) == 64]
    assert len(body) > 3
    del lines[body[len(body) // 2]]
    return "".join(lines)


def _owui_image():
    lines = (REPO / "images.txt").read_text(encoding="utf-8").splitlines()
    ref, digest = next(line.split()[:2] for line in lines
                       if line.startswith("ghcr.io/open-webui/open-webui:"))
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    image = f"{ref.rsplit(':', 1)[0]}@{digest}"
    if shutil.which("docker") is None:
        pytest.skip("docker is required")
    probe = subprocess.run(["docker", "image", "inspect", image], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("the pinned Open WebUI image is not present locally")
    return image


def _in_image(image, *args, mounts=(), env=(), timeout=240):
    cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
           "--user", "1000700000:0", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "-w", "/tmp"]
    for src, dst, mode in mounts:
        cmd += ["-v", f"{src}:{dst}:{mode}"]
    for item in env:
        cmd += ["-e", item]
    return subprocess.run([*cmd, "--entrypoint", "python3", image, *args],
                          capture_output=True, text=True, timeout=timeout, check=False)


TLS_PROBE = """
import asyncio, os, ssl, subprocess, sys, threading, http.server
import httpx, aiohttp
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
srv.RequestHandlerClass.do_GET = lambda h: (h.send_response(404 if h.path == "/gone" else 200), h.end_headers(),
                                            h.wfile.write(b'{"authorization_endpoint": "x"}' if h.path == "/idp" else b"<html>"))
srv.RequestHandlerClass.log_message = lambda *a: None
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.set_ciphers("DEFAULT@SECLEVEL=0"); c.load_cert_chain("/probe/leaf.crt", "/probe/leaf.key")
srv.socket = c.wrap_socket(srv.socket, server_side=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"https://localhost:{srv.server_address[1]}/"
for page in ("idp", "gone", "html"):
    with open("/probe/signin_check.py") as program:
        done = subprocess.run([sys.executable, "-I", "-"], stdin=program, capture_output=True, text=True,
                              env={**os.environ, "OPENID_PROVIDER_URL": url + page})
    print("sign-in", page, done.returncode, done.stdout + done.stderr.strip(), flush=True)
async def main():
    async with httpx.AsyncClient() as h:
        print("httpx", (await h.get(url)).status_code)
    async with aiohttp.ClientSession() as s:
        async with s.get(url, ssl=True) as r:
            print("aiohttp", r.status)
asyncio.run(main())
"""


def test_ca_trust_in_the_pinned_image_refuses_a_corrupt_bundle_and_makes_tls_work(tmp_path):
    # Runs as the init step does (read-only root, arbitrary UID, no network); httpx serves
    # sign-in and aiohttp token refresh, so both must trust the IdP CA. The sign-in check of prove.sh says the same.
    image = _owui_image()
    ca_dir, trust, probe = tmp_path / "idp-ca", tmp_path / "trust", tmp_path / "probe"
    for d in (ca_dir, trust, probe):
        d.mkdir()
        d.chmod(0o777)
    ca_key, ca_crt = _cert(tmp_path, "idp-root")
    (ca_dir / "ca_trust.py").write_bytes((FILES / "ca_trust.py").read_bytes())
    mounts = [(ca_dir, "/etc/rosetta/idp-ca", "ro"), (trust, "/etc/rosetta/ca-trust", "rw")]
    script = "/etc/rosetta/idp-ca/ca_trust.py"

    (ca_dir / "ca.crt").write_text(_drop_line(ca_crt.read_text()))
    bad = _in_image(image, "-I", script, mounts=mounts)
    assert bad.returncode == 1 and ca_trust.REFUSAL in bad.stderr
    assert not (trust / "ca-bundle.crt").exists()

    (ca_dir / "ca.crt").write_text(ca_crt.read_text())
    good = _in_image(image, "-I", script, mounts=mounts)
    assert good.returncode == 0, good.stderr
    assert good.stdout == "ca-trust: 1 IdP certificate(s) added to the public trust stores\n"

    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                    "-keyout", str(probe / "leaf.key"), "-out", str(probe / "leaf.csr")],
                   check=True, capture_output=True)
    (probe / "ext.cnf").write_text("subjectAltName=DNS:localhost\n")
    subprocess.run(["openssl", "x509", "-req", "-in", str(probe / "leaf.csr"), "-CA", str(ca_crt),
                    "-CAkey", str(ca_key), "-CAcreateserial", "-days", "1",
                    "-extfile", str(probe / "ext.cnf"), "-out", str(probe / "leaf.crt")],
                   check=True, capture_output=True)
    (probe / "probe.py").write_text(TLS_PROBE)
    (probe / "signin_check.py").write_bytes((REPO / "scripts/airgap/signin_check.py").read_bytes())
    for f in probe.iterdir():
        f.chmod(0o644)
    trusted = _in_image(image, "-I", "/probe/probe.py",
                        mounts=[(probe, "/probe", "ro"), (trust, "/etc/rosetta/ca-trust", "ro")],
                        env=["SSL_CERT_FILE=/etc/rosetta/ca-trust/ca-bundle.crt"])
    said = trusted.stdout.splitlines()
    assert said[0] == "sign-in idp 0 " and said[3:] == ["httpx 200", "aiohttp 200"], trusted.stdout + trusted.stderr[-400:]
    assert said[1].startswith("sign-in gone 1 FAIL: ") and "answers with HTTP 404" in said[1]
    assert said[2].startswith("sign-in html 1 FAIL: ") and "is not the discovery page" in said[2]
    untrusted = _in_image(image, "-I", "/probe/probe.py", mounts=[(probe, "/probe", "ro")])
    assert untrusted.returncode != 0 and "httpx 200" not in untrusted.stdout
    assert untrusted.stdout.startswith("sign-in idp 1 FAIL: ") and "Set OPENWEBUI_IDP_CA_FILE" in untrusted.stdout

    # A valid certificate below an issuing CA, of which the file holds that CA without its root; then a key too short.
    (tmp_path / "ca.cnf").write_text("basicConstraints=critical,CA:TRUE\n")
    for name, bits, issuer, ext in (("issuing", 2048, "idp-root", tmp_path / "ca.cnf"), ("leaf", 2048, "issuing", probe / "ext.cnf"),
                                    ("short", 1024, "idp-root", probe / "ext.cnf")):
        subprocess.run(["openssl", "req", "-newkey", f"rsa:{bits}", "-nodes", "-subj", f"/CN={name}",
                        "-keyout", str(tmp_path / f"{name}.key"), "-out", str(tmp_path / f"{name}.csr")], check=True, capture_output=True)
        subprocess.run(["openssl", "x509", "-req", "-in", str(tmp_path / f"{name}.csr"), "-CA", str(tmp_path / f"{issuer}.crt"),
                        "-CAkey", str(tmp_path / f"{issuer}.key"), "-CAcreateserial", "-days", "1", "-extfile", str(ext),
                        "-out", str(tmp_path / f"{name}.crt")], check=True, capture_output=True)
    for trusts, serves, told in (("issuing", "leaf", "Set OPENWEBUI_IDP_CA_FILE"), ("idp-root", "short", "is not accepted: EE certificate key too weak")):
        (ca_dir / "ca.crt").write_text((tmp_path / f"{trusts}.crt").read_text())
        made = _in_image(image, "-I", script, mounts=mounts)
        assert made.returncode == 0, made.stderr
        for kind in ("crt", "key"):
            (probe / f"leaf.{kind}").write_text((tmp_path / f"{serves}.{kind}").read_text())
        ran = _in_image(image, "-I", "/probe/probe.py", mounts=[(probe, "/probe", "ro"), (trust, "/etc/rosetta/ca-trust", "ro")],
                        env=["SSL_CERT_FILE=/etc/rosetta/ca-trust/ca-bundle.crt"])
        first = ran.stdout.splitlines()[0]
        assert first.startswith("sign-in idp 1 FAIL: ") and told in first and "expired" not in first, ran.stdout + ran.stderr[-400:]


ROLE_PROBE = """
import asyncio, json, sys, types
from fastapi import HTTPException
import open_webui.utils.oauth as o
cfg = types.SimpleNamespace(ENABLE_OAUTH_ROLE_MANAGEMENT=True, OAUTH_ROLES_CLAIM="roles",
                            OAUTH_ALLOWED_ROLES=["docs-user"], OAUTH_ADMIN_ROLES=["docs-admin"],
                            DEFAULT_USER_ROLE="pending")
async def runtime_config():
    return cfg
async def user_count(*a, **k):
    return 5
o.get_oauth_runtime_config = runtime_config
o.Users.get_num_users = user_count
manager = o.OAuthManager.__new__(o.OAuthManager)
async def role(stored, claims):
    user = types.SimpleNamespace(role=stored) if stored else None
    try:
        return await manager.get_user_role(user, claims)
    except HTTPException as e:
        return f"HTTP {e.status_code}"
async def main():
    cases = json.loads(sys.argv[1])
    print(json.dumps([await role(stored, claims) for stored, claims in cases]))
asyncio.run(main())
"""


def test_pinned_role_mapping_needs_a_roles_claim_on_every_sign_in(tmp_path):
    # docs/deploy.md (AD FS) relies on v0.13.4 get_user_role on every sign-in: no roles claim
    # keeps the stored role (admin stays admin); a claim with no allowed value is a 403.
    image = _owui_image()
    probe = tmp_path / "probe"
    probe.mkdir()
    probe.chmod(0o755)
    (probe / "role_probe.py").write_text(ROLE_PROBE)
    (probe / "role_probe.py").chmod(0o644)
    cases = [["admin", {}], [None, {}], ["admin", {"roles": ["signed-in"]}],
             ["user", {"roles": "signed-in"}], ["admin", {"roles": ["signed-in", "docs-user"]}],
             [None, {"roles": ["signed-in", "docs-admin"]}], ["user", {"roles": ["docs-admin"]}]]
    r = _in_image(image, "/probe/role_probe.py", json.dumps(cases),
                  mounts=[(probe, "/probe", "ro")],
                  env=["PYTHONPATH=/app/backend", "DATA_DIR=/tmp", "HOME=/tmp", "WEBUI_SECRET_KEY=x",
                       "OFFLINE_MODE=true", "HF_HUB_OFFLINE=1", "VECTOR_DB=pgvector", "ENABLE_OTEL=false"])
    assert r.returncode == 0, r.stderr[-600:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == [
        "admin", "pending", "HTTP 403", "HTTP 403", "user", "admin", "admin"]


KEY_PROBE = """
import asyncio, json, sys, time, types
import open_webui.config  # brings the tables of a new store
import open_webui.utils.auth as auth
from open_webui.internal.db import get_async_db_context
from open_webui.models.users import ApiKey
from starlette.requests import Request
pipe = {"__name__": "docs_pipe"}
exec(open("/probe/pipe.py").read(), pipe)
user, now = types.SimpleNamespace(id="u1", role="user"), int(time.time())
async def found(*a, **k):
    return user
async def yes(*a, **k):
    return True
auth.get_current_user_by_api_key, auth.is_valid_token = found, yes
auth.Users.get_user_by_id = auth.Users.update_last_active_by_id = found
async def asked(token):
    request = Request({"type": "http", "headers": [], "path": "/", "app": types.SimpleNamespace(state=types.SimpleNamespace())})
    bearer = types.SimpleNamespace(credentials=token)
    await auth.get_current_user(request, None, None, bearer)
    return await pipe["Pipe"]().pipe({"messages": [{"role": "user", "content": "/try x"}], "metadata": {"task": "title_generation"}}, {"id": "u1"}, __request__=request)
async def main():
    seen = []
    for made in ([], [now - 60], [now - 9 * 3600]):
        async with get_async_db_context() as db:
            for row in [await db.get(ApiKey, "k1")]:
                if row is not None:
                    await db.delete(row)
                    await db.commit()
            for at in made:
                db.add(ApiKey(id="k1", user_id="u1", key="sk-x", created_at=at, updated_at=now))
                await db.commit()
        seen.append(json.loads(await asked("sk-x"))["code"])
    print(json.dumps([seen, await asked(auth.create_token({"id": "u1"})) == pipe["TASK_REPLY"]]))
asyncio.run(main())
"""


def test_the_pinned_release_says_how_a_request_signed_in_and_when_its_key_was_made(tmp_path):
    """What docs_pipe_drafts.py relies on (ADR-0007 V2): after an import that changes either, no draft is taken, so this test must fail first."""
    probe = tmp_path / "probe"
    probe.mkdir()
    probe.chmod(0o755)
    for name, text in (("key_probe.py", KEY_PROBE), ("pipe.py", "".join((FILES / f"{one}.py").read_text() for one in ("docs_pipe", "docs_pipe_drafts")))):
        (probe / name).write_text(text)
        (probe / name).chmod(0o644)
    r = _in_image(_owui_image(), "/probe/key_probe.py", mounts=[(probe, "/probe", "ro")],
                  env=["PYTHONPATH=/app/backend", "DATA_DIR=/tmp", "HOME=/tmp", "WEBUI_SECRET_KEY=x",
                       "OFFLINE_MODE=true", "HF_HUB_OFFLINE=1", "VECTOR_DB=pgvector", "ENABLE_OTEL=false"])
    assert r.returncode == 0, r.stderr[-600:]
    # A key that may send one gets as far as the agent's address, which is not there.
    assert json.loads(r.stdout.strip().splitlines()[-1]) == [["not_known_to_be_a_key", "draft_not_tried", "key_too_old"], True]
