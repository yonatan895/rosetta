"""The python3 that the shell suites put before the system's, without its start.

One stage script starts python3 up to fifty times, at 25 to 90 ms each: most of the time of its tests. The
`python3` of python_directory() hands its arguments, environment, directory and open files to one waiting
interpreter instead: the python3 of the system's own path, started once in a test process. It forks for each
start and runs the program in the fork, from the program's own bytes and beside its own modules (the waiting
interpreter holds the standard library and yaml, nothing of a tree), with its output and its exit code. The
`python3` that the script started stays the process that a stop reaches; when it ends, the kernel ends the fork.

The real interpreter runs wherever a served start could hide something:
- the first start of each program with each first argument, so every program also starts as it does at a site;
- a program without -I whose folder holds a name that the waiting interpreter has loaded (a planted json.py
  must run), or whose environment steers Python;
- a program that handles signals or replaces its own process, one read from stdin, any other form of a start;
- everywhere without a C compiler, and with SERVED_PYTHON=0 in the environment of the tests."""

from __future__ import annotations

import atexit
import functools
import os
import shutil
import subprocess
import sys
import tempfile

CLIENT = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#define MOST 32
extern char **environ;

static void real(char **argv) {
    argv[0] = PYTHON;
    execv(PYTHON, argv);
    _exit(127);
}

static int all(int to, const char *data, size_t size) {
    while (size) {
        ssize_t sent = send(to, data, size, MSG_NOSIGNAL);
        if (sent < 0 && errno == EINTR) continue;
        if (sent <= 0) return -1;
        data += sent;
        size -= sent;
    }
    return 0;
}

