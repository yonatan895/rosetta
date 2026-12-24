"""Jobs on a test z/OS system: assemble a source, disassemble a module (ADR-0027, proposed).

A library that no service, chart, tool or setting uses yet. It writes and submits, so it stays apart from the
read-only bridge (`rosetta.mcp`), which never imports it.
"""
