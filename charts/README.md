# Vendored Qdrant Helm chart

`qdrant-1.19.2.tgz` was pulled with `helm pull qdrant/qdrant` on a connected
host (architecture.md §3.1). The air-gap never runs `helm repo add`.

The chart is Apache-2.0 licensed by the Qdrant project; the upstream license
and notices are preserved inside the tgz (`qdrant/Chart.yaml`, sources at
<https://github.com/qdrant/qdrant-helm>). This vendoring is unmodified.

To refresh: `sh scripts/tools/run-task.sh artifacts:chart-fetch` on a connected host, then re-run
`sh scripts/tools/run-task.sh artifacts:helm-lint artifacts:helm-render` and commit the new tgz with the pin change.

Two values files go with it. `qdrant-openshift.values.yaml` always applies.
`qdrant-operator-secret.values.yaml` is added when `QDRANT_OPERATOR_SECRET_ENABLED=true`: the chart then
renders no Secret, and Qdrant reads its keys from the one the operator made
([deploy](../docs/deploy.md#qdrant-operator-secret)).

A release also carries these charts as one OCI artifact, built by `scripts/airgap/charts_image.py` from the packed
commit, with the Qdrant chart unpacked. Only Argo CD reads it ([deploy](../docs/deploy.md#argo-cd)); the archive here
stays the only copy in the repository.
