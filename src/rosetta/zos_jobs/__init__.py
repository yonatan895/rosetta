"""Jobs on a test z/OS system: assemble a source, disassemble a module (ADR-0027, proposed).

It writes and submits, so it stays apart from the read-only bridge (`rosetta.mcp`), which loads it only in a connector whose system
has a jobs block, for the route of its own in `endpoint.py`.
"""
