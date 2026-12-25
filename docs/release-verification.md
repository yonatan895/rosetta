# Release verification

How to accept a published release before it may go to a site. Two lanes test the **same signed bundle**: the GitHub jobs, and
this procedure on one workstation with a graphics card, a throwaway Kind cluster and two real models. For how to install, see
[the operations guide](install_and_ops.md#4-standard-deployment-architecture-air-gap-production--local-cluster-testing).

Sent here by a message about a `release trust anchor`? It is the public key that you received apart from the bundle: [where it
goes](install_and_ops.md#42-transfer--automated-bootstrap).

## Gate

A missing, skipped or failed required check blocks the transfer. Copy [the record](release-record.md) to a place outside Git
for each candidate, with every result `NOT RUN`. The line `OPERATIONAL & ACCEPTED` of the pipeline alone does not pass the
gate.

| Lane | What it proves | What it does not prove |
|---|---|---|
| GitHub jobs | A fresh installation of the bundle with the real images, registry, gateway and Kubernetes; how the gateway's faults are handled; Open WebUI on, off and restored; answers of a slow model up to 240 seconds | Anything about real models: they are stand-ins |
| This procedure | The same images and steps with both real models: citations, follow-up questions, streams, recovery, Open WebUI | Answer quality in general, capacity, more than one node |
| [At the site, before go-live](install_and_ops.md#site-openshift-acceptance) | OpenShift: assigned identities, Routes, certificates, network policy, image pulls, the real sign-in | |

- **One bundle for all lanes.** Never edit or repack it. Another image or configuration is a new candidate and starts from
  `NOT RUN`.
- **Removing or renaming something that a [site may
  extend](adr/0009-gap-fork.md#9-extension-surface-open-question-2-decided)** needs a [release note](release-notes.md).
- **While you work:** run the blocks in order, stop at any nonzero exit code, keep each foreground service in its own
  terminal, and set `umask 077`. Keep private files outside Git and outside the unpacked candidate. Addresses, certificates,
  models and sizes below are for this rehearsal only, never for a site.

## 1. Host and pinned models

You need Linux, or Windows with Ubuntu 24.04 in WSL; Docker with access to an NVIDIA graphics card of 8 GB (`docker info` and
`nvidia-smi` answer); Git, OpenSSL, Apache `htpasswd` and CPython 3.14. In the connected clone run
`sh scripts/tools/install-task.sh`, then `sh scripts/tools/run-task.sh dev:setup PY=python3.14` and
`sh scripts/tools/run-task.sh artifacts:bm25`. List the clusters, volumes and snapshots that are already there: this procedure
makes a new cluster and must not touch them.

<a id="pinned-models"></a>
**The models.** Get access to them from their publisher first, and keep the access token outside Git. Download exactly these
revisions:

| Served model ID | Revision |
|---|---|
| `google/gemma-4-E4B-it-qat-mobile-ct` | `3624117cf04528e099519f93839f0f0b7a18913d` |
| `Qwen/Qwen3-Embedding-0.6B` | `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` |

```sh
.venv/bin/python - <<'PY_MODELS'
from huggingface_hub import snapshot_download
for model, revision in (
    ('google/gemma-4-E4B-it-qat-mobile-ct', '3624117cf04528e099519f93839f0f0b7a18913d'),
    ('Qwen/Qwen3-Embedding-0.6B', '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'),
):
    print(snapshot_download(repo_id=model, revision=revision))
PY_MODELS
```

A snapshot in the model cache consists of links, which break inside a container. Make a folder of real files for each model on
the same file system, and never edit them:

```sh
# Set these to the already downloaded, verified revision and a new view directory.
export MODEL_SNAPSHOT=/path/to/cache/snapshots/REVISION
export MODEL_VIEW=/path/to/local-model-views/ROLE-REVISION
.venv/bin/python - <<'PY'
import os
from pathlib import Path
source = Path(os.environ['MODEL_SNAPSHOT'])
target = Path(os.environ['MODEL_VIEW'])
target.mkdir(parents=True, exist_ok=False)
for item in source.rglob('*'):
    if item.is_file():
        destination = target / item.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.link(item.resolve(strict=True), destination)
PY
```

Set `REASONING_VIEW` and `EMBED_VIEW` to the two folders. Start the reasoning model, wait until `http://127.0.0.1:8000/health`
answers, then start the embedding model:

```sh
sh scripts/tools/run-task.sh local:llm CONTAINER_NAME=rag-kind-reasoning \
  MODEL="$REASONING_VIEW" SERVED_NAME=google/gemma-4-E4B-it-qat-mobile-ct \
  PORT=8000 BUDGET_PROFILE=LOCAL_RT_8GB \
  VLLM_IMAGE=vllm/vllm-openai@sha256:61fc8a896b0a4fbbbdc063bc4b0dbc25ce98e02b5050c24aeb7830ac02039b14

sh scripts/tools/run-task.sh local:embed CONTAINER_NAME=rag-kind-embed \
  MODEL="$EMBED_VIEW" SERVED_NAME=Qwen/Qwen3-Embedding-0.6B \
  PORT=8001 BUDGET_PROFILE=LOCAL_RT_8GB \
  VLLM_IMAGE=vllm/vllm-openai@sha256:61fc8a896b0a4fbbbdc063bc4b0dbc25ce98e02b5050c24aeb7830ac02039b14
```

Record the hashes of the model files, the image digest, the start options and the memory used. When a model does not fit, do
not shorten its window or exchange it: the check would test something else.

<a id="gateway"></a>
## 2. Gateway

[`run_local_gateway.sh`](../scripts/run_local_gateway.sh) starts the pinned LiteLLM with its database. The keys are made once
and used again at each restart; the log can contain them, so it stays in the private folder:

```sh
umask 077
export LOCAL_STATE="$HOME/.config/mainframe-rag/release-services"
mkdir -p "$LOCAL_STATE"
export GATEWAY_NAME=rag-kind-gateway PG_NAME=rag-kind-gateway-db
export PG_VOLUME=rag-kind-gateway-data PG_NET=rag-kind-models
export GATEWAY_ENV_FILE="$LOCAL_STATE/gateway.env"
# First provisioning only: create a restart file without printing credentials.
python3 - <<'PY_KEYS'
import os, secrets
from pathlib import Path
p = Path(os.environ['LOCAL_STATE']) / 'gateway-restart.env'
with p.open('x') as f:
    f.write('PG_PASSWORD=' + secrets.token_hex(24) + '\n')
    for name in ('MASTER', 'LLM', 'EMBED', 'RERANK'):
        f.write('GATEWAY_' + name + '_KEY=sk-' + secrets.token_hex(24) + '\n')
p.chmod(0o600)
PY_KEYS
set -a
. "$LOCAL_STATE/gateway-restart.env"
set +a
sh scripts/tools/run-task.sh local:gateway:up > "$LOCAL_STATE/gateway.log" 2>&1
```

It expects the models on ports 8000 and 8001 of this host; otherwise set `GATEWAY_REASONING_URL` and `GATEWAY_EMBED_URL`.
Never set `GATEWAY_RESET_KEYS=1` here. In every shell that calls a model:

```sh
. "$GATEWAY_ENV_FILE"
export RERANK_ENABLED=false
export DENSE_DIM=1024
```

This gateway reports an answer that ends without a finish reason as an error ([adapter](../scripts/gateway/strict_finish.py)).
The platform's gateway must do that too, or a cut answer looks complete.

<a id="tls-services"></a>
## 3. TLS registry and gateway front

Make a certificate authority and one server certificate for this rehearsal. Never overwrite an existing one, and never give
the authority's key to a container:

```sh
umask 077
mkdir -p "$LOCAL_STATE/pki" "$LOCAL_STATE/registry-data"
openssl req -x509 -newkey rsa:3072 -nodes -days 365 \
  -subj '/CN=Local Kind CA' \
  -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign' \
  -addext 'subjectKeyIdentifier=hash' \
  -keyout "$LOCAL_STATE/pki/ca.key" -out "$LOCAL_STATE/pki/ca.crt"
openssl req -new -newkey rsa:3072 -nodes -subj '/CN=rag-kind.test' \
  -keyout "$LOCAL_STATE/pki/server.key" -out "$LOCAL_STATE/pki/server.csr"
cat > "$LOCAL_STATE/pki/server.ext" <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:rag-kind.test,DNS:localhost,IP:127.0.0.1
EOF
openssl x509 -req -days 365 -in "$LOCAL_STATE/pki/server.csr" \
  -CA "$LOCAL_STATE/pki/ca.crt" -CAkey "$LOCAL_STATE/pki/ca.key" \
  -CAcreateserial -extfile "$LOCAL_STATE/pki/server.ext" \
  -out "$LOCAL_STATE/pki/server.crt"
cat /etc/ssl/certs/ca-certificates.crt "$LOCAL_STATE/pki/ca.crt" \
  > "$LOCAL_STATE/pki/ca-bundle.crt"
openssl verify -CAfile "$LOCAL_STATE/pki/ca.crt" "$LOCAL_STATE/pki/server.crt"
```

Start the registry. `htpasswd` asks for a password; keep it out of the command line and of Git:

```sh
export LOCAL_REGISTRY_USER=kind-loader
htpasswd -B -c "$LOCAL_STATE/htpasswd" "$LOCAL_REGISTRY_USER"
cat > "$LOCAL_STATE/registry.yaml" <<'EOF'
version: 0.1
log: {level: warn, formatter: json}
storage:
  filesystem: {rootdirectory: /var/lib/registry}
http:
  addr: :5000
  tls: {certificate: /pki/server.crt, key: /pki/server.key}
auth:
  htpasswd: {realm: Local Kind release registry, path: /auth/htpasswd}
EOF
docker run -d --name rag-kind-registry --memory 256m \
  -p 127.0.0.1:5443:5000 \
  -v "$LOCAL_STATE/registry-data:/var/lib/registry" \
  -v "$LOCAL_STATE/registry.yaml:/etc/docker/registry/config.yml:ro" \
  -v "$LOCAL_STATE/htpasswd:/auth/htpasswd:ro" \
  -v "$LOCAL_STATE/pki/server.crt:/pki/server.crt:ro" \
  -v "$LOCAL_STATE/pki/server.key:/pki/server.key:ro" \
  registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373
```

Put a TLS server in front of the gateway. The user id 1000 is the owner of these files on the host; change it in all places if
yours differs:

```sh
cat > "$LOCAL_STATE/nginx.conf" <<'EOF'
worker_processes 1;
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events { worker_connections 128; }
http {
  access_log off;
  resolver 127.0.0.11 valid=10s ipv6=off;
  server {
    listen 8444 ssl;
    server_name rag-kind.test localhost;
    ssl_certificate /pki/server.crt;
    ssl_certificate_key /pki/server.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    location / {
      set $gateway_backend rag-kind-gateway:4000;
      proxy_pass http://$gateway_backend;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_set_header Host $host;
      proxy_buffering off;
      proxy_request_buffering off;
      proxy_read_timeout 3600s;
      proxy_send_timeout 3600s;
    }
  }
}
EOF
docker run -d --name rag-kind-gateway-tls --entrypoint nginx \
  --user 1000:1000 --read-only --cap-drop ALL \
  --security-opt no-new-privileges --memory 128m \
  --tmpfs /tmp:uid=1000,gid=1000 --tmpfs /var/cache/nginx:uid=1000,gid=1000 \
  --network rag-kind-models -p 127.0.0.1:8444:8444 \
  -v "$LOCAL_STATE/nginx.conf:/etc/nginx/nginx.conf:ro" \
  -v "$LOCAL_STATE/pki/server.crt:/pki/server.crt:ro" \
  -v "$LOCAL_STATE/pki/server.key:/pki/server.key:ro" \
  nginx:1.30.4-alpine@sha256:dc5069ad14f19660b141b21236140b91656bf89bbc3e2417c70ae650cd66104c \
  -g 'daemon off;'
docker exec rag-kind-gateway-tls nginx -t
```

Check it in a shell that has read the gateway file:

```sh
export RERANK_ENABLED=false DENSE_DIM=1024
export LLM_BASE_URL=https://localhost:8444/v1
export EMBED_BASE_URL=https://localhost:8444/v1
export SSL_CERT_FILE="$LOCAL_STATE/pki/ca-bundle.crt"
.venv/bin/python scripts/probe_gateway.py --require-reasoning --stream
```

`https://localhost:5443/v2/` must answer 401 without a login. Then write the login file `$LOCAL_STATE/registry-auth.json`
(mode 0600) with `auths["rag-kind.test:5000"]` and `auths["rag-kind.test:5443"]`, each with the base64 text of
`kind-loader:<password>`.

<a id="kind-cluster"></a>
## 4. Disposable Kind cluster

Use the versions of the `kind-live-rehearsal` job in [`e2e.yml`](../.github/workflows/e2e.yml), with its checksums: Kind
0.32.0, kubectl 1.33.12, Helm 4.3.0 and the node image
`kindest/node:v1.33.12@sha256:3f5c8443c620245e4d355cfe09e96a91ead32ceaa569d3f1ca9edf0cb2fe2ff4`. Another node version may lack
the interface that the Open WebUI check needs. Put the programs into a folder of their own, `KIND_BIN`:

```sh
umask 077
export KIND_STATE="$HOME/.config/mainframe-rag/local-kind-release"
export KIND_BIN=/absolute/path/to/checksum-verified/kind-tools
export KIND_NAME=rag-live-release
export KIND_NAMESPACE=rag-kind-live-release
mkdir -p "$KIND_STATE"
export KUBECONFIG="$KIND_STATE/kubeconfig"
export PATH="$KIND_BIN:$PATH"
export KC=kubectl
```

Connect the two TLS services to Docker's network `kind`; create it with the bridge driver if it is not there:

```sh
docker network inspect kind
docker network connect --alias rag-kind.test kind rag-kind-registry
docker network connect kind rag-kind-gateway-tls
export KIND_GATEWAY_IP="$(docker inspect -f '{{(index .NetworkSettings.Networks "kind").IPAddress}}' rag-kind-gateway-tls)"
```

The name `rag-kind.test` means the registry for the node (port 5000), and the gateway for the pods (port 8444). Set
`KIND_ARTIFACT_ROOT` to the freshly unpacked candidate, and make a `skopeo` that runs in a pinned image:

```sh
export KIND_ARTIFACT_ROOT=/absolute/path/to/fresh-kind-candidate
cp "$LOCAL_STATE/registry-auth.json" "$KIND_STATE/registry-auth.json"
mkdir -p "$LOCAL_STATE/registry-trust"
cp "$LOCAL_STATE/pki/ca.crt" "$LOCAL_STATE/registry-trust/ca.crt"
cat > "$KIND_BIN/skopeo" <<'SH_SKOPEO'
#!/bin/sh
set -eu
: "${KIND_ARTIFACT_ROOT:?Set the fresh verified candidate directory}"
: "${KIND_STATE:?Set the protected Kind state directory}"
: "${LOCAL_STATE:?Set the shared TLS service state directory}"
exec docker run --rm -i --network kind \
  --user "$(id -u):$(id -g)" --group-add "$(stat -c %g /var/run/docker.sock)" \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v "$KIND_ARTIFACT_ROOT:$KIND_ARTIFACT_ROOT:ro" \
  -v "$LOCAL_STATE/registry-trust:/certs:ro" \
  -v "$KIND_STATE/registry-auth.json:/auth.json:ro" \
  -e REGISTRY_AUTH_FILE=/auth.json -w "$PWD" \
  quay.io/skopeo/stable@sha256:0f75798d450d0cc0ea3700c79d929ae7609fb7d0e627673c14be8a484587c9b1 "$@"
SH_SKOPEO
chmod 700 "$KIND_BIN/skopeo"
export REGISTRY_AUTH_FILE="$KIND_STATE/registry-auth.json"
```

Create the cluster. Its node trusts the registry:

```sh
mkdir -p "$KIND_STATE/node-trust/rag-kind.test:5000"
cp "$LOCAL_STATE/pki/ca.crt" "$KIND_STATE/node-trust/rag-kind.test:5000/ca.crt"
cat > "$KIND_STATE/node-trust/rag-kind.test:5000/hosts.toml" <<'EOF_HOSTS'
server = "https://rag-kind.test:5000"
[host."https://rag-kind.test:5000"]
  capabilities = ["pull", "resolve"]
  ca = "/etc/containerd/certs.d/rag-kind.test:5000/ca.crt"
EOF_HOSTS
python3 - <<'PY'
import json, os
from pathlib import Path
root = Path(os.environ['KIND_STATE'])
config = {'kind':'Cluster', 'apiVersion':'kind.x-k8s.io/v1alpha4',
          'nodes':[{'role':'control-plane', 'extraMounts':[
              {'hostPath':str(root/'node-trust'),
               'containerPath':'/etc/containerd/certs.d', 'readOnly':True}]}],
          'featureGates':{'MutatingAdmissionPolicy':True},
          'runtimeConfig':{'admissionregistration.k8s.io/v1alpha1':'true'}}
(root/'kind-config.json').write_text(json.dumps(config))
PY
"$KIND_BIN/kind" create cluster --name "$KIND_NAME" \
  --config "$KIND_STATE/kind-config.json" --kubeconfig "$KUBECONFIG" \
  --image kindest/node:v1.33.12@sha256:3f5c8443c620245e4d355cfe09e96a91ead32ceaa569d3f1ca9edf0cb2fe2ff4
chmod 600 "$KUBECONFIG"
kubectl get nodes
kubectl get storageclass standard
```

Let the pods find the gateway. The original DNS configuration is saved first, and the script stops when it already has a hosts
block:

```sh
kubectl -n kube-system get configmap coredns -o json > "$KIND_STATE/coredns-before.json"
python3 - <<'PY'
import json, os, subprocess
from pathlib import Path
root = Path(os.environ['KIND_STATE'])
cm = json.loads((root/'coredns-before.json').read_text())
core = cm['data']['Corefile']
assert 'hosts {' not in core and '.:53 {' in core
entry = '.:53 {\n    hosts {\n        ' + os.environ['KIND_GATEWAY_IP'] + ' rag-kind.test\n        fallthrough\n    }'
cm['data']['Corefile'] = core.replace('.:53 {', entry, 1)
subprocess.run(['kubectl','apply','-f','-'], input=json.dumps(cm), text=True, check=True)
PY
kubectl -n kube-system rollout restart deployment/coredns
kubectl -n kube-system rollout status deployment/coredns --timeout=180s
```

<a id="deploy-candidate"></a>
## 5. Deploy the candidate

Take the bundle of a green commit on `main`, its `.sha256` and the public key from another source. Unpack it with
[`bootstrap.sh`](install_and_ops.md#42-transfer--automated-bootstrap) into a new folder, and run everything below from there.
Record the bundle's sha256, the commit and the digests of the images.

Create the namespace and its Secrets from files, so that no key is printed or stands in a command:

```sh
export IMAGE_SHA="$(git rev-parse HEAD)"
kubectl create namespace "$KIND_NAMESPACE"
kubectl -n "$KIND_NAMESPACE" create secret generic rag-kind-registry-pull \
  --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$REGISTRY_AUTH_FILE"
kubectl -n "$KIND_NAMESPACE" create configmap rag-kind-gateway-ca \
  --from-file=ca-bundle.crt="$LOCAL_STATE/pki/ca-bundle.crt"
. "$GATEWAY_ENV_FILE"
mkdir -p "$KIND_STATE/secret-inputs"
python3 - <<'PY_SECRET'
import os
from pathlib import Path
root = Path(os.environ['KIND_STATE']) / 'secret-inputs'
for filename, variable in {'llm-api-key':'LLM_API_KEY',
                          'embed-api-key':'EMBED_API_KEY',
                          'rerank-api-key':'RERANK_API_KEY',
                          'context-llm-api-key':'LLM_API_KEY'}.items():
    p = root / filename
    p.write_text(os.environ[variable]); p.chmod(0o600)
PY_SECRET
kubectl -n "$KIND_NAMESPACE" create secret generic rag-kind-gateway-keys \
  --from-file="$KIND_STATE/secret-inputs/llm-api-key" \
  --from-file="$KIND_STATE/secret-inputs/embed-api-key" \
  --from-file="$KIND_STATE/secret-inputs/rerank-api-key" \
  --from-file="$KIND_STATE/secret-inputs/context-llm-api-key"
```

Tracing is on by default with the bundled OpenObserve, so create its
credentials Secret too. Its values go through files in a private folder:

```sh
OO="$KIND_STATE/openobserve-inputs"
mkdir -p "$OO" && chmod 700 "$OO"
printf 'gate@openobserve.invalid' > "$OO/root-user-email"
{ od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; printf 'Aa1!'; } > "$OO/root-user-password"
OO_B64="$(printf '%s:%s' "$(cat "$OO/root-user-email")" "$(cat "$OO/root-user-password")" | base64 | tr -d '\n')"
printf 'Authorization=Basic %s' "$OO_B64" > "$OO/otlp-headers"
printf 'Basic %s' "$OO_B64" > "$OO/metrics-auth"
unset OO_B64
kubectl -n "$KIND_NAMESPACE" create secret generic openobserve-credentials \
  --from-file=root-user-email="$OO/root-user-email" \
  --from-file=root-user-password="$OO/root-user-password" \
  --from-file=otlp-headers="$OO/otlp-headers" \
  --from-file=metrics-auth="$OO/metrics-auth"
```

<a id="openwebui-stand-ins"></a>
Open WebUI gets a stand-in for the site's sign-in and router, from the script that the GitHub lane uses. Ports 443 and 5556 on
127.0.0.1 must be free. This block saves the lowest port that an ordinary user may open, allows 443, and copies the test
images into the node:

```sh
export APP_NS="$KIND_NAMESPACE" OWUI_STATE="$KIND_STATE/owui-acceptance"
OWUI="sh scripts/openwebui/acceptance.sh operator"
sysctl -n net.ipv4.ip_unprivileged_port_start > "$KIND_STATE/unprivileged-port-start.before"
sudo sysctl -w net.ipv4.ip_unprivileged_port_start=443
docker pull "$(sed -n 's/^SKOPEO_IMAGE=//p' scripts/openwebui/pins.txt)"
SKOPEO_NATIVE=0 $OWUI images
```

Write two files with small sizes. Both are only for Kind; OpenShift assigns its own ids. Qdrant,
`$KIND_STATE/qdrant-sizing.yaml`:

```yaml
replicaCount: 1
podSecurityContext: {fsGroup: 3000}
resources:
  requests: {cpu: 200m, memory: 256Mi}
  limits: {cpu: "2", memory: 2Gi}
```

The ingest Job, `$KIND_STATE/ingest-sizing.json`:

```json
{"spec":{"template":{"spec":{"containers":[{"name":"ingest","resources":{"requests":{"cpu":"500m","memory":"1Gi"},"limits":{"cpu":"2","memory":"2Gi"}}}]}}}}
```

Write the settings. They hold no keys. One node means one shard and one copy, and the `LLM_` lines fit the small model's
window of 4,096 tokens: without them every answer fails with 502:

```sh
cat > "$KIND_STATE/airgap.env" <<EOF
INTERNAL_REGISTRY=rag-kind.test:5000
NAMESPACE=$KIND_NAMESPACE
STORAGE_CLASS=standard
IMAGE_SHA=$IMAGE_SHA
EMBED_BASE_URL=https://rag-kind.test:8444/v1
LLM_BASE_URL=https://rag-kind.test:8444/v1
EMBED_MODEL=Qwen/Qwen3-Embedding-0.6B
LLM_MODEL_REASONING=google/gemma-4-E4B-it-qat-mobile-ct
DENSE_DIM=1024
EMBED_MODEL_REVISION=local:Qwen/Qwen3-Embedding-0.6B
RERANK_ENABLED=false
PULL_SECRET=rag-kind-registry-pull
GATEWAY_API_KEY_SECRET=rag-kind-gateway-keys
GATEWAY_CA_CONFIGMAP=rag-kind-gateway-ca
CORPUS_PVC=rag-kind-synthetic-corpus
QDRANT_DATA_SIZE=1Gi
QDRANT_SNAPSHOT_SIZE=1Gi
INGEST_WORK_SIZE=1Gi
INGEST_WORKERS=1
QDRANT_EXTRA_VALUES=$KIND_STATE/qdrant-sizing.yaml
INGEST_EXTRA_PATCH=$KIND_STATE/ingest-sizing.json
INSECURE_REGISTRY=false
SKOPEO_ARGS='--dest-cert-dir /certs'
QDRANT_SHARD_NUMBER=1
QDRANT_REPLICATION_FACTOR=1
QDRANT_WRITE_CONSISTENCY_FACTOR=1
OPENOBSERVE_RUN_AS_ID=10001
LLM_MAX_MODEL_LEN=4096
LLM_RESERVED_OUTPUT_TOKENS=1536
LLM_THINKING_RESERVE_TOKENS_SIMPLE=0
LLM_THINKING_RESERVE_TOKENS_COMPLEX=1000
LLM_REASONING_EFFORT_SIMPLE=low
LLM_REASONING_EFFORT_COMPLEX=high
LLM_REASONING_EFFORTS=low,medium,high
EOF
export AIRGAP_ENV="$KIND_STATE/airgap.env"
export SNEAKERNET_TRUSTED_PUB=/absolute/path/to/independently-trusted/signing.pub
```

Every stage needs the public key of the last line, and refuses a checkout that is not a verified release. For this gate never
set `AIRGAP_UNVERIFIED_CHECKOUT` or `SNEAKERNET_GAP_TRUSTED_PUB`.

Append the `OPENWEBUI_*` site keys of the test sign-in:

```sh
$OWUI site-env >> "$KIND_STATE/airgap.env"
grep -qx 'OPENWEBUI_ENABLED=true' "$KIND_STATE/airgap.env"
```

Apply the stand-ins for OpenShift's Route, certificates and user ids, the test sign-in and its Secret ([what a site does
here](deploy.md#docs-front-end)):

```sh
export OWUI_WORKSPACE="$PWD"
$OWUI prepare
```

Load the images in a clean operator shell. Values left from the gateway file would replace the addresses in the settings.
`CI_REHEARSAL=1` allows the two size files; it is never for a site:

```sh
unset LLM_BASE_URL EMBED_BASE_URL RERANK_BASE_URL CONTEXT_LLM_BASE_URL
unset LLM_API_KEY EMBED_API_KEY RERANK_API_KEY CONTEXT_LLM_API_KEY
export CI_REHEARSAL=1
sh scripts/tools/run-task.sh airgap:validate
sh scripts/tools/run-task.sh airgap:load
```

<a id="synthetic-corpus"></a>
Make the test documents with the **loaded ingest image**. To run it again, delete only the Job and keep the volume:

```sh
kubectl -n "$KIND_NAMESPACE" apply -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: rag-kind-synthetic-corpus}
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: standard
  resources: {requests: {storage: 1Gi}}
---
apiVersion: batch/v1
kind: Job
metadata: {name: rag-kind-corpus-generator}
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      imagePullSecrets: [{name: rag-kind-registry-pull}]
      containers:
      - name: generator
        image: rag-kind.test:5000/rosetta-ingest:$IMAGE_SHA
        command: [/bin/sh, -ec]
        args:
        - |
          python3 /app/scripts/make_synthetic_pdf.py --out /corpus/SA22-0000-00_outline.pdf
          python3 /app/scripts/make_synthetic_pdf.py --plain --out /corpus/plain-widget-notes.pdf
          id
          ls -l /corpus
        securityContext:
          runAsNonRoot: true
          allowPrivilegeEscalation: false
          capabilities: {drop: [ALL]}
          seccompProfile: {type: RuntimeDefault}
        resources:
          requests: {cpu: 100m, memory: 128Mi}
          limits: {cpu: "1", memory: 512Mi}
        volumeMounts: [{name: corpus, mountPath: /corpus}]
      volumes:
      - name: corpus
        persistentVolumeClaim: {claimName: rag-kind-synthetic-corpus}
EOF
kubectl -n "$KIND_NAMESPACE" wait --for=condition=complete job/rag-kind-corpus-generator --timeout=300s
kubectl -n "$KIND_NAMESPACE" logs job/rag-kind-corpus-generator
```

Before the deploy, test the gateway from a pod with the loaded agent image:

```sh
kubectl -n "$KIND_NAMESPACE" apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata: {name: rag-kind-gateway-probe}
spec:
  restartPolicy: Never
  imagePullSecrets: [{name: rag-kind-registry-pull}]
  containers:
  - name: probe
    image: rag-kind.test:5000/rosetta-agent:$IMAGE_SHA
    command: [python3, /app/scripts/probe_gateway.py, --require-reasoning, --stream]
    env:
    - {name: EMBED_MODE, value: vllm}
    - {name: EMBED_BASE_URL, value: 'https://rag-kind.test:8444/v1'}
    - {name: LLM_BASE_URL, value: 'https://rag-kind.test:8444/v1'}
    - {name: EMBED_MODEL, value: Qwen/Qwen3-Embedding-0.6B}
    - {name: LLM_MODEL_REASONING, value: google/gemma-4-E4B-it-qat-mobile-ct}
    - {name: DENSE_DIM, value: '1024'}
    - {name: RERANK_ENABLED, value: 'false'}
    - {name: SSL_CERT_FILE, value: /etc/gateway-ca/ca-bundle.crt}
    - name: EMBED_API_KEY
      valueFrom: {secretKeyRef: {name: rag-kind-gateway-keys, key: embed-api-key}}
    - name: LLM_API_KEY
      valueFrom: {secretKeyRef: {name: rag-kind-gateway-keys, key: llm-api-key}}
    securityContext:
      runAsNonRoot: true
      allowPrivilegeEscalation: false
      capabilities: {drop: [ALL]}
      seccompProfile: {type: RuntimeDefault}
    resources:
      requests: {cpu: 100m, memory: 128Mi}
      limits: {cpu: '1', memory: 512Mi}
    volumeMounts: [{name: gateway-ca, mountPath: /etc/gateway-ca, readOnly: true}]
  volumes:
  - name: gateway-ca
    configMap: {name: rag-kind-gateway-ca}
EOF
kubectl -n "$KIND_NAMESPACE" wait --for=jsonpath='{.status.phase}'=Succeeded pod/rag-kind-gateway-probe --timeout=600s
kubectl -n "$KIND_NAMESPACE" logs rag-kind-gateway-probe
kubectl -n "$KIND_NAMESPACE" delete pod rag-kind-gateway-probe
```

Run the pipeline and the contract checks one after the other: the small model answers one request at a time, and a second one
can time out. If that happens, run it again alone and keep the failed log; do not raise a time limit. This first pass installs
no Docs entry in Open WebUI yet:

```sh
set -o pipefail
sh scripts/tools/run-task.sh airgap:pipeline 2>&1 | tee "$OWUI_STATE/logs/pipeline-first-pass.log"
grep -q '==> Open WebUI front end on: ' "$OWUI_STATE/logs/pipeline-first-pass.log"
grep -q '==> Route rag-openwebui verified: ' "$OWUI_STATE/logs/pipeline-first-pass.log"
grep -q 'docs Pipe NOT installed' "$OWUI_STATE/logs/pipeline-first-pass.log"
kubectl -n "$KIND_NAMESPACE" exec deploy/rag-agent -- \
  python3 /app/scripts/probe_gateway.py --require-reasoning --stream
kubectl -n "$KIND_NAMESPACE" exec -i deploy/rag-agent -- python3 - \
  < scripts/ci/application_contracts.py
```

An empty search, or a skipped ingest or tracing step, is a failed check even when the exit code is 0. Do not run the fault
tests against the real models; GitHub runs them.

<a id="openwebui-pass"></a>
### Open WebUI with the real models

`admin` signs in as the administrator and stores its API key in the Secret. The second deploy then installs the Docs entry,
and `run` gives the groups access and runs the checks:

```sh
$OWUI admin
sh scripts/tools/run-task.sh airgap:deploy 2>&1 | tee "$OWUI_STATE/logs/deploy-second-pass.log"
! grep -q 'docs Pipe NOT installed' "$OWUI_STATE/logs/deploy-second-pass.log"
$OWUI run
```

Switch Open WebUI off with one setting, then on again; the chats must still be there:

```sh
$OWUI record
sed -i 's|^OPENWEBUI_ENABLED=.*|OPENWEBUI_ENABLED=false|' "$AIRGAP_ENV"
sh scripts/tools/run-task.sh airgap:deploy 2>&1 | tee "$OWUI_STATE/logs/deploy-off.log"
grep -q '==> Open WebUI front end off ' "$OWUI_STATE/logs/deploy-off.log"
$OWUI off
sed -i 's|^OPENWEBUI_ENABLED=.*|OPENWEBUI_ENABLED=true|' "$AIRGAP_ENV"
sh scripts/tools/run-task.sh airgap:deploy 2>&1 | tee "$OWUI_STATE/logs/deploy-on.log"
! grep -q 'docs Pipe NOT installed' "$OWUI_STATE/logs/deploy-on.log"
$OWUI on
```

<a id="openwebui-copy-restore-pass"></a>
[Copy out and restore](deploy.md#owui-copy-restore). A chat written after the copy must be gone after the restore:

```sh
$OWUI record
$OWUI copy-out
sh scripts/tools/run-task.sh airgap:deploy 2>&1 | tee "$OWUI_STATE/logs/deploy-upgrade.log"
! grep -q 'docs Pipe NOT installed' "$OWUI_STATE/logs/deploy-upgrade.log"
$OWUI copy-later
$OWUI restore
sh scripts/tools/run-task.sh airgap:deploy 2>&1 | tee "$OWUI_STATE/logs/deploy-restored.log"
! grep -q 'docs Pipe NOT installed' "$OWUI_STATE/logs/deploy-restored.log"
$OWUI restored
```

Every verdict in `$OWUI_STATE/logs/*.json` must say `"ok": true`. `$OWUI_STATE/owui-copy` holds chat text: delete it when the
results are recorded, and never attach it.

<a id="kind-acceptance"></a>
## 6. Acceptance

| Check | Required evidence |
|---|---|
| Images | The `imageID` of each running container is that of the bundle ([how to compare](deploy.md#image-identity-across-archive-and-registry-formats)) |
| Storage writes | Bound volumes; ingest writes; a Qdrant snapshot; traces kept by OpenObserve |
| Pod replacement | After one Qdrant pod and one agent pod are replaced: same volumes, same number of points, same hits and citations. After a restart of OpenObserve an earlier trace is still found |
| Repeated deploy | `airgap:pipeline` again with the same bundle and settings: rollout, a new ingest Job, the same points, search and tracing work |
| Snapshot recovery | A snapshot of the test collection only, with its checksum, restored into an empty collection: same count, ids and answers to the same searches. Never commit it |
| Cited answer | `What does IEA500I mean?` gives an answer whose citation is in the test document, with no error and not degraded |
| Follow-up | A question that needs the previous one gets a fitting answer with a valid citation. Record `CHAT_FOLLOWUP_ANCHOR_ENABLED`; do not change it |
| Streams | `/v1/answer`: exactly one `final`, no `error`. `/v1/chat` and `/v1/chat/completions`: a finish chunk, then `[DONE]` |
| Tracing | Search, answer and chat appear in OpenObserve, with the steps for retrieval and reasoning |
| TLS, keys, long input | [The controls below](#tls-and-long-input-controls) pass in the agent image and the ingest image |
| Open WebUI | `first-pass`, `checks`, `record`, `rollback-off`, `rollback-on`, `copy-later` and `restored` are all `ok`; `copy-out` and `restore` exit 0. No answer has `end_s` or `done_s` above 240 seconds: GitHub proved the path only up to there |

For the replaced pods run `sh scripts/ci/check_lifecycle.sh "$KIND_NAMESPACE"`, then the pipeline again. Reach the agent with
`kubectl -n "$KIND_NAMESPACE" port-forward svc/rag-agent 8080:8080`.

<a id="tls-and-long-input-controls"></a>
### TLS, credential and long-input controls

This runs with the agent's own settings, key and certificate. The right key gives 200, no key or a wrong one 401, and a wrong
authority or host name no connection:

```sh
export TEST_NAMESPACE="$KIND_NAMESPACE"
kubectl -n "$TEST_NAMESPACE" exec -i deploy/rag-agent -c agent -- python3 - <<'PY_TLS'
import json,os,socket,ssl,subprocess,sys,urllib.parse
from rosetta.config import load_settings
s=load_settings()
base=s.embed_base_url.rstrip('/')
url=base+'/models'
parts=urllib.parse.urlsplit(url)
ip=socket.gethostbyname(parts.hostname)
wrong_hostname=urllib.parse.urlunsplit((parts.scheme,ip+(':'+str(parts.port) if parts.port else ''),parts.path,'',''))
system_ca=ssl.get_default_verify_paths().openssl_cafile
assert os.path.isfile(system_ca) and os.path.realpath(system_ca)!=os.path.realpath(os.environ['SSL_CERT_FILE']),system_ca
child="""import os,json,httpx2
headers={'Authorization':'Bearer '+os.environ['PROBE_KEY']} if os.environ.get('PROBE_KEY') else {}
try:
 with httpx2.Client(timeout=10) as c:
  r=c.get(os.environ['PROBE_URL'],headers=headers)
  print(json.dumps({'status':r.status_code}))
except httpx2.HTTPError as e:
 print(json.dumps({'tls_error':any(w in str(e).lower() for w in ('certificate','ssl','tls'))}))
"""
rows=[]
for name,endpoint,key,authority,expected in [
 ('correct',url,s.embed_api_key,os.environ['SSL_CERT_FILE'],200),
 ('missing-key',url,'',os.environ['SSL_CERT_FILE'],401),
 ('wrong-key',url,'sk-invalid',os.environ['SSL_CERT_FILE'],401),
 ('wrong-ca',url,s.embed_api_key,system_ca,'tls'),
 ('wrong-hostname',wrong_hostname,s.embed_api_key,os.environ['SSL_CERT_FILE'],'tls'),
]:
 r=subprocess.run([sys.executable,'-c',child],env={**os.environ,'PROBE_URL':endpoint,'PROBE_KEY':key,'SSL_CERT_FILE':authority},capture_output=True,text=True,check=True)
 result=json.loads(r.stdout);rows.append({'case':name,**result})
 assert result.get('tls_error') is True if expected=='tls' else result.get('status')==expected
print(json.dumps({'cases':rows,'passed':True}))
PY_TLS
```

For the ingest image, copy the rendered ingest Job under another name, with its image, settings, Secrets and volumes, and
exchange only the command for the same Python text. Remove the fields that the server adds, set `backoffLimit: 0`, keep the
log and the `imageID`, and delete that Job.

An input just under the window of 4,096 tokens must be embedded:

```sh
python3 - <<'PY_LONG'
import json, subprocess, os, urllib.request
text = ('//SYNTH001 EXEC PGM=SYNTHAPP\n'
        '//INPUT DD DSN=TEST.ORIGINAL.DATA,DISP=SHR\n') * 121
request = urllib.request.Request('http://127.0.0.1:8001/tokenize',
    data=json.dumps({'model':'Qwen/Qwen3-Embedding-0.6B','prompt':text}).encode(),
    headers={'Content-Type':'application/json'})
with urllib.request.urlopen(request, timeout=10) as response:
    tokens = json.load(response)['count']
assert 3900 <= tokens < 4096, tokens
code = 'INPUT_TEXT=' + repr(text) + '\n' + '''
import httpx2
from rosetta.config import load_settings, bearer_auth_headers
s = load_settings()
with httpx2.Client(timeout=s.embed_timeout_s) as client:
    r = client.post(s.embed_base_url.rstrip('/') + '/embeddings',
        headers=bearer_auth_headers(s.embed_api_key),
        json={'model':s.embed_model,'input':[INPUT_TEXT]})
    r.raise_for_status()
    assert len(r.json()['data'][0]['embedding']) == 1024
    print('Long embedding passed, dimension=1024')
'''
subprocess.run(['kubectl','-n',os.environ['TEST_NAMESPACE'],'exec','-i',
                'deploy/rag-agent','-c','agent','--','python3','-'],
               input=code, text=True, check=True)
print('token_count=', tokens)
PY_LONG
```

<a id="promotion"></a>
## 7. Cleanup and promotion

Stop the port-forward, and keep only the evidence that the record needs. Remove this cluster and its two network connections.
The registry, the models, the certificates and the gateway's keys stay for the next rehearsal:

```sh
"$KIND_BIN/kind" delete cluster --name "$KIND_NAME" --kubeconfig "$KUBECONFIG"
docker network disconnect kind rag-kind-registry
docker network disconnect kind rag-kind-gateway-tls
sudo sysctl -w net.ipv4.ip_unprivileged_port_start="$(cat "$KIND_STATE/unprivileged-port-start.before")"
```

The release may be transferred when every required row of [the record](release-record.md) is `PASS`, the evidence belongs to
this bundle, and a named operator has signed. No script reads the record: this gate is kept by people. Transfer **exactly the
tested tarball and its checksum**, with the record. If a [dev kit](release-record.md#sign-off-and-handoff) goes along, publish
its line of the record first.

After arrival check the checksum again, then follow [the
installation](install_and_ops.md#4-standard-deployment-architecture-air-gap-production--local-cluster-testing) up to the
[acceptance at the site](install_and_ops.md#site-openshift-acceptance).
