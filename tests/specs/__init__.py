"""Executable state-machine specs; owner of the practice (docs/testing.md#executable-specs).

`checker.py` (stdlib, breadth first) checks explicit-state models exhaustively
within small bounds: invariants, step invariants, deadlock and recoverability
(a goal stays reachable through ordinary steps), each with a shortest
counterexample; witnesses guard against a vacuous model. Models, each checked
by its `tests/test_specs_<model>.py` (the agents VM's: `tests/specs_<model>.py`):
- `publication.py`: publication lifecycle and disposal;
- `doc_completion.py`: one walked document's points, marker and ledger record;
- `gap_import.py`: the gap release import and its patch ledger across
  crashes, reruns and operators;
- `agent_notes.py`: the agents VM advisor's notes from candidate to relay
  and acknowledgement (docs/agents-vm.md#advisor);
- `agent_start_queue.py`: the agents VM's paced start queue, duplicate
  detection and start's name refusals (docs/agents-vm.md#paced-starts);
- `agent_prune.py`: prune beside live workers, its removal steps across
  crashes and the start free-space guard (docs/agents-vm.md#retention-and-disk);
- `agent_supervise.py`: a worker's supervisor, the processes it adopts and
  who reaps them (docs/agents-vm.md#worker-time-limit);
- `tool_loop.py`: the tool-research loop's stop rule and endings (ADR-0017 D2),
  as an interpreter that lists every turn of a configuration.
The agents VM's real-code pins of the defects these models pin on main are
host-run, in `tests/agents_specs_pins_contracts.py`.

The unit lane does not collect the agents VM's four models:
`scripts/agent_models.py` runs them, with their conformance tests, when a change
reaches the tools they describe, `checker.py` or the models, and on every run
that is not a pull or merge request; otherwise it reports them as skipped.

Trace conformance (`conformance.py`, `completion_conformance.py`,
`gap_import_conformance.py` for the real gap import shell script; the agents VM's
models share `agents_conformance.py`, their projections live in their
`tests/specs_<model>_conformance.py`) records the
real code with a test-side recorder, projects the stored state after every
event onto the model and requires a model step for every change; its unit-lane
mutants (one real step skipped or moved) must fail on a named event. A step
that changes nothing stored (a read-only recheck, a guard, the lock) can be
skipped and still conform.

A model may instead list turns for its harness to play (`tool_loop.runs`,
`tool_loop_conformance.py`): every listed turn runs against the real code under
doubles and its projected outcome must equal the model's; a disagreement names
the turn and the fields that differ. The test pins how many turns each
configuration lists, and `tests/helpers_specs_adequacy.py` changes the model one
rule at a time: a change that alters no listed turn is a rule the check cannot
see, and is either given a turn that reaches it or pinned with its reason. A
site key is a `Config` field, so every configuration without it is the code
with the key unset.

Rules:
- `checker.py` and abstract models never import `rosetta`, `src`/`scripts`/non-spec
  `tests` modules, conformance harnesses, or dynamic-import helpers (`importlib`,
  `builtins`, `runpy`, `pkgutil`, `pydoc`, `sys.modules`, `__import__`, `exec`,
  `eval`, `compile`); `tests/test_specs_isolation.py` enforces this via AST.
- The model header maps each step to the functions it stands for and lists
  what the model cannot express.
- A Broken flag re-introduces one real defect, escaped to main or found in
  review, with the defect and its fix in words (`publication.BROKEN`), and
  must be caught by exactly the property named for it, plus any consequence
  it declares: a goal broken through a later guard the entry names, or a step
  invariant violated on the same edge.
  Never invent one; a guard mutation that is no past defect is a sensitivity
  probe in the test file.
- A violation the model finds on main is pinned as `Config.expected` with a
  description of the defect, never fixed in the model; fixing the code flips
  the test.
- Flags and expected violations carry no sources: issue, PR and commit
  references go in the PR body only.
- A change to a modelled machine updates its model, Broken flags and tests in
  the same PR.
- A model and code disagreement found by conformance is reported, not hidden
  by bending the model or the recorder; an environment move the code really
  makes (e.g. the safety snapshot of a direct `swap_alias_to`) is modelled
  behind a Config flag.
- Never make a model check or conformance pass by narrowing the projection,
  shrinking a configuration's bounds or alphabet, adding an expected violation
  or an adequacy exemption, or changing a double, unless that is the assigned
  change; if a turn cannot be made to agree, name the turn and say why.
  A Broken flag may take a smaller bound (`Broken.max_builds`) if its shortest
  trace stays the same step for step: the fixed model keeps its own bounds.
"""
