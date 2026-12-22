# ADR-0026: A reasoning-model call may carry the caller's key

- **Status:** proposed (2026-12-22). The maintainer approved building the shape below; the record, the
  texts shown to users and the two operator keys await acceptance. It is built and off.
- **Context:** The agent calls the reasoning model with one key of the site, so LiteLLM sees one caller:
  no budget, model permission or record per user or department. Users have LiteLLM keys, and some
  departments share one.
- **Decision:** With `CALLER_MODEL_KEYS_ENABLED=true` every reasoning-model call made for a user's turn
  carries that user's key, else the key of the user's department, and never the site's. LiteLLM is the
  only authority on what a key may use. The [contract](../agent.md#caller-model-keys) and the
  [operator steps](../deploy.md#caller-model-keys) own the detail.

## The rule this changes

"Per-leg keys via Secret references" (AGENTS.md, [ADR-0011](0011-gateway-caller-classes.md)) holds
for every other leg: embedding, reranking, ingest, the scheduled evaluation and Open WebUI's own
connection. For the reasoning leg of a user's turn, with the switch on, the credential is the caller's.
Two consequences are new: a personal key comes from Open WebUI's database, not from a Secret, and a
request header carries it between two pods.

## Decisions

1. **A personal key is a password field of the docs Pipe's user settings.** Open WebUI encrypts the
   stored settings with a key derived from `webui-secret-key`. The field exists only while the switch
   turns that encryption on, and the Pipe does not send a key that is stored unencrypted. Rosetta stores
   no key of a user anywhere.
2. **A department key is an entry of one Secret that only the agent mounts,** chosen by the signed
   statement of the user's groups ([ADR-0017](0017-tool-directed-research.md), group-statement
   amendment). The first mapped group in the operator's order decides.
3. **No fallback.** A key that is refused is reported. Falling to the department's key would hide an
   expired key and move the cost; falling to the site's key would undo the feature.
4. **TLS between the two pods,** with the platform's service certificate, verified by name. The agent
   takes a key from the TLS listener only. [ADR-0018](0018-retire-operator-console.md) removed port 8443 and
   the serving certificate because the console's sign-in proxy was their only user. This record brings
   back the port and the certificate for Open WebUI's pod alone, without a Route, a proxy or an image, and only with
   the switch on.
5. **TLS to the model gateway.** With the switch on, an `http://` address of the reasoning model is
   refused before a deployment and at the agent's start, without an override: until now one site key
   crossed that connection, and now every user's would. Local runs keep the switch off.
6. **A caller's refusal stays the caller's.** It changes no state that another caller's turn reads.
7. **No cookies from the model gateway.** With the switch on, the HTTP clients that carry callers' keys
   keep and send none, so a proxy's session never passes from one caller to another.

## Remaining exposure

- An Open WebUI administrator who can install Functions can obtain users' keys: a Function runs in the
  process that decrypts them.
- Anyone who can read the namespace's Secrets can obtain the department keys, and with a copy of Open
  WebUI's database the personal ones.
- Both connections end where TLS ends: a proxy in front of LiteLLM that decrypts, and LiteLLM itself,
  see the keys. The agent checks the address it calls and nothing behind it.

LiteLLM limits what an obtained key is worth: give each key a budget and an expiry there.

## Rejected

- **The user's sign-in token as the model credential.** It needs LiteLLM configured for the identity
  provider, and it is out of the approved scope.
- **Department keys in Open WebUI's pod.** Every installed Function could read them.
- **One model connection per department in Open WebUI.** The answer would bypass the agent.
- **An own encrypted store of keys.** One more secret store to operate, with no gain over Open WebUI's.
- **A mesh or a proxy sidecar for TLS.** A new image or platform dependency for one connection.

## Consequences

- Open WebUI's stored Function settings then depend on `webui-secret-key`: changing it loses them.
- The agent must be restarted after its serving certificate is replaced.
- Open WebUI shows one model list to all users. Whether a key allows a model shows when it is used.
- A client that calls the agent's answer routes directly has no key and is refused.
- **Graduation.** `CALLER_MODEL_KEYS_ENABLED` becomes the default or is removed once a site has used it
  through one key expiry and one certificate replacement. `DEPARTMENT_KEY_GROUPS` is a site fact and
  stays as long as departments share keys.
