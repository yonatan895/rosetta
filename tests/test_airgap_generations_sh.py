"""scripts/airgap/generations.sh: the site launcher for the retained-generation
listing and disposals.

Hermetic: real Helm renders the chart; kubectl is a fake cluster of small files. The shared
one_shot_job.sh machinery is pinned by its own suite."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import yaml
from scripts.airgap import operator_keys

from tests.helpers_airgap import (
    GAP_MANIFEST_LINES,
    connected_checkout,
    hold_preload,
    install_rendering_helm,
    make_bin_tree,
    rendered_container,
    rendered_env,
    session_processes,
    sha256_bytes,
    system_path,
    write_git_identity_stub,
    write_signed_manifest,
    write_stub,
)
from tests.helpers_posix_shells import fork_window_proof

IMAGE_SHA = "d" * 40
BUILD = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER_BUILD = "bbbbbbbb-1111-4222-8333-0123456789ab"
NEVER = "mainframe_manuals__gen" + "0a" * 14 + "_2"
DIGEST = "ab" * 32
PROGRESS = ("--progress", "/work/inventory.jsonl")
_SNAPSHOTS = ("dispose-snapshots", "--build-id", BUILD)
_NEVER = ("dispose-unpublished", "--collection", NEVER)
_DISPOSE = ("dispose", "--build-id", BUILD)
_EXECUTE = (*_DISPOSE, "--execute", "--plan-digest", DIGEST, "--recovery-ref", "CHG-1373")

PRIOR = "mainframe-rag/disposal-prior-replicas"
RECORDED = "mainframe-rag/disposal-agent-image"
OTHER_AGENT = "reg.internal:5000/rosetta-agent@sha256:" + "9" * 64
UP = (2, {})  # the agent as the site runs it: two replicas, no record of a disposal
OWN_UID = "00000000-0000-4000-8000-000000000001"  # the first Job that a run here creates
EARLIER_UID = "eeeeeeee-0000-4000-8000-000000000001"
FOREIGN_UID = "ffffffff-0000-4000-8000-000000000001"  # another run's Job
NIGHT = "rag-site-eval-29946330"
WATCHERS = ("wait-pid", "failed-pid")  # the two clients that wait for the Job's end

# The namespace: one small file for each value in cluster/. Every call is recorded in operations, those for
# the change lock in words. The environment names a fault, or what somebody else does meanwhile.
CLUSTER = r"""#!/bin/sh
call=$*
NOT_ENDED='--field-selector=status.phase!=Succeeded,status.phase!=Failed'
value() { v=; [ ! -e "cluster/$1" ] || IFS= read -r v < "cluster/$1" || :; }
put() { printf '%s\n' "$2" > "cluster/$1.$$" && mv "cluster/$1.$$" "cluster/$1"; }
readable() { [ ! -e "cluster/unreadable-$1" ] || { grep -qv once "cluster/unreadable-$1" || rm "cluster/unreadable-$1"; exit 1; }; }
refuse() { echo "Error from server ($1)" >&2; exit 1; }
absent() { case "$call" in *' --ignore-not-found '*) exit 0 ;; esac; refuse NotFound; }
changed() { value rv; put rv $((v + 1)); }
scaled() { put replicas "$1"; changed; }
job() { put job-generations "$1"; put pods-generations "$2"; }
foreign_job() { job '' 'Running|'; put uid-generations @FOREIGN_UID@; }
here() { echo $$ > "$1.new" && mv "$1.new" "$1"; }
until_there() { n=0; until [ -e "$1" ] || [ "$n" -gt 1500 ]; do n=$((n + 1)); /bin/sleep 0.02; done; }
pause() { : > at-pause; until_there go; }
# The value of key $2 in the JSON text $1, into v; fails when the key is not there.
field() {
    v=${1#*"\"$2\":"}
    [ "$v" != "$1" ] || return 1
    case "$v" in '"'*) v=${v#?}; v=${v%%'"'*} ;; *) v=${v%%[,\}]*} ;; esac
}
case "$call" in
    '-n test-ns create configmap rosetta-change-lock '*)
        [ ! -e change-lock ] || refuse AlreadyExists
        held=
        for arg in "$@"; do case "$arg" in --from-literal=*) held="$held|${arg#--from-literal=*=}" ;; esac; done
        printf %s "${held#?}" > change-lock
        echo 'change lock taken' >> operations
        printf 10c4
        exit ;;
    '-n test-ns get configmap rosetta-change-lock '*)
        [ ! -e change-lock ] || cat change-lock
        exit ;;
    'delete --raw /api/v1/namespaces/test-ns/configmaps/rosetta-change-lock '*)
        grep -q '"uid":"10c4"' "$5" || refuse Conflict
        rm change-lock
        echo 'change lock given back' >> operations
        exit ;;
