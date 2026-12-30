"""Can Open WebUI reach the identity provider, and does it trust its certificate? Check f of prove.sh, on stdin in the
pod of Open WebUI: the request that a sign-in starts with, by the same client and with the pod's own CAs. It reads one
public page, signs in nowhere, and prints fixed text without the address."""
import os
import sys

import httpx

WRONG = "FAIL: nobody can sign in to Open WebUI: "
CA = ("it does not trust the CA that issued the certificate of the identity provider. Set OPENWEBUI_IDP_CA_FILE to a PEM "
      "file with that CA (root and intermediates) and deploy again; GATEWAY_CA_CONFIGMAP does not count here")


def problem() -> str:
    try:
        reply = httpx.get(os.environ.get("OPENID_PROVIDER_URL", ""), timeout=20)
        if reply.status_code != 200:
            return f"the address in OPENWEBUI_OIDC_PROVIDER_URL answers with HTTP {reply.status_code}"
        found = reply.json()
    except ValueError:
        found = None
    except Exception as error:  # noqa: BLE001 — whatever stops this request stops a sign-in
        said = str(error)
        if "issuer certificate" in said or "self-signed certificate" in said:
            return CA
        if "has expired" in said or "not valid for" in said:
            return "the certificate of the identity provider is not valid: it has expired, or it is for another name"
        if "certificate verify failed: " in said:  # the client's own reason; only a wrong name, told above, holds an address
            return "the certificate of the identity provider is not accepted: " + said.split("certificate verify failed: ")[1].split(" (_ssl")[0]
        return f"no answer from the address in OPENWEBUI_OIDC_PROVIDER_URL ({type(error).__name__})"
    if not isinstance(found, dict) or not found.get("authorization_endpoint"):
        return "the address in OPENWEBUI_OIDC_PROVIDER_URL is not the discovery page of an identity provider"
    return ""


if said := problem():
    sys.exit(WRONG + said)
