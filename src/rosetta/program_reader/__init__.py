"""Compiled programs as text for a model (ADR-0030): what a program is, any part of it, and the place where it failed.

Everything is read from the bytes of the program and nothing of it ever runs. The bytes come from outside, so they
are read in a process of its own (`child`), and only text leaves it. The package uses nothing but the standard library.

load_module     the records of a load module, and what they say of its sections, names and address constants
program_object  the same from a program object, which a PDSE holds
instructions    one machine instruction from its bytes, by the table in instruction_table, corrected by instruction_facts
flow            which bytes are instructions, and what the registers hold there
cobol           what a program of IBM's COBOL compilers before version 5 says of itself
enterprise_cobol  such a program told as COBOL, from COBOL/370 to Enterprise COBOL 4
text            the overview, a part and a place, in words
"""