esac
printf '%s\n' "$call" >> operations
[ "${PARTITION_AFTER_CREATE:-}" != true ] || [ ! -e applied ] || exit 1  # the bastion lost the API
case "$call" in
    '-n test-ns get pvc ingest-work '*)
        [ -e cluster/pvc ] || absent
        echo persistentvolumeclaim/ingest-work ;;
    '-n test-ns get cronjob rag-site-eval '*)
        readable cronjob
        [ -e cluster/site-eval-cronjob ] || absent
        echo cronjob.batch/rag-site-eval ;;
    '-n test-ns get '*s' -l app=rag-site-eval '*)
        readable "$4"
        [ ! -e "cluster/site-eval-$4" ] || cat "cluster/site-eval-$4" ;;
    '-n test-ns get deployment rag-agent '*)
        readable agent
        [ -e cluster/rv ] || absent
        [ ! -e cluster/pod-soon ] || { rm cluster/pod-soon; put pods 1; }
        read=
        for name in rv replicas paused prior recorded image; do value "$name"; read="$read|$v"; done
        case "$call" in *'?(@.name=="agent")].image'*) ;; *) read=$read-of-a-sidecar ;; esac
        printf %s "${read#?}" ;;
    '-n test-ns get deployment/rag-agent '*terminationGracePeriodSeconds*)
        printf %s "${AGENT_GRACE:-}" ;;
    '-n test-ns patch deployment rag-agent '*)
        body=${call##* -p }
        field "$body" replicas; want=$v
        if [ "$want" = 0 ]; then kind=stop; race=${STOP_RACE:-}; else kind=restore; race=${RESTORE_RACE:-}; fi
        [ "${PATCH_FAILS:-}" != "$kind" ] || refuse Forbidden
        if [ -n "$race" ] && mkdir "cluster/raced-$kind" 2> /dev/null; then
            # Once, between the launcher's read and this patch; a status write changes the version only.
            case "$race" in scale) put replicas 1; put pods 1 ;; template) put image @OTHER_AGENT@ ;; esac
            changed
        fi
        value rv; have=$v
        ! field "$body" resourceVersion || [ "$v" = "$have" ] || refuse Conflict
        for pair in prior=disposal-prior-replicas recorded=disposal-agent-image; do
            field "$body" "mainframe-rag/${pair#*=}" || continue
            if [ "$v" = null ]; then rm -f "cluster/${pair%=*}"; else put "${pair%=*}" "$v"; fi
        done
        scaled "$want"
        [ "$kind-${AFTER_JOB:-}" != restore-scaled ] || scaled 1
        [ "$kind-${PAUSE_AT:-}" != stop-stop ] || pause ;;
    '-n test-ns get pods -l app=rag-agent '*)
        readable agent-pods
        value pods
        while [ "$v" -gt 0 ]; do echo "pod/rag-agent-$v"; v=$((v - 1)); done
        case "$call" in *" $NOT_ENDED "*) ;; *) [ ! -e cluster/evicted ] || echo pod/rag-agent-evicted ;; esac ;;
    '-n test-ns wait --for=delete pod -l app=rag-agent '*)
        value replicas
        if [ "$v" = 0 ] && [ "${AFTER_STOP:-}" != stuck ]; then
            put pods 0
            case "${AFTER_STOP:-}" in
                scaled) scaled 1 ;;  # no pod of it yet
                pod) : > cluster/pod-soon ;;  # after the next listing
                template) put image @OTHER_AGENT@; changed ;;
                site-eval) put site-eval-pods Running ;;
                unlisted) put unreadable-agent-pods '' ;;
            esac
        fi
        # Nothing deletes an evicted pod: a wait that counts it lasts to its end, with the agent down.
        case "$call" in *" $NOT_ENDED "*) ;; *) [ ! -e cluster/evicted ] || : > waited-for-evicted ;; esac
        value pods
        [ "$v" = 0 ] ;;
    '-n test-ns rollout status deployment/rag-agent '*)
        [ "${AFTER_JOB:-}" != not-ready ] || exit 1
        value replicas; put pods "$v" ;;
    '-n test-ns get deployments,statefulsets,replicasets,pods -o json')
        value replicas; replicas=$v
        value pods; pods=$v
        value running; running=$v
        value image; image=$v
        meta='"namespace":"test-ns","labels":{"app":"rag-agent"},"annotations":{"deployment.kubernetes.io/revision":"1"}'
        spec='"spec":{"containers":[{"name":"agent","image":"'$image'"}]}'
        owner() { printf '"ownerReferences":[{"controller":true,"kind":"%s","uid":"%s"}]' "$1" "$2"; }
        pod() { printf ',{"kind":"Pod","metadata":{"name":"rag-agent-%s",%s,%s},%s,"status":{%s}}' \
            "$1" "$meta" "$(owner ReplicaSet r1)" "$spec" "$2"; }
        printf '{"items":[{"kind":"Deployment","metadata":{"name":"rag-agent","uid":"d1",%s},"spec":{"replicas":%s,' \
            "$meta" "$replicas"
        printf '"selector":{"matchLabels":{"app":"rag-agent"}},"template":{%s}}},' "$spec"
        printf '{"kind":"ReplicaSet","metadata":{"name":"rag-agent-1","uid":"r1",%s,%s}}' \
            "$meta" "$(owner Deployment d1)"
        while [ "$pods" -gt 0 ]; do
            pod "$pods" '"phase":"Running","containerStatuses":[{"name":"agent","imageID":"'"${image%%@*}@$running"'"}]'
            pods=$((pods - 1))
        done
        [ ! -e cluster/evicted ] || pod evicted '"phase":"Failed","reason":"Evicted"'
        printf ']}' ;;
    '-n test-ns get job '*'{.metadata.uid}{"|"}{.metadata.deletionTimestamp}'*)
        readable "$5"
        [ -e "cluster/job-$5" ] || absent
        read=
        for name in uid deleting job; do value "$name-$5"; read="$read|$v"; done
        printf %s "${read#?}" ;;
    '-n test-ns get pods -l job-name='*)
        readable job-pods
        value "pods-${6#*=}"
        case "$call" in *' -o name '*) v=${v:+pod/of-the-job} ;; esac
        [ -z "$v" ] || echo "$v"
        [ "${EARLIER_JOB_RACE:-}-$6" != judged-job-name=generations ] || foreign_job ;;
    'create -f '*)
        case "${CREATE_RACE:-}" in
            scale) scaled 1 ;;
            # Scaled up and back to 0 by hand: the count is as recorded, a pod is still there. The first
            # question about the Job then gets no answer.
            pod) put pods 1; put unreadable-generations once ;;
            template) put image @OTHER_AGENT@; changed ;;
            unreadable) put unreadable-agent-pods '' ;;
            foreign-job) foreign_job ;;
        esac
        [ ! -e cluster/job-generations ] || refuse AlreadyExists
        : > applied
        # A suspended Job gets no pod until it is started.
        if grep -q '^  suspend: true$' "$3"; then job 'Suspended=True,' ''; else job '' 'Running|'; fi
        value created; put created $((v + 1))
        value created; put uid-generations "00000000-0000-4000-8000-00000000000$v"
        [ "${CREATE_RACE:-}" != no-uid ] || exit 0
        [ "${PAUSE_AT:-}" != create ] || pause  # the Job exists, the client has not answered yet
        value uid-generations; printf %s "$v" ;;
    '-n test-ns patch job generations '*)
        [ "${START_RACE:-}" != foreign-job ] || foreign_job
        [ "${PATCH_FAILS:-}" != start ] || refuse InternalError
        [ -e cluster/job-generations ] || refuse NotFound
        value uid-generations; have=$v
        ! field "$call" uid || [ "$v" = "$have" ] || refuse 'metadata.uid: field is immutable'
        job '' 'Running|'
        put started-uid "$have"
        value replicas; replicas=$v
        value pods; put agent-at-start "$replicas replicas, $v pods"
        printf false
        [ -z "${HOLD_ARM:-}" ] || : > "$HOLD_ARM" ;;  # the launcher's next child is its watcher
    '-n test-ns wait --for=condition=complete job/generations '*)
        [ -z "${READ_ONLY_DIST:-}" ] || chmod 555 dist
        here wait-pid
        case "${JOB_OUTCOME:-}" in
            fail | hang) exec /bin/sleep 60 ;;
            deleted)  # from another window, in the ordinary way: the pod has its grace period
                rm -f cluster/job-generations cluster/uid-generations; put pod-looks 5
                exec /bin/sleep 60 ;;
        esac
        until_there failed-pid
        [ "${JOB_OUTCOME:-}" != timeout ] || exit 1
        job 'Complete=True,' 'Succeeded|'
        case "${AFTER_JOB:-}" in
            unreadable) put unreadable-agent '' ;;
            record) put prior two ;;
            template) put image @OTHER_AGENT@; changed ;;
            image) put running sha256:other ;;
        esac ;;
    '-n test-ns wait --for=condition=failed job/generations '*)
        if [ -n "${PROBE_EXIT_DELAY:-}" ]; then
            # A client that takes a while to end after TERM, as a real one can.
            /bin/sleep 60 &
            trap 'kill $!; /bin/sleep "$PROBE_EXIT_DELAY"; exit 143' TERM
            here failed-pid
            wait
        fi
        here failed-pid
        [ "${JOB_OUTCOME:-}" = fail ] || exec /bin/sleep 60
        until_there wait-pid
        job 'Failed=True,' 'Failed|' ;;
    'delete --raw /apis/batch/v1/namespaces/test-ns/jobs/generations '*)
        how=; [ ! -e applied ] || how=${DELETE_JOB:-}
        [ "${EARLIER_JOB_RACE:-}" != stays ] || how=accepted
        case "$how" in
            unreadable) put unreadable-generations ''; refuse InternalError ;;
            fails) refuse InternalError ;;
        esac
        [ -e cluster/job-generations ] || refuse NotFound
        value uid-generations; have=$v
        ! field "$(cat "$5")" uid || [ "$v" = "$have" ] || refuse Conflict
        case "$how" in
            accepted | gone-late) put deleting-generations 2026-12-03T00:00:00Z ;;  # its pod is still there
            answer-lost) put deleting-generations 2026-12-03T00:00:00Z; refuse InternalError ;;
            *) rm -f cluster/*-generations ;;
        esac ;;
    '-n test-ns delete job generations'*) rm -f cluster/*-generations ;;  # by name: whoever's it is
    '-n test-ns wait --for=delete job/generations '*)
        [ -e cluster/deleting-generations ] || exit 0
        [ "${DELETE_JOB:-}" != gone-late ] || rm -f cluster/*-generations  # after the bounded wait gave up
        exit 1 ;;
    '-n test-ns get events --field-selector involvedObject.uid='*)
        value uid-generations
        case "$call" in *"involvedObject.uid=$v,reason=FailedCreate "*) echo "${EVENT_MESSAGE:-}" ;; esac ;;
    '-n test-ns get job generations --ignore-not-found '*' jsonpath={.metadata.uid}') value uid-generations; printf %s "$v" ;;
    '-n test-ns get job generations -o jsonpath={.status.active}'*) printf '   {}' ;;
    '-n test-ns get pods -l batch.kubernetes.io/controller-uid=@OWN_UID@ '*deletionTimestamp*)
        # The pods of a Job that somebody deleted: at each look less is left of the program, and then of its pod.
        value pod-looks; looks=$v
        case "$looks" in '') exit 0 ;; 5 | 4) put pod-looks $((looks - 1)); exit 1 ;; 2) put pods-generations 'Failed|2026-12-03T00:00:00Z' ;; 1) rm -f cluster/pods-generations ;; esac
        [ "$looks" = 0 ] || put pod-looks $((looks - 1))
        value pods-generations; echo "$v" ;;
    '-n test-ns get pods -l batch.kubernetes.io/controller-uid='*) readable new-pods ;;
    '-n test-ns get events --sort-by='*) ;;
    '-n test-ns logs job/generations') printf %s "${JOB_LOG:-}" ;;
    *) echo "$call" >> unknown-calls; exit 64 ;;
esac
""".replace("@OTHER_AGENT@", OTHER_AGENT).replace("@FOREIGN_UID@", FOREIGN_UID).replace("@OWN_UID@", OWN_UID)

# The second that the launcher waits between two refused patches passes at once.
SLEEP = '#!/bin/sh\n[ "$*" != 1 ] && [ "$*" != "${SKIP:-}" ] || exit 0\nexec /bin/sleep "$@"\n'
SKOPEO = '#!/bin/sh\nall=$*\nexec cat "registry/${all##*/}"\n'

# python3 for the stages of a tree. A program that only judges or maps what it is given answers once for each content,
# as install_rendering_helm does for Helm: the tree's programs, the arguments, the files and the input that it reads,
# and for the mappers the environment. Any other program is started, and so is each one after a test changed a program.
KEEPING_PYTHON = r"""#!/bin/sh
python=@PYTHON@ answers=@ANSWERS@ options='' given='' input='' files='' words=@PROGRAMS@ last='' out='' shells=''
while :; do case ${1-} in -I | -B) options="$options $1"; shift ;; *) break ;; esac; done
case "${1##*/} ${2-}" in
    'release_facts.py '* | 'image_manifest.py registry' | 'config_tool.py settings-among') ;;
    'change_view.py objects' | 'change_view.py changes' | *'.live '*) ;;
    'env_file.py --unknown') shells='scripts/airgap/*.sh' ;;  # it looks for a name in them
    'change_view.py '* | 'check_agent_rollout.py '* | 'check_pod_images.py '* | 'check_qdrant_render.py '*) given=input ;;
    'map_values.py '* | 'model_config.py '* | 'tunables.py --describe' | 'operator_keys.py --no-effect' | \
        'config_tool.py named-files' | 'config_tool.py check')
        # Without what names this tree and what only the stand-ins read. Where a key names a file, no answer is kept.
        given=$(unset @NOT_READ@; export -p)
        case $given in *_FILE=[\'\"][!\'\"]* | *_VALUES=[\'\"][!\'\"]*) exec "$python" $options "$@" ;; esac ;;
    *) exec "$python" $options "$@" ;;
esac
for file in airgap.env.example scripts/airgap/*.py scripts/airgap/*.json $shells src/rosetta/* src/rosetta/*/*; do
    [ -d "$file" ] || [ ! "$file" -nt "$0" ] || exec "$python" $options "$@"
done
for word; do
    if [ "$last" != --out ] && [ -f "$word" ]; then files="$files $word"; else words="$words ${#word}:$word"; fi
    [ "$last" != --out ] || out=$word
    last=$word
done
[ "$given" != input ] || input=$(cat; echo .)
kept=$answers/
for word in $(printf '%s\n' "$words" "$given" "$input" | sha256sum - $files); do
    [ "${#word}" != 64 ] || kept=$kept${word%????????????????????????????????}
done
if [ ! -d "$kept" ]; then
    new=$(mktemp -d "$answers/new.XXXXXX") code=0
    if [ -n "$input" ]; then printf %s "${input%.}" | "$python" $options "$@"; else "$python" $options "$@"; fi \
        > "$new/said" 2> "$new/warned" || code=$?
    cat "$new/warned" >&2
    cat "$new/said"
    # What may name this tree is not kept.
    if [ ! -s "$new/warned" ] && ! grep -qF "$PWD" "$new/said"; then
        echo "$code" > "$new/code"
        { [ -z "$out" ] || cp "$out" "$new/out"; } && mv -T "$new" "$kept" 2> /dev/null
    fi
    exit "$code"
fi
[ -z "$out" ] || cat "$kept/out" > "$out"
[ ! -s "$kept/said" ] || cat "$kept/said"
read -r code < "$kept/code"
exit "$code"
"""


@functools.cache
def _answers() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory()


def keep_python_answers(tree: Path, stand_ins: str = "", *, directory: str = "bin") -> None:
    """Puts KEEPING_PYTHON as python3 into this directory of TREE, once its programs are in place. STAND_INS: the text of
    its stand-ins, whose own variables no program reads."""
    held = sorted(path for place in ("airgap.env.example", "scripts/airgap/*", "src/rosetta/**/*") for path in tree.glob(place) if path.is_file())
    programs = "".join(f"{path.relative_to(tree)} {sha256_bytes(path.read_bytes())}\n" for path in held)
    own = set(re.findall(r"\$\{?([A-Z_]+)\b", stand_ins)) - {key.name for key in operator_keys.OPERATOR_KEYS}
    text = KEEPING_PYTHON
    for name, value in (("PYTHON", shutil.which("python3", path=system_path())), ("ANSWERS", _answers().name),
                        ("PROGRAMS", sha256_bytes(programs.encode())),
                        ("NOT_READ", " ".join(sorted({"PATH", "PWD", "OLDPWD", "HOME", "TMPDIR", "AIRGAP_ENV", "HELM_LOG", *own})))):
        text = text.replace(f"@{name}@", str(value))
    (tree / directory).mkdir(exist_ok=True)
    newest = max(path.stat().st_mtime_ns for path in held)
    os.utime(write_stub(tree / directory / "python3", text), ns=(newest, newest))


