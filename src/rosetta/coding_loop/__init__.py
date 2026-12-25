"""Write, run and correct a program on a test z/OS system until it passes tests that a person agreed to (ADR-0028, proposed).

The job service of a system runs it (`service.py`), where its `jobs` block has `programs`; elsewhere nothing imports it. It submits through
the job library (`rosetta.zos_jobs`) and asks a model through a function that it is given (`gateway.py`).
"""
