"""Lists each Deployment and StatefulSet of a render as a cluster runs it after the deploy, every container on the image that was loaded for it.

Run by the stand-in for kubectl: python helpers_as_rendered.py DIGESTS_JSON LIST_JSON RENDERED_YAML... The digests are by repository."""
import json
import sys
from pathlib import Path

import yaml


def items(digests, rendered):
    out = []
    for path in rendered:
        for doc in yaml.load_all(Path(path).read_text(), getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            if not doc or doc["kind"] not in ("Deployment", "StatefulSet"):
                continue
            kind, name, spec = doc["kind"], doc["metadata"]["name"], doc["spec"]
            revision = {"deployment.kubernetes.io/revision": "2"}
            pod = {key: value for key, value in spec["template"]["spec"].items() if value is not None}  # as the API server lists it
            spec = {**spec, "template": {**spec["template"], "spec": pod}}
            release = "qdrant" if path.endswith("qdrant-rendered.yaml") else "mainframe-rag"
            out.append({"kind": kind, "metadata": {"name": name, "namespace": "ns", "uid": name, "annotations": {
                "meta.helm.sh/release-name": release, **revision}}, "spec": spec, "status": {"updateRevision": "now"}})
            owner = {"kind": kind, "uid": name, "controller": True}
            if kind == "Deployment":
                out.append({"kind": "ReplicaSet", "metadata": {"name": f"{name}-2", "namespace": "ns", "uid": f"{name}-2",
                                                               "annotations": revision, "ownerReferences": [owner]}})
                owner = {"kind": "ReplicaSet", "uid": f"{name}-2", "controller": True}
            ran = {field: [{"name": one["name"], "ready": True, "imageID": one["image"].partition("@")[0] + "@" + digest}
                           for one in pod.get(field, []) for repo, digest in digests.items() if one["image"].startswith((repo + ":", repo + "@"))]
                   for field in ("containers", "initContainers")}
            out += [{"kind": "Pod", "metadata": {"name": f"{name}-{n}", "namespace": "ns", "resourceVersion": "7", "ownerReferences": [owner],
                                                 "labels": {**spec["template"]["metadata"]["labels"], "controller-revision-hash": "now"}},
                     "spec": pod, "status": {"phase": "Running", "containerStatuses": ran["containers"],
                                             "initContainerStatuses": ran["initContainers"]}} for n in range(spec["replicas"])]
    return out


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps({"items": items(json.loads(Path(sys.argv[1]).read_text()), sys.argv[3:])}))