def _put(tree, **values):
    """Sets values of the fake cluster; None removes one."""
    for name, value in values.items():
        path = tree / "cluster" / name.replace("_", "-")
        if value is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(f"{value}\n")


def _get(tree, name):
    path = tree / "cluster" / name
    return path.read_text().rstrip("\n") if path.exists() else None


def _agent(tree):
    """deployment/rag-agent: its count, and what a disposal recorded on it."""
    record = {PRIOR: _get(tree, "prior"), RECORDED: _get(tree, "recorded")}
    return int(_get(tree, "replicas")), {key: value for key, value in record.items() if value is not None}


def _held(agent, count=2):
    """The agent as a disposal holds it."""
    return 0, {PRIOR: str(count), RECORDED: agent}


@contextlib.contextmanager
def _checkout(tmp_path):
    """A plain checkout and a namespace whose ingest has finished."""
    make_bin_tree(tmp_path, ["common.sh", "generations.sh", "ingest.sh", "map_values.py"])
    install_rendering_helm(tmp_path)
    write_stub(tmp_path / "bin" / "kubectl", CLUSTER)
    write_stub(tmp_path / "bin" / "sleep", SLEEP)
    keep_python_answers(tmp_path, CLUSTER)
    (tmp_path / "cluster").mkdir()
    _put(tmp_path, pvc="", rv=7, replicas=2, pods=2, image=OTHER_AGENT, job_ingest="Complete=True,",
         pods_ingest="Succeeded|", uid_ingest=EARLIER_UID)
    yield tmp_path
    unknown = tmp_path / "unknown-calls"
    assert not unknown.exists(), "the fake cluster has no answer for " + unknown.read_text()


def _packed(gen_tree):
    """That checkout as a packed release whose agent, by the digest its registry serves, runs in the namespace."""
    (gen_tree / "registry").mkdir()
    configs = {role: "sha256:" + digit * 64 for role, digit in (("ingest", "c"), ("agent", "a"))}
    for role, config in configs.items():
        manifest = json.dumps({"config": {"digest": config}, "layers": [{"digest": "sha256:" + "e" * 64}]}) + "\n"
        (gen_tree / "registry" / f"rosetta-{role}:{IMAGE_SHA}").write_text(manifest)
    write_signed_manifest(gen_tree / "dist", f"sha: {IMAGE_SHA}\n" + "".join(
        f"{role}_config_digest: {config}\n" for role, config in configs.items()))
    write_git_identity_stub(gen_tree, IMAGE_SHA)
    write_stub(gen_tree / "bin" / "skopeo", SKOPEO)
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    agent = f"reg.internal:5000/rosetta-agent@{digest}"
    _put(gen_tree, image=agent, running=digest)
    return gen_tree, agent


@contextlib.contextmanager
def _release(tmp_path):
    with _checkout(tmp_path) as tree:
        yield _packed(tree)


@pytest.fixture
def gen_tree(tmp_path):
    with _checkout(tmp_path) as tree:
        yield tree


@pytest.fixture
def site(gen_tree):
    return _packed(gen_tree)


def in_turn(place, names, rows, ids=()):
    """In the place of parametrize: one test plays the rows, and a failure names its row. PLACE makes a new tree for each, or
    names the fixtures that all of them share, where no row leaves anything to the next. In one process, what Helm and
    KEEPING_PYTHON answer is worked out once for all rows."""
    names = names.split(",") if isinstance(names, str) else names

    def joined(play):
        def test(request, tmp_path):
            for number, row in enumerate(rows):
                case = row if isinstance(row, type(pytest.param())) else pytest.param(*(row if isinstance(row, tuple) else (row,)))
                values = dict(zip(names, case.values, strict=True))
                try:
                    if isinstance(place, str):
                        play(*map(request.getfixturevalue, place.split()), **values)
                        continue
                    (base := tmp_path / str(number)).mkdir()
                    with place(base) as made:
                        play(made, **values)
                except BaseException as error:
                    error.add_note(f"row {number}: {ids[number] if ids else case.id or getattr(row, "__name__", row)}")
                    raise

        test.__name__, test.__doc__ = play.__name__, play.__doc__
        return test

    return joined


def _env(tree, env):
    return connected_checkout({
        "PATH": system_path(tree / "bin"),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "test-ns",
        "STORAGE_CLASS": "gp3-csi",
        "EMBED_MODEL": "test-embed",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",
        "AIRGAP_DRYRUN": "1",
        "QDRANT_SHARD_NUMBER": "6",
        "QDRANT_REPLICATION_FACTOR": "3",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        "QDRANT_PEER_URLS": "http://qdrant-0.qdrant-headless:6333,http://qdrant-1.qdrant-headless:6333",
        "USER": "site-op",
        **env,
    }, set(env))


def _run(tree, *args, script="generations.sh", **env):
    return subprocess.run(["sh", str(tree / "scripts" / "airgap" / script), *args], env=_env(tree, env), cwd=tree,
                          capture_output=True, text=True, timeout=120, check=False)


def _live(tree, *args, **env):
    return _run(tree, *args, AIRGAP_DRYRUN="0", **env)


def _dispose(tree, **env):
    return _live(tree, *_EXECUTE, **env)


@contextlib.contextmanager
def _started(tree, *args, shell="sh", stdout=subprocess.PIPE, stderr=subprocess.PIPE, **env):
    """A launcher for the test to stop, in a session of its own; nothing of it outlives the block."""
    command = ["bash", "--posix"] if shell == "bash-posix" else [shutil.which(shell) or "sh"]
    with subprocess.Popen([*command, str(tree / "scripts" / "airgap" / "generations.sh"), *(args or _EXECUTE)],
                          env=_env(tree, {"AIRGAP_DRYRUN": "0", **env}), cwd=tree, stdout=stdout, stderr=stderr,
                          text=True, start_new_session=True) as proc:
        try:
            yield proc
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)


def _until(tree, proc, *names):
    """Waits for files that the fake cluster writes."""
    deadline = time.monotonic() + 30
    while not all((tree / name).exists() for name in names):
        if proc.poll() is not None:
            pytest.fail(f"the launcher ended before {names}: {proc.communicate()}")
        assert time.monotonic() < deadline, f"{names} did not come"
        time.sleep(.02)


def _watchers_left(tree):
    return [name for name in WATCHERS if Path("/proc", (tree / name).read_text().strip()).exists()]


def _operations(tree):
    path = tree / "operations"
    return path.read_text() if path.exists() else ""


def _index(ops, needle, last=False):
    found = [i for i, op in enumerate(ops) if needle in op]
    assert found, needle
    return found[-1] if last else found[0]


def _patches(tree):
    return [json.loads(line.split(" -p ", 1)[1]) for line in _operations(tree).splitlines()
            if " patch deployment " in line]


def _rendered(tree):
    return (tree / "dist" / "generations-rendered.yaml").read_text()


def _module_args(tree):
    return rendered_container(_rendered(tree), "ingest")["args"]


# ------------------------------------------------- what is rendered

