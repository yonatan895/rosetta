#!/bin/sh
# Do the Route and the proxies before Open WebUI carry an answer longer than 300 seconds?
# (docs/deploy.md#long-answer-check)
#
#   sh scripts/airgap/long_answer_check.sh
#
# Holds one browser connection to https://OPENWEBUI_HOST for 30 seconds longer than ROUTE_TIMEOUT_S
# (300 while unset or smaller), which no permitted answer exceeds. Run it after the deploy that set
# ROUTE_TIMEOUT_S, on a machine that reaches Open WebUI the way the users do. It needs no cluster login,
# signs in nowhere and changes nothing. Exit 0 passed, 1 failed, 2 not checked.

set -eu

trap 'echo "LONG ANSWER CHECK NOT DONE: stopped at the inputs. This says nothing about long answers." >&2; exit 2' EXIT
. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
require_env OPENWEBUI_HOST
_route=${ROUTE_TIMEOUT_S:-300}
case "$_route" in
    *[!0-9]*|???????????*) die "ROUTE_TIMEOUT_S must be an integer from 1 to 3600" ;;
esac
[ "$_route" -ge 1 ] && [ "$_route" -le 3600 ] || die "ROUTE_TIMEOUT_S must be an integer from 1 to 3600"
[ "$_route" -ge 300 ] || _route=300
# Decimal, as the mapper reads it: $(( )) takes 0600 as octal.
while [ "${_route#0}" != "$_route" ]; do _route=${_route#0}; done
_seconds=$((_route + 30))

trap - EXIT
if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] read-only: python3 -I scripts/airgap/long_answer_check.py $OPENWEBUI_HOST $_seconds"
    exit 0
fi
echo "==> Holding one browser connection to https://$OPENWEBUI_HOST for $_seconds seconds. No sign-in, no question, no change."
exec python3 -I scripts/airgap/long_answer_check.py "$OPENWEBUI_HOST" "$_seconds"
