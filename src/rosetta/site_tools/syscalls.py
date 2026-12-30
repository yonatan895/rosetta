# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The filter of system calls around the code of a site's tool (ADR-0036): this process gives up all but the calls in ALLOWED.

From then on it can compute, take and give back its own memory, read and write what is already open, look at the clock and end. The
kernel refuses it any other call: no file, socket, signal or process, and no way back. No right is needed to set it, in a pod or on
the bastion. For x86-64 alone, since the numbers of the calls are those of one machine.

Standard library, Python 3.9."""

from __future__ import annotations

import ctypes
import os
import platform
import sys
from typing import Final

ALLOWED: Final = {
    "read": 0, "write": 1, "close": 3, "fstat": 5, "lseek": 8,  # of what is open: the runner opens one way in and one out
    "mmap": 9, "mprotect": 10, "munmap": 11, "brk": 12, "mremap": 25, "madvise": 28,
    "rt_sigaction": 13, "rt_sigprocmask": 14, "rt_sigreturn": 15, "sigaltstack": 131,  # what this process does with a signal it gets
    "sched_yield": 24, "futex": 202, "getpid": 39, "gettid": 186, "getrandom": 318,
    "nanosleep": 35, "clock_nanosleep": 230, "gettimeofday": 96, "clock_gettime": 228,
    "exit": 60, "exit_group": 231,
}
_X86_64: Final = 0xC000003E
_X32: Final = 0x40000000  # calls of the third table of numbers that this machine has
_KILL, _ALLOW, _EPERM = 0x80000000, 0x7FFF0000, 0x00050001
_LOAD, _EQUAL, _AT_LEAST, _RETURN = 0x20, 0x15, 0x35, 0x06
_SET_DUMPABLE, _SET_SECCOMP, _SET_NO_NEW_PRIVS, _FILTER = 4, 22, 38, 2


class NoFilter(Exception):
    """The filter does not hold here, so no code of a site may run."""


class _Step(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("yes", ctypes.c_ubyte), ("no", ctypes.c_ubyte), ("value", ctypes.c_uint32)]


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("steps", ctypes.POINTER(_Step))]


def _program() -> list[tuple[int, int, int, int]]:
    """For the kernel: which table of numbers a call comes from (another one ends the process), then its number."""
    steps = [(_LOAD, 0, 0, 4), (_EQUAL, 1, 0, _X86_64), (_RETURN, 0, 0, _KILL),
             (_LOAD, 0, 0, 0), (_AT_LEAST, 0, 1, _X32), (_RETURN, 0, 0, _KILL)]
    for number in ALLOWED.values():
        steps += [(_EQUAL, 0, 1, number), (_RETURN, 0, 0, _ALLOW)]
    return [*steps, (_RETURN, 0, 0, _EPERM)]


def _set() -> None:
    if not sys.platform.startswith("linux") or platform.machine() != "x86_64" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise NoFilter
    steps = _program()
    program = _Program(len(steps), (_Step * len(steps))(*(_Step(*one) for one in steps)))
    libc = ctypes.CDLL(None, use_errno=True)
    # Not dumpable: no other process of this user can look into this one or change it.
    for call in ((_SET_DUMPABLE, 0, 0, 0, 0), (_SET_NO_NEW_PRIVS, 1, 0, 0, 0), (_SET_SECCOMP, _FILTER, ctypes.byref(program), 0, 0)):
        if libc.prctl(*call) != 0:
            raise NoFilter


def _refused() -> bool:
    """Whether the kernel now refuses a file, a signal (0: none is sent) and a new process, tried and not assumed."""
    def fork() -> None:
        if os.fork() == 0:
            os._exit(0)
    for act in (lambda: os.open("/", os.O_RDONLY), lambda: os.kill(os.getpid(), 0), fork):
        try:
            act()
        except PermissionError:
            continue
        return False
    return True


def give_up() -> None:
    """Sets the filter, for good. Raises NoFilter where it cannot be set or does not hold."""
    _set()
    if not _refused():
        raise NoFilter