def test_dryrun_renders_the_generations_job_from_the_ingest_template(gen_tree):
    result = _run(gen_tree, "list", "--format", "json", CORPUS_PVC="my-manuals-pvc")
    assert result.returncode == 0, result.stderr
    rendered = _rendered(gen_tree)
    assert "\n  name: generations\n" in rendered and "backoffLimit: 0" in rendered
    container = rendered_container(rendered, "ingest")
    assert container["command"] == ["python3", "-m", "rosetta.ingest.generations"]
    assert container["args"] == ["list", *PROGRESS, "--format", "json"]
    assert [m["name"] for m in container["volumeMounts"]] == ["tmp", "work"]
    assert "claimName: ingest-work" in rendered and "my-manuals-pvc" not in rendered
    assert container["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                             "capabilities": {"drop": ["ALL"]}}
    assert "runAsNonRoot: true" in rendered and "type: RuntimeDefault" in rendered
    assert "automountServiceAccountToken: false" in rendered
    env = rendered_env(rendered, "ingest")
    assert env["QDRANT_PEER_URLS"].startswith("http://qdrant-0.qdrant-headless:6333,")
    assert (env["QDRANT_SHARD_NUMBER"], env["QDRANT_REPLICATION_FACTOR"]) == ("6", "3")
    assert "QDRANT_INGEST_TIMEOUT_S" not in env  # not set, so not named
    assert "reg.internal:5000/rosetta-ingest" in rendered
    block = rendered.split("- name: QDRANT_API_KEY", 1)[1][:200]
    assert "key: api-key" in block and "read-only" not in block
    assert "scale it to 0" not in result.stdout  # only dispose --execute stops readers
    assert _operations(gen_tree) == ""


def test_the_generations_job_differs_from_the_ingest_job_only_where_intended(gen_tree):
    """Both steps from one operator file with everything set that could tell them apart. What is for the agent alone
    (arms, site map, z/OS, tool research) reaches neither, and a value or file that deploy would refuse stops neither.
    The generations Job keeps its own deadline and no retry: of the limits only its wait moves."""
    repo = Path(__file__).resolve().parents[1]
    (gen_tree / "src" / "rosetta").mkdir(parents=True, exist_ok=True)
    shutil.copy(repo / "src" / "rosetta" / "site_map.py", gen_tree / "src" / "rosetta" / "site_map.py")
    shutil.copy(repo / "docs" / "site-map.example.yaml", gen_tree / "site-map.yaml")
    (gen_tree / "limits.yaml").write_text(
        "ingest:\n  job_deadline_s: 172800\n  job_retries: 1\n  scan_page_size: 500\ngenerations:\n  wait_s: 7200\n")
    site = {
        "CORPUS_PVC": "my-manuals-pvc", "INGEST_MEMORY_LIMIT": "48Gi", "INGEST_CPU_REQUEST": "3",
        "GATEWAY_CA_CONFIGMAP": "site-ca", "PULL_SECRET": "site-pull", "LIMITS_FILE": "limits.yaml",
        "QDRANT_INGEST_TIMEOUT_S": "45", "EMBED_TIMEOUT_S": "45.5", "EMBED_REQUEST_MAX_CHARS": "32000",
        "EMBED_REQUEST_MAX_INPUTS": "8", "SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT=32;RERANK_ENABLED=true",
        "SITE_MAP_FILE": "site-map.yaml", "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "DECOMPILER_ENABLED": "true",
        "ZOS_FTP_TRANSPORT_MODE": "ftps", "ZOS_FTP_CA_FILE": "/nonexistent/zq-site-ca.pem",
        "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read,manuals_search",
        "TOOL_RESEARCH_PIPE_SECRET": "tool-research-pipe", "TOOL_RESEARCH_GUIDANCE_ENABLED": "true"}
    listed = _run(gen_tree, "list", **site)
    ingest = _run(gen_tree, script="ingest.sh", **site)
    jobs = []
    for name, result in (("generations", listed), ("ingest", ingest)):
        assert result.returncode == 0, result.stderr
        values = (gen_tree / "dist" / f"rosetta-{name}-values.yaml").read_text()
        assert [key for key in ("arms", "siteMap", "zosRead", "toolResearch") if key in values] == []
        documents = yaml.safe_load_all((gen_tree / "dist" / f"{name}-rendered.yaml").read_text())
        jobs.append(next(d for d in documents if d and d["kind"] == "Job"))
    assert "job/generations --timeout=7200s" in listed.stdout
    assert [(job["spec"].pop("backoffLimit"), job["spec"].pop("activeDeadlineSeconds")) for job in jobs] == [
        (0, 86400), (1, 172800)]
    envs = []
    for job in jobs:
        container = job["spec"]["template"]["spec"]["containers"][0]
        assert container["resources"]["limits"]["memory"] == "48Gi"
        envs.append({entry["name"]: entry for entry in container.pop("env")})
        container.pop("command", None)
        container.pop("args")
        for named in (container["volumeMounts"], job["spec"]["template"]["spec"]["volumes"]):
            named[:] = [entry for entry in named if entry["name"] != "corpus"]
        for meta in (job["metadata"], job["spec"]["template"]["metadata"]):
            meta["labels"].pop("app")
        job["metadata"].pop("name")
    # The rest of the pod is the same, the key reference and the hardening included. Of the environment the
    # Job takes no setting of the ingest alone: the publication, the contextual model, the embedding requests.
    assert jobs[0] == jobs[1]
    generations, ingested = envs
    assert {name: ingested.get(name) for name in generations} == generations
    assert generations["QDRANT_INGEST_TIMEOUT_S"]["value"] == "45"
    assert ingested["INGEST_SCAN_PAGE_SIZE"]["value"] == "500" and "INGEST_SCAN_PAGE_SIZE" not in generations
    assert not {"EMBED_TIMEOUT_S", "EMBED_REQUEST_MAX_CHARS", "EMBED_REQUEST_MAX_INPUTS"} & set(generations)


def test_legitimate_values_at_the_limits_reach_the_job_as_single_arguments(gen_tree):
    ref = "C0._:/#-" * 16  # 128 characters, every allowed punctuation character
    operator = ("op.name_x@site-1" * 4)[:64]
    given = ("--build-id", BUILD, "--build-id", OTHER_BUILD, "--keep", "9999", "--allow-below-keep",
             "--recovery-ref", ref, "--execute")
    result = _run(gen_tree, "dispose-snapshots", *given, USER=operator)
    assert result.returncode == 0, result.stderr
    assert _module_args(gen_tree) == ["dispose-snapshots", *PROGRESS, *given, "--operator", operator]


def test_an_unusable_login_name_is_left_to_the_uid_fallback_with_a_warning(gen_tree):
    result = _run(gen_tree, *_SNAPSHOTS, "--execute", USER="DOMAIN\\op")
    assert result.returncode == 0, result.stderr
    assert _module_args(gen_tree) == ["dispose-snapshots", *PROGRESS, *_SNAPSHOTS[1:], "--execute"]
    assert "audit record names the pod's uid" in result.stderr


@pytest.mark.parametrize("name", ["o" * 65, "-op", ""])
def test_a_single_line_unusable_login_name_never_reaches_the_job(gen_tree, name):
    """Judged with the arguments; the missing setting ends the run after them."""
    result = _run(gen_tree, *_SNAPSHOTS, "--execute", USER=name, LOGNAME=name, STORAGE_CLASS="")
    assert "audit record names the pod's uid" in result.stderr
    assert "required variables unset: STORAGE_CLASS" in result.stderr


def test_dryrun_execute_previews_the_reader_stop_and_renders_the_attestation(gen_tree):
    result = _run(gen_tree, *_EXECUTE)
    assert result.returncode == 0, result.stderr
    args = _module_args(gen_tree)
    assert args[:-1] == ["dispose", *PROGRESS, *_EXECUTE[1:], "--operator", "site-op", "--readers-stopped"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", args[-1])
    for needle in ("this release's verified agent image", "scale it to 0", "always afterwards",
                   "refuse while cronjob/rag-site-eval exists or a Job or pod labelled app=rag-site-eval has not ended"):
        assert needle in result.stdout
    assert _operations(gen_tree) == ""


# ------------------------------------------------- arguments

def _refused(tree, result, needle):
    """The run ended in its arguments: nothing rendered, no client called."""
    assert result.returncode == 1, result.stdout
    assert needle in result.stderr
    assert not (tree / "dist").exists()
    assert _operations(tree) == ""


@pytest.mark.parametrize(("args", "needle"), [
    pytest.param((), "usage", id="no-command"),
    pytest.param(("purge",), "usage", id="unknown-command"),
    pytest.param(("dispose-snapshots",), "at least one --build-id", id="snapshots-of-no-build"),
    pytest.param(("dispose-snapshots", "--build-id", BUILD.upper()), "full lowercase build UUID", id="uuid-uppercase"),
    pytest.param(("dispose-snapshots", "--build-id", "aaaaaaaa0-000-4000-8000-000000000001"),
                 "full lowercase build UUID", id="uuid-dash-misplaced"),
    pytest.param(("dispose-snapshots", "--build-id", "aaaaaaaa-0000-4000-8000-00000000000g"),
                 "full lowercase build UUID", id="uuid-non-hex"),
    pytest.param(("dispose-snapshots", "--build-id", "-" * 36), "full lowercase build UUID", id="uuid-only-dashes"),
    pytest.param(("dispose-snapshots", "--build-id", NEVER), "never a collection name", id="collection-as-build-id"),
    pytest.param(("list", "--keep", "0"), "keeping 0 is not supported", id="keep-0"),
    pytest.param((*_SNAPSHOTS, "--keep", "01"), "--keep takes", id="keep-leading-zero"),
    pytest.param((*_SNAPSHOTS, "--keep", "-1"), "--keep takes", id="keep-negative"),
    pytest.param((*_SNAPSHOTS, "--keep", "10000"), "--keep takes", id="keep-five-digits"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref", "C" * 129), "--recovery-ref takes", id="ref-129-characters"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref", "-CHG"), "--recovery-ref takes", id="ref-leading-dash"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref", ""), "--recovery-ref takes", id="ref-empty"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref", "CHG-\xe9"), "--recovery-ref takes", id="ref-non-ascii-letter"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref", "bad ref;rm"), "--recovery-ref takes", id="ref-shell-characters"),
    pytest.param((*_SNAPSHOTS, "--recovery-ref"), "--recovery-ref needs a value", id="ref-missing"),
    pytest.param(("list", "--execute"), "unknown or misplaced argument", id="execute-on-list"),
    pytest.param((*_SNAPSHOTS, "--progress", "/elsewhere"), "unknown or misplaced argument", id="progress"),
    pytest.param(("dispose-unpublished",), "exactly one --collection", id="no-collection"),
    pytest.param((*_NEVER, "--collection", NEVER), "exactly one --collection", id="two-collections"),
    pytest.param(("dispose-unpublished", "--collection", "mainframe_manuals"), "--collection takes", id="alias"),
    pytest.param((*_NEVER, "--execute"), "needs --plan-digest once", id="unpublished-without-digest"),
    pytest.param((*_NEVER, "--plan-digest", DIGEST), "the dry run takes neither", id="unpublished-digest-on-dry-run"),
    pytest.param((*_NEVER, "--keep", "2"), "unknown or misplaced argument", id="unpublished-keep"),
])
def test_bad_arguments_refuse_before_any_render_or_cluster_call(gen_tree, args, needle):
    _refused(gen_tree, _live(gen_tree, *args), needle)


@pytest.mark.parametrize(("args", "needle"), [
    pytest.param(("dispose",), "exactly one --build-id", id="no-build"),
    pytest.param((*_DISPOSE, "--build-id", OTHER_BUILD), "exactly one --build-id", id="two-builds"),
    pytest.param((*_DISPOSE, "--execute", "--recovery-ref", "CHG-1"), "needs --plan-digest",
                 id="execute-without-digest"),
    pytest.param((*_DISPOSE, "--execute", "--plan-digest", DIGEST), "needs --recovery-ref", id="execute-without-ref"),
    pytest.param((*_EXECUTE, "--plan-digest", DIGEST), "needs --plan-digest once", id="digest-twice"),
    pytest.param((*_EXECUTE, "--recovery-ref", "CHG-2"), "needs --recovery-ref once", id="ref-twice"),
    pytest.param((*_DISPOSE, "--plan-digest", DIGEST), "go with dispose --execute", id="digest-on-dry-run"),
    pytest.param((*_DISPOSE, "--recovery-ref", "CHG-1"), "go with dispose --execute", id="ref-on-dry-run"),
    pytest.param((*_DISPOSE, "--plan-digest", DIGEST.upper()), "--plan-digest takes", id="digest-uppercase"),
    pytest.param((*_DISPOSE, "--plan-digest", DIGEST[:-1]), "--plan-digest takes", id="digest-63"),
    pytest.param((*_DISPOSE, "--plan-digest", DIGEST + "0"), "--plan-digest takes", id="digest-65"),
    pytest.param((*_DISPOSE, "--plan-digest", DIGEST[:-1] + "\n"), "--plan-digest takes", id="digest-newline"),
    # The attestation, the audit name and the inventory path are the launcher's, never the operator's.
    pytest.param((*_EXECUTE, "--readers-stopped", "2026-12-01T00:00:00Z"), "unknown or misplaced argument",
                 id="operator-attestation"),
    pytest.param((*_EXECUTE, "--progress", "/elsewhere/inventory.jsonl"), "unknown or misplaced argument",
                 id="operator-progress"),
    pytest.param((*_EXECUTE, "--operator", "someone"), "unknown or misplaced argument", id="operator-flag"),
    pytest.param((*_EXECUTE, "--format", "json"), "unknown or misplaced argument", id="format"),
])
def test_data_disposal_arguments_refuse_before_any_render_or_cluster_call(gen_tree, args, needle):
    _refused(gen_tree, _live(gen_tree, *args), needle)


@pytest.mark.parametrize(("args", "env", "needle"), [
    pytest.param((*_SNAPSHOTS, "--recovery-ref", "CHG-1\n--execute"), {}, "--recovery-ref takes", id="recovery-ref"),
    pytest.param(("dispose-snapshots", "--build-id", BUILD + "\n--execute"), {}, "full lowercase build UUID",
                 id="build-id"),
    pytest.param((*_SNAPSHOTS, "--keep", "2\n"), {}, "--keep takes", id="keep-trailing-newline"),
    pytest.param(("list", "--format", "json\n--keep\n2"), {}, "--format takes", id="format-control"),
    pytest.param(("dispose-unpublished", "--collection", NEVER + "\n--execute"), {}, "--collection takes",
                 id="collection"),
    pytest.param((*_SNAPSHOTS, "--execute"), {"USER": "site-op\n--allow-below-keep"}, "login name",
                 id="operator-user"),
    pytest.param((*_SNAPSHOTS, "--execute"), {"USER": "", "LOGNAME": "site-op\n--allow-below-keep"}, "login name",
                 id="operator-logname"),
    pytest.param((*_SNAPSHOTS, "--execute"), {"USER": "site-op\r"}, "login name", id="operator-carriage-return"),
])
def test_a_value_with_a_newline_is_refused_and_never_adds_a_flag(gen_tree, args, env, needle):
    """In a dry run too, which would show the flag in the rendered Job."""
    _refused(gen_tree, _run(gen_tree, *args, **env), needle)


# ------------------------------------------------- the listing and the other Jobs that stop no reader

def test_after_a_finished_ingest_the_job_runs_and_its_listing_is_printed(gen_tree):
    _put(gen_tree, job_generations="Complete=True,", pods_generations="Succeeded|", uid_generations=EARLIER_UID)
    result = _live(gen_tree, "list", "--keep", "1", "--format", "text",
                   JOB_LOG="GENERATIONS alias mainframe_manuals; live x\n")
    assert result.returncode == 0, result.stderr
    assert "GENERATIONS alias mainframe_manuals" in result.stdout
    assert _module_args(gen_tree) == ["list", *PROGRESS, "--keep", "1", "--format", "text"]
    ops = _operations(gen_tree).splitlines()
    # The finished earlier Job is removed under the uid the check judged, and
    # the removal is bounded (request and wait).
    delete = _index(ops, "delete --raw /apis/batch/v1/namespaces/test-ns/jobs/generations")
    assert "--request-timeout=30s" in ops[delete]
    options = json.loads((gen_tree / "dist" / "generations-delete-options.json").read_text())
    assert options == {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground",
                       "preconditions": {"uid": EARLIER_UID}}
    gone = _index(ops, "wait --for=delete job/generations")
    assert "--timeout=300s" in ops[gone]
    assert delete < gone < _index(ops, "create -f") < _index(ops, "logs job/generations")
    # No follower of the log, no lock (it changes nothing that a deploy could meet), no look at other readers.
    assert not [op for op in ops if "logs -f" in op or "change lock" in op or "rag-site-eval" in op]


def test_a_build_that_was_never_published_is_removed_under_the_change_lock_and_no_reader_stops(gen_tree):
    execute = (*_NEVER, "--execute", "--plan-digest", DIGEST, "--recovery-ref", "CHG-1373")
    result = _live(gen_tree, *execute, JOB_LOG="DONE mainframe_manuals__gen0a is removed\n")
    assert result.returncode == 0, result.stderr
    assert "is removed" in result.stdout
    assert _module_args(gen_tree) == ["dispose-unpublished", *PROGRESS, *execute[1:], "--operator", "site-op"]
    ops = _operations(gen_tree)
    assert ops.index("change lock taken") < ops.index("create -f") < ops.index("change lock given back")
    assert "patch deployment" not in ops and "scale" not in ops


@in_turn(_checkout, ("state", "needle"), [
    pytest.param({"pods_ingest": "Running|"}, "job/ingest exists", id="ingest-pod-still-running"),
    pytest.param({"job_ingest": None, "pods_ingest": "Succeeded|2026-11-26T00:00:00Z"}, "job/ingest exists",
                 id="ingest-pod-terminating"),
    pytest.param({"unreadable_ingest": ""}, "cannot read job/ingest", id="ingest-unreadable"),
    pytest.param({"unreadable_job_pods": ""}, "cannot read job/ingest", id="ingest-pods-unreadable"),
    pytest.param({"pvc": None}, "ingest-work PVC does not exist", id="no-work-volume"),
])
def test_cluster_preconditions_refuse_before_any_apply(gen_tree, state, needle):
    _put(gen_tree, **state)
    result = _live(gen_tree, "list")
    assert result.returncode == 1
    assert needle in result.stderr
    ops = _operations(gen_tree)
    assert "create" not in ops and "delete" not in ops


def test_a_refusal_ends_the_wait_promptly_and_prints_the_module_output(gen_tree):
    started = time.monotonic()
    result = _live(gen_tree, *_SNAPSHOTS, "--execute", JOB_OUTCOME="fail",
                   JOB_LOG="FAIL: E_NOT_DISPOSABLE: aaaaaaaa (KEEP_N); nothing deleted\n")
    assert time.monotonic() - started < 30
    assert result.returncode == 1
    assert "E_NOT_DISPOSABLE" in result.stdout
    assert "generations Job did not complete successfully" in result.stderr
    assert _watchers_left(gen_tree) == []
    assert not (gen_tree / "dist" / "generations-failed").exists()
    ops = _operations(gen_tree)
    assert ops.index("change lock taken") < ops.index("create -f") < ops.index("change lock given back")


def test_quota_refusal_uses_the_shared_fail_fast_and_bounded_removal(gen_tree):
    message = ('Error creating: pods "generations-x" is forbidden: exceeded quota: sentinel-q, '
               'requested: limits.memory=9991Gi, used: limits.memory=1Gi, limited: limits.memory=2Gi')
    _put(gen_tree, unreadable_new_pods="once")  # not known is not "no pod": asked again
    result = _live(gen_tree, "list", JOB_OUTCOME="hang", EVENT_MESSAGE=message, SKIP="5")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ResourceQuota refused the generations Job's pod" in result.stderr
    assert "lower INGEST_MEMORY_LIMIT in airgap.env" in result.stderr
    assert "the refused generations Job was removed; rerun sh scripts/airgap/generations.sh " in result.stderr
    assert "sentinel-q" not in result.stdout + result.stderr and "9991" not in result.stderr
    ops = _operations(gen_tree)
    assert ops.count("get pods -l batch.kubernetes.io/controller-uid=") == 2
    assert "delete job generations" not in ops  # no earlier Job; never by name
    deletes = [line for line in ops.splitlines() if line.startswith("delete --raw ")]
    assert len(deletes) == 1 and "--request-timeout=30s" in deletes[0]
    options = json.loads((gen_tree / "dist" / "generations-delete-options.json").read_text())
    assert options["preconditions"] == {"uid": OWN_UID}


@pytest.mark.parametrize(("cancel_signal", "code", "shell"), [("SIGINT", 130, "sh"), ("SIGTERM", 143, "bash-posix")])
def test_no_probe_outlives_a_cancelled_launcher_whose_output_is_read_slowly(gen_tree, cancel_signal, code, shell):
    """With stderr blocked, the exit handler's second observer stop comes late, while the
    Failed-condition observer is still reaping a slow probe; it must not give the probe up."""
    read_end, write_end = os.pipe()
    with os.fdopen(read_end, "rb") as reader, _started(
            gen_tree, "list", shell=shell, stdout=subprocess.DEVNULL, stderr=write_end, JOB_OUTCOME="hang",
            PROBE_EXIT_DELAY="0.6") as proc:
        _until(gen_tree, proc, *WATCHERS)
        os.set_blocking(write_end, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(write_end, b"\0" * 4096)
        os.set_blocking(write_end, True)
        os.close(write_end)
        proc.send_signal(getattr(signal, cancel_signal))
        time.sleep(.3)  # the slow reader: the launcher's warning line stays blocked this long
        text = b""
        while select.select([reader], [], [], 20)[0] and (part := os.read(read_end, 65536)):
            text += part
        assert _watchers_left(gen_tree) == []
        assert proc.wait(timeout=10) == code
        assert b"job/generations in namespace test-ns may still be running" in text


@in_turn(_release, ("head", "packed", "env", "needle"), [
    ("e" * 40, (IMAGE_SHA, "e" * 40), {}, "does not match the packed MANIFEST sha (eee"),
    ("e" * 40, ("", ""), {}, "checkout HEAD does not match the packed MANIFEST sha"),
    (IMAGE_SHA, ("upstream\n", "gap\n" + GAP_MANIFEST_LINES), {}, "this checkout is a gap release (origin: gap)"),
    (IMAGE_SHA, ("", ""), {"STORAGE_CLASS": "nfs-client"}, "looks like NFS"),
], ids=["another-release", "another-checkout", "undeclared-gap-release", "nfs"])
def test_what_is_not_the_release_of_this_place_is_refused_before_any_call(site, head, packed, env, needle):
    tree, _ = site
    write_git_identity_stub(tree, head)
    text = (tree / "dist" / "MANIFEST.txt").read_text()
    write_signed_manifest(tree / "dist", text.replace(*packed), origin=None)
    result = _live(tree, "list", **env)
    assert result.returncode == 1 and needle in result.stderr, result.stderr
    assert _operations(tree) == ""


# ------------------------------------------------- data disposal: the whole run

def test_execute_without_a_packed_manifest_refuses_before_any_change(gen_tree):
    result = _dispose(gen_tree)
    assert result.returncode == 1
    assert "needs this release's packed MANIFEST" in result.stderr
    assert "patch" not in _operations(gen_tree) and "create -f" not in _operations(gen_tree)
    assert _agent(gen_tree) == UP


def test_execute_stops_readers_runs_the_job_and_restores_the_recorded_count(site):
    """The cluster keeps what has ended: an earlier Job, Jobs and pods of the site evaluation, and an evicted agent
    pod, which is neither a wrong image nor a reader. None of it stops the disposal."""
    tree, agent = site
    _put(tree, job_generations="Complete=True,", pods_generations="Succeeded|", uid_generations=EARLIER_UID,
         site_eval_jobs=f"{NIGHT}|Complete=True,\nrag-site-eval-rehearse-20261208101500|FailureTarget=True,Failed=True,",
         site_eval_pods="Succeeded\nFailed", evicted="")
    before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    result = _dispose(tree, JOB_LOG="DONE build aaaaaaaa is retired\n", AGENT_GRACE="1230")
    after = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DONE build aaaaaaaa is retired" in result.stdout
    args = _module_args(tree)
    assert args[:-1] == ["dispose", *PROGRESS, *_EXECUTE[1:], "--operator", "site-op", "--readers-stopped"]
    assert before <= args[-1] <= after
    stop, restore = _patches(tree)
    assert stop == {"metadata": {"resourceVersion": "7", "annotations": {PRIOR: "2", RECORDED: agent}},
                    "spec": {"replicas": 0}}
    assert restore == {"metadata": {"resourceVersion": "8", "annotations": {PRIOR: None, RECORDED: None}},
                       "spec": {"replicas": 2}}
    assert (_agent(tree), _get(tree, "pods")) == (UP, "2")
    assert "agent restored" in result.stdout and "agent ready" in result.stdout
    # The Job is created suspended and started, by a patch naming its uid,
    # only after the final held-at-0 check: it starts with no reader left.
    suspended = (tree / "dist" / "generations-suspended.yaml").read_text()
    assert suspended == _rendered(tree).replace("\nspec:\n", "\nspec:\n  suspend: true\n", 1)
    assert (_get(tree, "started-uid"), _get(tree, "agent-at-start")) == (OWN_UID, "0 replicas, 0 pods")
    ops = _operations(tree).splitlines()
    create = _index(ops, "create -f dist/generations-suspended.yaml")
    evaluation = [i for i, op in enumerate(ops) if "get cronjob rag-site-eval --ignore-not-found" in op]
    drain = _index(ops, "--for=delete pod")
    # The finished earlier Job is replaced before the reader stop, so nothing but the held-at-0 recheck sits
    # between the stop and the create. The site evaluation is read before the first change and at that recheck.
    order = [_index(ops, "change lock taken"), evaluation[0], _index(ops, "delete --raw"),
             _index(ops, "deployments,statefulsets,replicasets,pods"), _index(ops, "patch deployment"), drain,
             evaluation[1], create, create + 1 + _index(ops[create + 1:], "get deployment rag-agent"),
             _index(ops, "patch job generations"), _index(ops, "--for=condition=complete"),
             _index(ops, "patch deployment", last=True), _index(ops, "rollout status"),
             _index(ops, "change lock given back")]  # no other change can start before the agent is back
    assert order == sorted(order) and len(evaluation) == 2
    assert [op for op in ops if "get jobs -l app=rag-site-eval" in op or "get pods -l app=rag-site-eval" in op]
    # A pod that may finish its answers for longer than the usual 600 s is waited for, an evicted one is not.
    assert "--timeout=1290s" in ops[drain] and not (tree / "waited-for-evicted").exists()


@in_turn(_release, "env", [
    pytest.param({"JOB_OUTCOME": "fail", "JOB_LOG": "FAIL: E_PLAN_CHANGED: nothing changed\n"}, id="module-refusal"),
    # The bounded wait for the deleted Job gives up, and the Job is gone all the same.
    pytest.param({"JOB_OUTCOME": "timeout", "DELETE_JOB": "gone-late"}, id="job-timeout"),
])
def test_the_agent_is_restored_whatever_the_job_outcome(site, env):
    tree, _ = site
    result = _dispose(tree, **env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _agent(tree) == UP
    if env["JOB_OUTCOME"] == "fail":
        assert "E_PLAN_CHANGED" in result.stdout
        return
    assert "stopped waiting: job/generations in namespace test-ns has not finished" in result.stderr
    assert "could not confirm that the disposal Job's pod has stopped" not in result.stderr
    # The unfinished Job is deleted before any reader comes back.
    ops = _operations(tree).splitlines()
    order = [_index(ops, "create -f"), _index(ops, "delete --raw"), _index(ops, "patch deployment", last=True)]
    assert order == sorted(order)
    assert _get(tree, "job-generations") is None


@in_turn(_release, ("cancel_signal", "code", "read_only_dist", "shell"), [
    ("SIGINT", 130, False, "sh"), ("SIGTERM", 143, False, "sh"), ("SIGHUP", 129, False, "sh"),
    ("SIGTERM", 143, False, "bash-posix"),
    # dist/ turns read-only under the run (a remount, a permission change): the stop still
    # deletes the Job, restores the agent and ends the launcher and its watcher.
    pytest.param("SIGTERM", 143, True, "sh", id="SIGTERM-143-dist-read-only-sh"),
])
def test_a_stopped_launcher_deletes_its_job_and_restores_the_agent(site, cancel_signal, code, read_only_dist, shell):
    tree, _ = site
    try:
        with _started(tree, shell=shell, JOB_OUTCOME="hang", READ_ONLY_DIST="1" if read_only_dist else "") as proc:
            _until(tree, proc, *WATCHERS)
            proc.send_signal(getattr(signal, cancel_signal))
            proc.wait(timeout=30)
            assert session_processes(proc.pid) == [], f"a watcher process outlived the launcher ({proc.returncode})"
            stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == code, stdout + stderr
        assert (_get(tree, "job-generations"), _agent(tree)) == (None, UP)
        ops = _operations(tree).splitlines()
        assert _index(ops, "delete --raw") < _index(ops, "patch deployment", last=True)
        assert (tree / "change-lock").exists() is read_only_dist, stderr
        assert _watchers_left(tree) == []
    finally:
        (tree / "dist").chmod(0o755)


@fork_window_proof
@pytest.mark.parametrize("held", ["watcher", "launcher"])
def test_a_stop_while_the_watcher_starts_still_ends_the_launcher(site, held):
    """The launcher is stopped while its Job watcher still has the launcher's handler, or
    (launcher) before the launcher has stored the watcher's pid (see
    helpers_airgap.HOLD_NEW_CHILD_C): the launcher still stops and waits for the watcher,
    deletes its Job, restores the agent and exits 143 within seconds, leaving no process
    and nothing that the next disposal would meet."""
    tree, _ = site
    hold = {"LD_PRELOAD": str(hold_preload(tree)), **{name: str(tree / name) for name in (
        "HOLD_ARM", "HOLD_STARTED", "HOLD_PROOF")}, **({"HOLD_PARENT": "1"} if held == "launcher" else {})}
    with _started(tree, JOB_OUTCOME="hang", **hold) as proc:
        _until(tree, proc, "HOLD_STARTED")
        deadline = time.monotonic() + 10
        # The launcher sleeps in its wait for the watcher, or is held itself.
        while Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "S":
            assert time.monotonic() < deadline, "the launcher does not wait"
        proc.send_signal(signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pytest.fail(f"launcher still running 15 s after its stop: {session_processes(proc.pid)}")
        assert session_processes(proc.pid) == [], "a child outlived the launcher"
    assert proc.returncode == 143, stdout + stderr
    assert (_get(tree, "job-generations"), _agent(tree)) == (None, UP)
    assert (tree / "HOLD_PROOF").exists(), f"no stop reached the held {held}: the window was not placed"
    assert not list((tree / "dist").glob("*-stopping.*")), "the stop record outlived the launcher"
    assert not (tree / "change-lock").exists()


def _a_killed_launcher_leaves_the_record_and_a_rerun_restores_it(site):
    """SIGKILL runs no trap. A rerun refuses while the Job is unfinished, then restores the
    recorded count, never re-recording the 0 it finds."""
    tree, agent = site
    with _started(tree, JOB_OUTCOME="hang") as proc:
        _until(tree, proc, *WATCHERS)
    assert _agent(tree) == _held(agent)
    (tree / "operations").unlink()

    # The killed run's lock is still there, and until it is removed nothing at all is changed: its
    # holder may be a disposal that has just stopped the agent, so this run must not bring it back.
    locked = _dispose(tree)
    assert locked.returncode == 1
    assert "E_CHANGE_RUNNING: airgap:generations holds namespace test-ns" in locked.stderr
    assert "airgap:generations changed nothing. That process is gone from this host" in locked.stderr
    assert _operations(tree) == "" and (tree / "change-lock").exists()
    (tree / "change-lock").unlink()

    held = _dispose(tree)
    assert held.returncode == 1
    assert "earlier job/generations" in held.stderr and "has not finished" in held.stderr
    assert "agent stays as it is" in held.stderr
    assert _agent(tree) == _held(agent)
    assert "patch" not in _operations(tree) and "create -f" not in _operations(tree)

    _put(tree, job_generations="Failed=True,", pods_generations="Failed|")
    (tree / "operations").unlink()
    rerun = _dispose(tree)
    assert rerun.returncode == 0, rerun.stderr
    assert "keeping that record" in rerun.stdout
    assert "is held at 0 with that record (2 replica(s) to restore)" in rerun.stdout
    assert "agent: recorded 2 replica(s)" not in rerun.stdout
    stop, restore = _patches(tree)
    assert stop["metadata"]["annotations"] == {PRIOR: "2", RECORDED: agent}
    assert restore["spec"] == {"replicas": 2}
    assert (_agent(tree), _get(tree, "pods")) == (UP, "2")


def _a_dropped_session_still_restores_the_agent(site):
    """HUP with the terminal gone: output errors must not cut the restore short."""
    tree, _ = site
    with _started(tree, JOB_OUTCOME="hang") as proc:
        _until(tree, proc, *WATCHERS)
        proc.stdout.close()
        proc.stderr.close()
        proc.send_signal(signal.SIGHUP)
        # Non-zero either way: 129, or 1 when the post-restore image check
        # could not print its verdict to the closed terminal.
        assert proc.wait(timeout=30) in (129, 1)
    assert (_get(tree, "job-generations"), _agent(tree)) == (None, UP)


@in_turn(_release, "shell", ["dash", "bash-posix"])
def test_a_vanished_stdout_reader_after_the_stop_still_restores_the_agent(site, shell):
    """No signal: the stdout reader goes away right after the stop patch, and the SIGPIPE
    on the next message must take the exit trap's restore."""
    tree, _ = site
    with _started(tree, shell=shell, PAUSE_AT="stop") as proc:
        _until(tree, proc, "at-pause")
        proc.stdout.close()
        (tree / "go").touch()
        assert proc.wait(timeout=60) != 0
    assert _agent(tree) == UP
    assert "create -f" not in _operations(tree)


@in_turn(_release, "shell", ["sh", "bash-posix"])
def test_an_interrupt_while_the_create_is_in_flight_still_deletes_the_created_job(site, shell):
    """Ctrl-C reaches the whole process group while the create call is in
    flight and the Job already exists: the client still returns its uid,
    the trap runs after it is assigned, and the exit deletes that Job and
    restores the agent."""
    tree, _ = site
    with _started(tree, shell=shell, PAUSE_AT="create") as proc:
        _until(tree, proc, "at-pause")
        assert _get(tree, "job-generations") is not None
        os.killpg(proc.pid, signal.SIGINT)
        (tree / "go").touch()
        stdout, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 130, stdout + stderr
    assert (_get(tree, "job-generations"), _agent(tree)) == (None, UP)
    assert "--for=condition=complete" not in _operations(tree)


# ------------------------------------------------- the proof, the record and the stop

@in_turn(_release, ("state", "needle"), [
    pytest.param({"image": OTHER_AGENT}, "not this release's agent", id="another-agent-in-the-template"),
    pytest.param({"image": f"reg.internal:5000/rosetta-agent:{IMAGE_SHA}"}, "not this release's agent",
                 id="tag-not-digest"),
    pytest.param({"image": ""}, "no agent container", id="no-agent-container"),
    pytest.param({"running": "sha256:" + "9" * 64}, "running pods do not use the verified registry images",
                 id="a-replica-runs-another-digest"),
    pytest.param({"paused": "true"}, "is paused", id="paused"),
    pytest.param({"rv": None}, "deployment/rag-agent does not exist", id="no-deployment"),
    pytest.param({"unreadable_agent": ""}, "cannot read deployment/rag-agent", id="deployment-unreadable"),
    pytest.param({"rv": ""}, "cannot read deployment/rag-agent in namespace test-ns; nothing changed", id="no-version"),
])
def test_an_agent_not_proven_reader_aware_refuses_before_the_stop(site, state, needle):
    tree, _ = site
    _put(tree, **state)
    result = _dispose(tree)
    assert result.returncode == 1
    assert needle in result.stderr
    # Same-release rule: never advise deploying this release over another,
    # which may be newer.
    assert "deploy this release" not in result.stderr
    # Nothing was stopped, so no word of a restore; only an unreadable agent may still be held.
    assert ("restore" in result.stderr) == needle.startswith("cannot read")
    ops = _operations(tree)
    assert "patch" not in ops and "create -f" not in ops


@pytest.mark.parametrize("race", ["scale"])
def test_a_write_between_the_proof_read_and_the_stop_patch_repeats_the_proof(site, race):
    """The agent runs 2 replicas beside a stale record of 3. A hand scale to 1 lands between the
    proof's read and the stop patch, a status write (the version only) between the restore's read and
    its patch: each conditional patch is refused and decided again on a fresh read, and what is
    recorded and restored is the live count."""
    tree, agent = site
    _put(tree, prior=3, recorded=agent)
    result = _dispose(tree, STOP_RACE=race, RESTORE_RACE="status")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(p["metadata"]["resourceVersion"], p["metadata"]["annotations"], p["spec"]["replicas"])
            for p in _patches(tree)] == [
        ("7", {PRIOR: "2", RECORDED: agent}, 0), ("8", {PRIOR: "1", RECORDED: agent}, 0),
        ("9", {PRIOR: None, RECORDED: None}, 1), ("10", {PRIOR: None, RECORDED: None}, 1)]
    assert "keeping that record" not in result.stdout and "held at 0 with that record" not in result.stdout
    assert "agent: recorded 1 replica(s) on deployment/rag-agent and scaled it to 0" in result.stdout
    assert "agent restored" in result.stdout
    assert _get(tree, "agent-at-start") == "0 replicas, 0 pods"
    assert (_agent(tree), _get(tree, "pods")) == ((1, {}), "1")


def _a_stop_patch_refused_on_every_attempt_stops_at_the_bound_and_changes_nothing(site):
    tree, _ = site
    result = _dispose(tree, PATCH_FAILS="stop")
    assert result.returncode == 1
    assert "could not record the replica count and scale deployment/rag-agent to 0" in result.stderr
    assert [p["spec"]["replicas"] for p in _patches(tree)] == [0, 0, 0]
    assert "create -f" not in _operations(tree)
    assert _agent(tree) == UP


@in_turn(_release, ("after_stop", "needle"), [
    pytest.param("stuck", "agent pods are still present", id="stuck"),
    pytest.param("unlisted", "cannot list the agent pods", id="unlisted"),
    pytest.param("scaled", "is no longer held at 0", id="scaled-back"),
    pytest.param("pod", "an agent pod appeared after the stop", id="pod-appeared"),
])
def test_agent_pods_that_do_not_stop_or_an_agent_back_before_the_apply_refuse_the_job(site, after_stop, needle):
    """The readers must be gone, and each half of the held-at-0 recheck is pinned. An agent scaled back by something
    else keeps its live count, and this run's record stays beside it, stale and never applied; otherwise the exit trap
    restores the count and removes the record."""
    tree, agent = site
    result = _dispose(tree, AFTER_STOP=after_stop)
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr
    assert after_stop in ("scaled", "pod") or "readers stopped" not in result.stdout
    assert "create -f" not in _operations(tree)
    assert _agent(tree) == ((1, _held(agent)[1]) if after_stop == "scaled" else UP)


def _a_template_edit_during_the_drain_refuses_before_the_create(site):
    """The held-at-0 recheck compares the image too: a template edited to another release during the
    drain refuses before any Job exists, and the hold and record stay (that image is not restored)."""
    tree, agent = site
    result = _dispose(tree, AFTER_STOP="template")
    assert result.returncode == 1
    assert "no longer held at 0 on the proven image" in result.stderr
    assert "create -f" not in _operations(tree)
    assert _agent(tree) == _held(agent)


# ------------------------------------------------- the Job: created, started, deleted by its uid
# A launcher deletes only the Job it created; a refused creation deletes nothing.

@in_turn(_release, ("race", "needle", "left"), [
    pytest.param("judged", "another job/generations", ("", FOREIGN_UID), id="dispose-execute"),
    pytest.param("stays", "could not remove the earlier job/generations", ("Complete=True,", EARLIER_UID), id="still-there"),
])
def test_the_earlier_finished_job_is_removed_only_by_the_uid_judged_finished(site, race, needle, left):
    """The preflight judges the earlier Job finished; right after that read another run's Job takes the
    name. The delete is conditional on the uid that was judged, not on one read again, so the other
    run's Job stays. Or the earlier Job is still there after the delete. Nothing changes either way."""
    tree, _ = site
    _put(tree, job_generations="Complete=True,", pods_generations="Succeeded|", uid_generations=EARLIER_UID)
    result = _live(tree, *_EXECUTE, EARLIER_JOB_RACE=race)
    assert result.returncode == 1
    assert needle in result.stderr
    assert (_get(tree, "job-generations"), _get(tree, "uid-generations")) == left
    assert "patch" not in _operations(tree)
    assert _agent(tree) == UP


@in_turn(_release, ("race", "needle", "job"), [
    ("foreign-job", "could not create job/generations", ("", FOREIGN_UID)),
    ("no-uid", "the create returned no usable uid", ("Suspended=True,", OWN_UID))])
def test_a_second_run_refuses_while_another_runs_job_exists_and_deletes_nothing(site, race, needle, job):
    """Another run creates its Job after this run's preflight: the create-only call is refused, nothing
    is deleted, and the agent stays held at 0 with its record while that Job may delete. So does a Job without a
    uid of its own."""
    tree, agent = site
    result = _dispose(tree, CREATE_RACE=race)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "has not finished" in result.stderr and "agent stays as it is" in result.stderr
    assert (_get(tree, "job-generations"), _get(tree, "uid-generations")) == job
    assert "delete --raw" not in _operations(tree)
    assert _agent(tree) == _held(agent)


@in_turn(_release, ("race", "needle"), [
    pytest.param("scale", "changed after the held-at-0 recheck", id="scaled-back"),
    pytest.param("template", "changed after the held-at-0 recheck", id="another-image"),
    pytest.param("pod", "an agent pod appeared after the held-at-0 recheck", id="pod-appeared"),
    pytest.param("unreadable", "cannot list the agent pods", id="pods-unreadable"),
])
def test_an_agent_back_between_the_recheck_and_the_job_creation_deletes_that_job_before_it_starts(site, race, needle):
    """Nothing binds the creation of the Job to the held-at-0 recheck's read:
    the final check after the creation finds the agent scaled back, or one of
    its pods, or cannot list them, so the run deletes the Job it created (by its uid) while
    it is still suspended: it never had a pod. A live count stands, a held one is restored."""
    tree, agent = site
    result = _dispose(tree, CREATE_RACE=race)
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr and "never started" in result.stderr
    ops = _operations(tree)
    assert "--for=condition=complete" not in ops and "patch job" not in ops
    assert "delete --raw /apis/batch/v1/namespaces/test-ns/jobs/generations" in ops
    assert _get(tree, "job-generations") is None
    assert _agent(tree) == {"scale": (1, _held(agent)[1]), "template": _held(agent)}.get(race, UP)


def _an_api_lost_after_a_hand_scale_and_the_create_never_claims_the_agent_is_held(site):
    """A hand scale between the recheck and the create, then the bastion
    loses the API: the final check cannot read the Deployment, and the
    suspended Job cannot be deleted. It never started, so nothing runs; the
    messages say what is known and never that the agent stays at 0."""
    tree, _ = site
    result = _dispose(tree, CREATE_RACE="scale", PARTITION_AFTER_CREATE="true")
    assert result.returncode == 1
    assert "stays at 0" not in result.stderr
    assert "never started" in result.stderr
    assert "cannot read job/generations, so the agent is left as it is" in result.stderr
    assert "could not be restored" not in result.stderr
    assert (_get(tree, "job-generations"), _get(tree, "started-uid")) == ("Suspended=True,", None)
    assert _get(tree, "replicas") == "1"


def _a_start_patch_for_another_uid_is_refused_and_deletes_nothing(site):
    """Between the create and the start, this run's Job is replaced by another run's Job of the same
    name: the start patch names this run's uid and is refused. Nothing is deleted and the agent stays
    held with its record."""
    tree, agent = site
    result = _dispose(tree, START_RACE="foreign-job")
    assert result.returncode == 1
    assert "could not start job/generations" in result.stderr
    assert "nothing was deleted" in result.stderr and "agent restored" not in result.stdout
    assert "delete --raw" not in _operations(tree)
    assert (_get(tree, "uid-generations"), _get(tree, "started-uid")) == (FOREIGN_UID, None)
    assert _agent(tree) == _held(agent)


def _a_failed_start_patch_keeps_the_hold_and_the_next_run_names_the_suspended_job(site):
    """The start patch fails (the outcome is unknown, so the Job may run):
    nothing is deleted and the agent stays held. The next run refuses and
    names the suspended Job; after the operator deletes it, the next
    disposal finishes."""
    tree, agent = site
    result = _dispose(tree, PATCH_FAILS="start")
    assert result.returncode == 1
    assert "could not start job/generations" in result.stderr
    assert "delete --raw" not in _operations(tree)
    assert (_get(tree, "job-generations"), _agent(tree)) == ("Suspended=True,", _held(agent))

    (tree / "operations").unlink()
    held = _dispose(tree)
    assert held.returncode == 1
    assert "is suspended" in held.stderr and "never ran" in held.stderr
    assert "patch" not in _operations(tree)
    assert _agent(tree) == _held(agent)

    _put(tree, job_generations=None, pods_generations=None, uid_generations=None)
    finished = _dispose(tree)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert (_agent(tree), _get(tree, "pods")) == (UP, "2")


@pytest.mark.parametrize("shell", ["sh"])
def test_a_stopped_launcher_deletes_only_the_job_it_created(site, shell):
    """While this run watches, its Job is replaced by another run's Job of the
    same name. A stop deletes nothing: the Job it created is gone, and the
    agent stays held while the other run's Job may delete."""
    tree, agent = site
    with _started(tree, shell=shell, JOB_OUTCOME="hang") as proc:
        _until(tree, proc, *WATCHERS)
        _put(tree, job_generations="", pods_generations="Running|", uid_generations=FOREIGN_UID)
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
    assert proc.returncode == 1, stdout + stderr
    assert "has not finished" in stderr and "agent stays as it is" in stderr
    assert (_get(tree, "uid-generations"), _get(tree, "deleting-generations")) == (FOREIGN_UID, None)
    assert _agent(tree) == _held(agent)


@in_turn(_release, "outcome", ["deleted", "stopped"])
def test_the_agent_comes_back_after_the_pod_of_a_job_that_somebody_deleted(site, outcome):
    """The Job is gone at once and its pod stops later. The agent waits for that pod and not for a person, whether the watch
    or a Ctrl-C ended the wait. The next disposal then goes through."""
    tree, _ = site
    if outcome == "stopped":
        with _started(tree, JOB_OUTCOME="hang", SKIP="5") as proc:
            _until(tree, proc, *WATCHERS)
            _put(tree, pod_looks=3, job_generations=None)
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=30)
        code = proc.returncode
    else:
        result = _dispose(tree, JOB_OUTCOME=outcome, SKIP="5")
        code, stdout, stderr = result.returncode, result.stdout, result.stderr
    assert (code, _agent(tree), _get(tree, "pod-looks")) == (130 if outcome == "stopped" else 1, UP, "0"), stdout + stderr
    # The watch itself waits for the pod; after a Ctrl-C the way out does.
    assert ("was deleted before it finished" in stderr) != ("waiting up to 60 s for its pod" in stderr) == (outcome == "stopped"), stderr
    assert "did not create" not in stderr and not (tree / "change-lock").exists()
    if outcome == "deleted":
        _put(tree, pod_looks=None)
        assert (_dispose(tree).returncode, _agent(tree)) == (0, UP)


@in_turn(_release, "delete", ["accepted", "answer-lost"])
def test_an_accepted_but_unconfirmed_job_delete_restores_the_agent(site, delete):
    """Marked for deletion with its pod outliving the bounded wait: the agent comes back with a warning."""
    tree, _ = site
    result = _dispose(tree, JOB_OUTCOME="timeout", DELETE_JOB=delete)
    assert result.returncode == 1
    assert "could not confirm that the disposal Job's pod has stopped" in result.stderr
    assert "could not be deleted" not in result.stderr
    assert _agent(tree) == UP


@in_turn(_release, "delete", ["fails", "unreadable"])
def test_a_failed_job_delete_keeps_the_agent_at_0_until_the_job_has_ended(site, delete):
    """The delete request failed (or the Job is unreadable after it), so the Job may still
    delete: the agent stays at 0 with its record, and the message says when to run again."""
    tree, agent = site
    result = _dispose(tree, JOB_OUTCOME="timeout", DELETE_JOB=delete)
    assert result.returncode == 1
    assert "could not be deleted" in result.stderr
    assert "once it has ended, rerun this command, which finishes the disposal and restores the agent" in result.stderr
    assert "agent restored" not in result.stdout
    assert _get(tree, "job-generations") == ""
    assert _agent(tree) == _held(agent)
    assert len(_patches(tree)) == 1  # the stop only


# ------------------------------------------------- the restore

def test_a_rerun_that_refuses_after_a_kill_still_restores_the_agent(site):
    tree, agent = site
    _put(tree, replicas=0, pods=0, prior=3, recorded=agent, job_ingest="")
    result = _dispose(tree)
    assert result.returncode == 1
    assert "job/ingest exists" in result.stderr
    assert _agent(tree) == (3, {})
    assert "create -f" not in _operations(tree)


def _a_record_whose_image_no_longer_matches_is_not_restored(site):
    tree, agent = site
    _put(tree, replicas=0, pods=0, prior=3, recorded=agent, image=OTHER_AGENT, job_ingest="")
    result = _dispose(tree)
    assert result.returncode == 1
    assert "agent image changed after the agent was stopped" in result.stderr
    assert _get(tree, "replicas") == "0"


def _a_hand_scale_before_the_restore_patch_is_never_overwritten(site):
    """The agent is scaled to 1 by hand between the restore's read and its
    patch: the conditional patch is refused, and the re-read finds a live
    count beside the record, which is stale and never applied."""
    tree, agent = site
    result = _dispose(tree, RESTORE_RACE="scale")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _agent(tree) == (1, _held(agent)[1])
    assert "the record is stale and was not applied" in result.stderr
    assert "agent restored" not in result.stdout


def _a_template_edit_before_the_restore_patch_beside_an_accepted_delete_keeps_the_hold(site):
    """The worst case: the run's unfinished Job was deleted (accepted, its pod still there) and the agent
    template is edited to another release between the restore's read and its patch. The re-read repeats the
    recorded-image check: the agent stays at 0 with its record."""
    tree, agent = site
    result = _dispose(tree, RESTORE_RACE="template", JOB_OUTCOME="timeout", DELETE_JOB="accepted")
    assert result.returncode == 1
    assert "agent image changed after the agent was stopped" in result.stderr
    assert "agent restored" not in result.stdout
    assert _agent(tree) == _held(agent)


def _a_failed_restore_exits_non_zero_with_the_exact_command_and_keeps_the_record(site):
    tree, agent = site
    result = _dispose(tree, PATCH_FAILS="restore")
    assert result.returncode == 1
    assert "the agent was not restored" in result.stderr
    assert '"spec":{"replicas":2}' in result.stderr
    assert [p["spec"]["replicas"] for p in _patches(tree)] == [0, 2, 2, 2]  # the stop, then three attempts
    assert _agent(tree) == _held(agent)


@in_turn(_release, ("after", "said"), [
    ("unreadable", "so a replica count held by a disposal could not be restored"),
    ("record", "is not a replica count; the agent was not restored"),
    ("template", "agent image changed after the agent was stopped"),
    ("scaled", "could not be set back to 2 replica(s). Restore it with: "),
    ("not-ready", "did not become ready within"),
    ("image", "running pods do not use the verified registry images"),
])
def test_a_disposal_that_succeeds_without_its_agent_back_does_not_end_with_0(site, after, said):
    """Nothing else is wrong here, so the exit code says that the chat is down."""
    tree, _ = site
    result = _dispose(tree, AFTER_JOB=after)
    assert _get(tree, "job-generations") == "Complete=True,"
    assert result.returncode == 1 and said in result.stderr, result.stdout + result.stderr
    assert "agent ready" not in result.stdout


def _a_dry_run_reports_an_agent_held_by_an_interrupted_disposal(site):
    tree, agent = site
    _put(tree, replicas=0, pods=0, prior=2, recorded=agent)
    result = _live(tree, *_DISPOSE)
    assert result.returncode == 0, result.stderr
    assert "held at 0 by an interrupted data disposal" in result.stderr
    assert "patch" not in _operations(tree)
    image = rendered_container(_rendered(tree), "ingest")["image"]
    assert image.startswith("reg.internal:5000/rosetta-ingest@sha256:")


def _a_dry_run_does_not_report_a_stale_record_as_a_held_agent(site):
    tree, agent = site
    _put(tree, prior=1, recorded=agent)
    result = _live(tree, *_DISPOSE, "--keep", "2", "--allow-below-keep")
    assert result.returncode == 0, result.stderr
    assert _module_args(tree) == ["dispose", *PROGRESS, *_DISPOSE[1:], "--keep", "2", "--allow-below-keep"]
    assert "held at 0" not in result.stderr
    assert "patch" not in _operations(tree)


@in_turn(_release, "play", [
    _a_killed_launcher_leaves_the_record_and_a_rerun_restores_it, _a_dropped_session_still_restores_the_agent,
    _a_record_whose_image_no_longer_matches_is_not_restored, _a_hand_scale_before_the_restore_patch_is_never_overwritten,
    _a_template_edit_before_the_restore_patch_beside_an_accepted_delete_keeps_the_hold,
    _a_failed_restore_exits_non_zero_with_the_exact_command_and_keeps_the_record,
    _a_dry_run_reports_an_agent_held_by_an_interrupted_disposal, _a_dry_run_does_not_report_a_stale_record_as_a_held_agent,
])
def test_the_record_on_the_agent_decides_what_is_restored_and_what_is_said(site, play):
    """A disposal that was cut off, or that finds its record or its agent changed."""
    play(site)


# --- the scheduled site evaluation: a reader the agent stop does not reach ----

SITE_EVAL_REFUSAL = ("FAIL: the scheduled site evaluation is on or still running in namespace test-ns "
                     "(cronjob/rag-site-eval exists, or a Job or pod labelled app=rag-site-eval has not ended)")


def _untouched(tree):
    ops = _operations(tree)
    assert "patch" not in ops and "create" not in ops and "delete" not in ops
    assert (_agent(tree), _get(tree, "pods")) == (UP, "2")


@in_turn(_release, "evaluation", [
    pytest.param({"site_eval_cronjob": ""}, id="cronjob"),
    pytest.param({"site_eval_pods": "Pending"}, id="pod-pending"),
    pytest.param({"site_eval_pods": "Succeeded\nUnknown"}, id="pod-unknown"),
    pytest.param({"site_eval_jobs": f"{NIGHT}|"}, id="job-without-a-pod"),
])
def test_disposal_refuses_while_the_site_evaluation_may_read_and_the_next_one_completes_after_it(site, evaluation):
    """The refusal leaves nothing behind, so the next disposal is the ordinary one: beside evaluations that have
    ended it is test_execute_stops_readers_runs_the_job_and_restores_the_recorded_count."""
    tree, _ = site
    _put(tree, **evaluation)
    result = _dispose(tree)
    assert result.returncode == 1, result.stdout
    assert SITE_EVAL_REFUSAL in result.stderr
    assert "wait until kubectl -n test-ns get cronjobs,jobs,pods -l app=rag-site-eval shows nothing running" \
        in result.stderr
    _untouched(tree)


@in_turn(_release, "unreadable", ["cronjob", "jobs", "pods"])
def test_an_unreadable_site_evaluation_refuses_the_disposal(site, unreadable):
    tree, _ = site
    _put(tree, **{f"unreadable_{unreadable}": ""})
    result = _dispose(tree)
    assert result.returncode == 1, result.stdout
    assert "FAIL: cannot read the scheduled site evaluation" in result.stderr
    _untouched(tree)


def _a_site_evaluation_turned_on_during_the_drain_refuses_before_the_create_and_restores_the_agent(site):
    """A pod of it runs at the held-at-0 recheck."""
    tree, _ = site
    result = _dispose(tree, AFTER_STOP="site-eval")
    assert result.returncode == 1, result.stdout
    assert SITE_EVAL_REFUSAL in result.stderr
    assert "create -f" not in _operations(tree)
    assert _agent(tree) == UP


@in_turn(_release, "play", [
    _a_stop_patch_refused_on_every_attempt_stops_at_the_bound_and_changes_nothing,
    _a_template_edit_during_the_drain_refuses_before_the_create,
    _an_api_lost_after_a_hand_scale_and_the_create_never_claims_the_agent_is_held,
    _a_start_patch_for_another_uid_is_refused_and_deletes_nothing,
    _a_failed_start_patch_keeps_the_hold_and_the_next_run_names_the_suspended_job,
    _a_site_evaluation_turned_on_during_the_drain_refuses_before_the_create_and_restores_the_agent,
])
def test_a_step_between_the_stop_and_the_start_that_fails_ends_the_disposal(site, play):
    """What meanwhile changed or was refused, from the stop of the agent to the start of the Job."""
    play(site)
