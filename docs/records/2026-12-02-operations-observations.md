# Dated observations on upgrades, Qdrant peers and gap packing, 2026-09-21 to 2026-12-02

Four measured statements as they stood in [the operations guide](../install_and_ops.md) and in [the gap release
runbook](../runbooks/gap-release.md) until 2026-12-25, word for word. The guides hold the rules that follow from them.

## Rolling maintenance of Qdrant peers

- **Rolling maintenance** evicts/restarts one peer at a time
  (`maxUnavailable: 1` limits voluntary disruption only) and **waits for
  full shard recovery before the next eviction**. A PDB does not see
  replica catch-up and does not cover involuntary failures. ACTIVE
  placement alone is not read convergence — observed 2026-09-21: a rejoined
  peer reports ACTIVE replicas before finishing data sync — so verify exact
  reads (not only the verifier's placement verdict) before the next
  disruption or any cutover.

## Replacing a Qdrant peer

- **Peer replacement is not stop/wipe/start.** Observed 2026-09-21 against
  the pinned `v1.19.0-unprivileged` image: a fresh container restarted at
  the same URI while the dead peer still holds shards is refused
  (`peer URI ... already used by peer ... which still has shards, remove
  its shards first or use a different URI`) and crash-loops. Replacement
  is an explicit multi-step procedure — inspect, remove the dead peer's
  shards/membership through the supported API, join, then verify placement
  plus exact corpus/control data — whose acceptance is still open.
  Until then, the supported recovery for a lost peer with
  unrecoverable storage is a tested fresh rebuild from protected originals
  with explicitly accepted downtime (POC path); no untested
  distributed-restore or uninterrupted-HA promise is implied.

## Upgrade, rollback and re-upgrade without a new index

- Rehearsal (2026-11-15, Kind, 2cd8f67d to 419625a5, upgrade, rollback and
  re-upgrade): validate 1 s, load 17 s, deploy about 30 s. Alias, points,
  publication record, claims and the Qdrant pod were unchanged at every
  step, and no ingest Job ran.

## Cost of packing a gap release

- **Cost.** On the 1335a9f7 bundle with a one-line change in each tree,
  pack took 28.6 s and the Python process that ran classify, pack,
  assemble and verify peaked at 78 MB resident (`ru_maxrss`; its git
  children at 105 MB), measured on
  2026-12-02; again 28 s and 77 MB after pack and verify began to rebuild
  each replaced archive's hash. The scratch and `out/` directories stay on
  `/work`.