int main(int argc, char **argv) {
    /* Its directory, then every file it was given: 0, 1, 2 and what the shell opened beside them. */
    int files[MOST], numbers[MOST], count = 1, envc = 0;
    if ((files[0] = open(".", O_PATH | O_DIRECTORY | O_CLOEXEC)) < 0) real(argv);
    for (int fd = 0; fd < 256; fd++) {
        int flags = fcntl(fd, F_GETFD);
        if (flags < 0 && fd < 3) real(argv);
        if (flags < 0 || flags & FD_CLOEXEC) continue;
        if (count == MOST) real(argv);
        files[count] = fd;
        numbers[count++] = fd;
    }
    while (environ[envc]) envc++;
    mode_t mask = umask(0);
    umask(mask);
    char head[64 + 12 * MOST];
    int used = snprintf(head, sizeof head, "%d %d %d %d", argc, (int)getpid(), (int)getppid(), (int)mask);
    for (int i = 1; i < count; i++) used += snprintf(head + used, sizeof head - used, " %d", numbers[i]);
    size_t size = used + 1;
    for (int i = 0; i < argc; i++) size += strlen(argv[i]) + 1;
    for (int i = 0; i < envc; i++) size += strlen(environ[i]) + 1;
    char *body = malloc(size), *at = body;
    if (!body) real(argv);
    at = stpcpy(at, head) + 1;
    for (int i = 0; i < argc; i++) at = stpcpy(at, argv[i]) + 1;
    for (int i = 0; i < envc; i++) at = stpcpy(at, environ[i]) + 1;

    int server = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct sockaddr_un place = {.sun_family = AF_UNIX};
    memcpy(place.sun_path + 1, ADDRESS, sizeof ADDRESS - 1);
    socklen_t length = offsetof(struct sockaddr_un, sun_path) + sizeof ADDRESS;
    if (server < 0 || connect(server, (struct sockaddr *)&place, length)) real(argv);
    union { struct cmsghdr align; char room[CMSG_SPACE(sizeof files)]; } control = {0};
    unsigned total = size;
    struct iovec part = {&total, sizeof total};
    struct msghdr message = {.msg_iov = &part, .msg_iovlen = 1, .msg_control = control.room,
                             .msg_controllen = CMSG_SPACE(count * sizeof(int))};
    struct cmsghdr *sent = CMSG_FIRSTHDR(&message);
    sent->cmsg_level = SOL_SOCKET;
    sent->cmsg_type = SCM_RIGHTS;
    sent->cmsg_len = CMSG_LEN(count * sizeof(int));
    memcpy(CMSG_DATA(sent), files, count * sizeof(int));
    if (sendmsg(server, &message, MSG_NOSIGNAL) != sizeof total || all(server, body, size)) real(argv);
    unsigned char answer[2];
    ssize_t got;
    while ((got = recv(server, answer, sizeof answer, MSG_WAITALL)) < 0 && errno == EINTR);
    if (got == 1) real(argv);
    if (got == 2) return answer[1];
    fputs("the served python3 ended without an exit code\n", stderr);
    return 255;
}
"""

# What the operator's scripts and the stand-in clients import, loaded once before the first fork.
MODULES = """argparse base64 collections.abc contextlib copy csv dataclasses datetime decimal difflib email.message enum errno
fnmatch functools glob gzip hashlib hmac http.client importlib.util io ipaddress itertools json logging math pathlib random re
select shlex shutil socket ssl stat string struct subprocess tarfile tempfile textwrap threading time traceback typing
urllib.error urllib.parse urllib.request uuid yaml zipfile"""


@functools.cache
def python_directory() -> str | None:
    """A folder with the served `python3`, for the front of a script's PATH; None where it is not made."""
    python, compiler = shutil.which("python3", path="/usr/bin:/bin") or shutil.which("python3"), shutil.which("cc")
    if python is None or compiler is None or os.environ.get("SERVED_PYTHON") == "0":
        return None
    folder = tempfile.TemporaryDirectory()
    address = f"tests-python3-{os.getpid()}-{os.urandom(12).hex()}"
    programs, client = os.path.join(folder.name, "programs"), os.path.join(folder.name, "bin", "python3")
    for directory in (programs, os.path.dirname(client)):
        os.mkdir(directory)
    server = subprocess.Popen([python, "-I", os.path.abspath(__file__), address, programs], env={"PATH": os.defpath},
                              cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def end() -> None:
        server.communicate(timeout=30)
        folder.cleanup()

    atexit.register(end)
    subprocess.run([compiler, "-O1", "-x", "c", "-", "-o", client, f'-DPYTHON="{python}"', f'-DADDRESS="{address}"'],
                   input=CLIENT.encode(), check=True, capture_output=True)
    assert server.stdout is not None and server.stdout.readline() == b"ready\n", "the waiting python3 did not start"
    return os.path.dirname(client)


# ---- the waiting interpreter: this file as a program of the system's python3 ----


def _serve(address: str, programs: str) -> None:
    import contextlib
    import gc
    import importlib
    import select
    import signal
    import socket

    for name in MODULES.split():
        with contextlib.suppress(ImportError):  # yaml, where the system's python3 has none
            importlib.import_module(name)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind("\0" + address)
    listener.listen(128)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    os.write(1, b"ready\n")
    gc.collect()
    gc.freeze()
    while 0 not in select.select([listener, 0], [], [])[0]:  # its stdin closes when the test process ends
        connection = listener.accept()[0]
        if os.fork() == 0:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            listener.close()
            try:
                _answer(connection, programs)
            finally:
                os._exit(1)
        connection.close()


def _answer(connection, programs: str) -> None:
    import array
    import fcntl
    import select
    import signal
    import socket
    import struct

    if struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
        return
    head, extra, _, _ = connection.recvmsg(4, socket.CMSG_SPACE(32 * 4))
    left, parts, given = struct.unpack("I", head)[0], [], array.array("i")
    for _, _, data in extra:
        given.frombytes(data)
    while left:
        part = connection.recv(min(left, 1 << 20))
        if not part:
            return
        parts.append(part)
        left -= len(part)
    # Its files get the numbers that they had there; everything else that is open here goes.
    line = fcntl.fcntl(connection.detach(), fcntl.F_DUPFD_CLOEXEC, 300)
    high = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 300) for fd in given]
    os.closerange(0, 300)
    fields = b"".join(parts).split(b"\0")
    argc, pid, ppid, umask, *numbers = map(int, fields[0].split())
    os.fchdir(high[0])
    os.close(high[0])
    for number, fd in zip(numbers, high[1:], strict=True):
        os.dup2(fd, number)
        os.close(fd)
    os.umask(umask)
    argv = [os.fsdecode(field) for field in fields[1:1 + argc]]
    env = dict(field.split(b"=", 1) for field in fields[1 + argc:-1] if b"=" in field)
    leave = os._exit

    def say(answer: bytes) -> None:
        os.closerange(0, 300)
        socket.socket(fileno=line).send(answer, socket.MSG_NOSIGNAL)
        leave(0)

    program = _program(argv, env, programs)
    if program is None:
        say(b"R")
    # From here on the kernel kills this process as soon as the python3 that the script started is gone.
    fcntl.fcntl(line, fcntl.F_SETOWN, os.getpid())
    fcntl.fcntl(line, 10, signal.SIGKILL)  # F_SETSIG
    fcntl.fcntl(line, fcntl.F_SETFL, fcntl.fcntl(line, fcntl.F_GETFL) | os.O_ASYNC)
    if select.select([line], [], [], 0)[0]:
        leave(0)
    os._exit = lambda status: say(b"X" + bytes([status & 255]))
    os.getpid, os.getppid = (lambda: pid), (lambda: ppid)
    os.environ.clear()
    os.environb.update(env)
    os._exit(_run(argv, program, env, programs))


def _program(argv: list[str], env: dict[bytes, bytes], programs: str):
    """(isolated, without bytecode, path or None for -c, source, arguments); None when the real one has to run it."""
    import hashlib

    options, rest = "", argv[1:]
    while rest and rest[0] in ("-I", "-B", "-IB", "-BI"):
        options, rest = options + rest[0][1:], rest[1:]
    if not rest or (rest[0].startswith("-") and rest[0] != "-c") or rest == ["-c"]:
        return None
    if rest[0] == "-c":
        path, source, arguments = None, os.fsencode(rest[1]), ["-c", *rest[2:]]
    else:
        path, arguments = rest[0], rest
        try:
            with open(path, "rb") as handle:
                source = handle.read()
        except OSError:
            return None
    if any(word in source for word in (b"signal.signal(", b"os.exec", b"os.fork(")):
        return None
    locale = _locale(env)
    if locale not in (b"C", b"POSIX") and not locale.lower().endswith((b"utf-8", b"utf8")):
        return None
    if "I" not in options:
        folder = (os.path.dirname(path) if path else "") or "."
        user = os.path.join(os.fsdecode(env.get(b"HOME", b"")), ".local/lib", f"python3.{sys.version_info.minor}")
        loaded, beside = {name.partition(".")[0] for name in sys.modules}, os.listdir(folder)
        if any(name.startswith(b"PYTHON") for name in env) or os.path.isdir(user) or loaded & {name.partition(".")[0] for name in beside}:
            return None
    key = hashlib.sha256(b"\0".join([source, options.encode(), os.fsencode([*arguments, ""][1])])).hexdigest()
    try:
        os.close(os.open(os.path.join(programs, key), os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return "I" in options, "B" in options, path, source, arguments
    return None  # its first start


def _locale(env: dict[bytes, bytes]) -> bytes:
    return env.get(b"LC_ALL") or env.get(b"LC_CTYPE") or env.get(b"LANG") or b"C"


def _compiled(source: bytes, path: str, programs: str):
    """The code of these bytes, compiled once for all copies of them."""
    import _imp
    import hashlib
    import marshal

    kept = os.path.join(programs, hashlib.sha256(source).hexdigest() + ".code")
    try:
        with open(kept, "rb") as handle:
            code = marshal.loads(handle.read())
    except FileNotFoundError:
        code = compile(source, path, "exec", dont_inherit=True)
        fresh = f"{kept}.{os.urandom(6).hex()}"
        with open(fresh, "wb") as handle:
            handle.write(marshal.dumps(code))
        os.replace(fresh, kept)
    _imp._fix_co_filename(code, path)
    return code


def _run(argv: list[str], program: tuple, env: dict[bytes, bytes], programs: str) -> int:
    """Runs the program here as the interpreter runs one, from its streams to its last flush; its exit code."""
    import atexit as exits
    import builtins
    import gc
    import io
    import threading
    import types
    from importlib.machinery import SourceFileLoader

    isolated, without_bytecode, path, source, arguments = program
    locale = _locale(env)
    if locale in (b"C", b"POSIX") and b"LC_ALL" not in env:
        os.environ["LC_CTYPE"] = "C.UTF-8"
    errors = "surrogateescape" if locale in (b"C", b"POSIX", b"C.UTF-8", b"C.utf8", b"UTF-8") else "strict"
    for fd, name, mode in ((0, "stdin", "r"), (1, "stdout", "w"), (2, "stderr", "w")):
        stream = io.TextIOWrapper(open(fd, mode + "b", closefd=False),  # noqa: SIM115 - the program's own stream
                                  "utf-8", "backslashreplace" if fd == 2 else errors, newline="\n",
                                  line_buffering=fd == 2 or os.isatty(fd))
        setattr(sys, name, stream)
        setattr(sys, f"__{name}__", stream)
    library, usual = os.path.dirname(os.__file__), SourceFileLoader.get_code

    def get_code(self, fullname):
        module = self.get_filename(fullname)
        if module.startswith(library) or not sys.dont_write_bytecode:
            return usual(self, fullname)
        return _compiled(self.get_data(module), module, programs)

    SourceFileLoader.get_code = get_code
    sys.dont_write_bytecode, sys.argv, sys.orig_argv = without_bytecode, arguments, argv
    if not isolated:
        sys.path.insert(0, os.path.dirname(os.path.realpath(path)) if path else "")
    main, own = types.ModuleType("__main__"), sys.modules["__main__"]
    sys.modules["__main__"] = main
    main.__dict__["__builtins__"] = builtins
    if path:
        main.__dict__.update(__file__=os.path.join(os.getcwd(), path), __cached__=None)
    status = 0
    try:
        exec(_compiled(source, main.__dict__.get("__file__", "<string>"), programs), main.__dict__)  # noqa: S102
    except SystemExit as stop:
        status = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
        if stop.code is not None and not isinstance(stop.code, int):
            print(stop.code, file=sys.stderr)
    except BaseException as error:  # noqa: BLE001 - what ends an interpreter with a traceback
        error.__traceback__ = error.__traceback__ and error.__traceback__.tb_next  # without the exec above
        sys.excepthook(type(error), error, error.__traceback__)
        status = 1
    threading._shutdown()
    exits._run_exitfuncs()
    main.__dict__.clear()  # closes, and so writes out, the files that it left open
    gc.collect()
    del own
    for stream, lost in ((sys.stdout, 120), (sys.stderr, status)):
        try:
            stream.flush()
        except OSError as error:
            status = lost
            os.write(2, f"Exception ignored while flushing {stream.name}:\n{type(error).__name__}: {error}\n".encode())
    return status


if __name__ == "__main__":
    _serve(sys.argv[1], sys.argv[2])
