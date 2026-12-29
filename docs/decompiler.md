# The decompiler: a program of z/OS as C

Contract of the service, its image and its profiles. Off by default. How a site turns it on, looks at it and changes its profile stands in [deploy.md](deploy.md#decompiler), what a chat shows in
[agent.md](agent.md#decompiler), why it is a pod of its own in [ADR-0034](adr/0034-decompiler.md).

| You want to | Go to |
|---|---|
| Call it | [One request](#one-request) |
| Know what a hostile program can do | [What holds a program in](#what-holds-a-program-in) |
| Build the image, take another add-on | [The image](#the-image) |
| Make the C better | [The workbench](#the-workbench) |
| Know whether a change needs a release | [What needs a new image](#what-needs-a-new-image) |

One pod with Ghidra without a window, our add-on for z/Architecture and a checker. It gets a program as octets and gives C, function by function, with a verdict for each. The program never runs; the checker works the machine
code and the C out beside each other, with the same inputs.

| Verdict | What it says |
|---|---|
| `agrees` | the same calls, storage and result for every input that was tried, and each line of the C was reached |
| `partly` | the same, but not every line was reached |
| `differs` | the C says something else than the machine code; `why` and `line` say what and where |
| `not_checked` | `why` says the reason; the C may be right or wrong |

A verdict comes from inputs that were tried and is no proof. `marks` are the places where the add-on itself is not sure. The add-on is made for C of the z/OS compilers. It has no names of C++ classes, and PL/I, COBOL and
assembler are told better by [the program reader](adr/0030-program-reader.md). The service cannot tell in which language a program was written, so whoever asks has to know.

<a id="one-request"></a>
## One request

`POST /v1/c`, the program as body (a load module or a program object, at most 8 MiB, with `Content-Length`), `Authorization: Bearer`.

| In the query | |
|---|---|
| `function`, or `offset` | the function wanted: its name, or a byte in it, hexadecimal, from the start of the program. With neither, the list alone |
| `section` | `offset` counts from the start of this section |
| `entry`, `amode` | of a load module, from its directory entry: hexadecimal; 24, 31, 64 or `any`. Without a mode, `mode_assumed` is true. A program object says both itself |
| `wait` | seconds, 0 to 60, that the answer may take; 0 without it |

**200:** `language`, `compiler`, `mode_assumed`, `functions_total`, `functions` (`name`, `section`, `offset`, `length`, `verdict`, `why`, `line`, `marks` as a number), `function` (the same with `marks` as texts, and
`text`), `checked`, `truncated`, `state`, `engine`, `profile`. `line` counts from 1 in `text`, and is -1 for none. While `state` is `running`, more verdicts come; the same request gets them.
**202:** `state`, `phase` and `seconds`: it is at work; send the same again.

| Code | Status | |
|---|---|---|
| `not_c`, `damaged` | 422 | no function was found; no program that can be read, or one on which Ghidra fails |
| `too_large` | 413 | over 8 MiB, or more storage than one program may take |
| `timeout` | 504 | no text of this function within the limits |
| `busy` | 503 | another program is at work, for longer than `wait` |
| `not_found` | 404 | no such function, or no function at this offset |

The function wanted is worked out and checked first, then all others. One program at a time: a second one waits, but not for functions that nobody asked for. `GET /healthz` and `GET /readyz` need no token; `/readyz` names
engine and profile.

<a id="what-holds-a-program-in"></a>
## What holds a program in

Nobody vouches for a program. It gets a Java process of its own, started before it comes, and shares it with no other. Afterwards every other process in the pod is ended, also a shell from `oc exec`, and its folder is gone.

- **Time:** each function and the whole program have a limit, in the profile. A program over it still gives the function that was asked for, if that one can be had.
- **Storage:** taken from the pod's limit. Java has a fixed share. When one function lets the decompiler grow beyond the rest, that decompiler is ended and the function has no text.
- **Disk:** 768 MiB, 512 MiB in one file.
- **Results** stay in the server's storage, under the digest of the bytes: at most 32, 48 MiB, one hour.
- **The log** holds sizes, times, codes, and the first digits of digests. No name, no text.

Measured on 2 CPUs and 3 GiB until the function and its verdict were there: 37 KB 7 s, 193 KB 14 s, 455 KB 14 s, 406 KB with 388 functions 23 s, at most 1.2 GB. A few very large functions, of 60 KB and more, cost minutes.

<a id="the-image"></a>
## The image

`images/decompiler/`: `pins.txt` names Ghidra and the Java runtime as their makers publish them; `addon/` and `checker/` are ours, each from one commit; `engine/` drives them; `own/` holds programs of ours for the
regression. Build it on the connected host only, from the root of the repository, without a network:

```bash
python3 images/decompiler/build.py fetch FOLDER
docker build --network none -f images/decompiler/Containerfile --build-context archives=FOLDER -t rosetta-decompiler .
DECOMPILER_IMAGE=rosetta-decompiler python -m pytest tests/decompiler_image_contracts.py
```

The build ends with the regression and makes the image's own profile from it; the tests of the image take two minutes. Another commit of the add-on: `python3 images/decompiler/take.py REPOSITORY COMMIT`, then
`python3 images/decompiler/build.py engine`, then the build.

**The engine** is the digest of all that decides about a text, a verdict or a seal; it stands in `src/rosetta/decompiler/ENGINE`. A profile is made for one engine.

<a id="the-workbench"></a>
## The workbench

Where the C is made better: the same image, a folder, no network. A **profile** is one file with everything that may be tuned. The service takes it as it is and nothing else.

```bash
docker run --rm --network none --user "$(id -u):0" -v "$PWD:/work" -w /work rosetta-decompiler python3 -m rosetta.decompiler.workbench new trial
```

The other commands are called the same way. Each prints one screen and ends with 0, with 1 when something was lost or refused, or with 2 when it could not work.

| Command | |
|---|---|
| `new FOLDER [PROFILE]` | a folder with the texts of the image's profile, or of this one |
| `build FOLDER` | compiles, in about 6 s; an error names file and line |
| `check FOLDER PROGRAM...` | runs programs and says of each function what the checker found; the texts stand in `FOLDER/out` |
| `regress FOLDER` | the engine's programs and those in `FOLDER/programs`, in about a minute |
| `compare FOLDER` | function by function against the profile before: lost, wrong without a mark, better |
| `undo FOLDER` | back to the build before the last |
| `seal FOLDER VERSION` | writes `decompiler-profile-VERSION.json` and prints its digest |

| What is wrong | Where to change it in `FOLDER` |
|---|---|
| parameters or result of a function of a library | `data/site/functions.txt`, one line `name:letters` |
| an instruction | `data/site/instructions.sinc`, one constructor; it replaces the add-on's with the same operation code |
| registers of a calling convention | `data/languages/*.cspec` |
| limits, options of the analysis and of the decompiler | `settings.json`: `limits`, `analysis`, `decompiler` |

1. Lay a program that shows the fault into `FOLDER/programs`, so that the regression keeps it. A load module needs its directory entry before it, behind the 12 octets `ZOSPDS21`, 0001 and its length; without
   that its start and its mode are assumed.
2. `check` it, and read the C and the reason. Change one thing. `build`, `check`, `compare`.
3. Go on only when something is better and nothing is lost. Else `undo`.

**The seal** is refused when a function that was right is not any more, also from `agrees` to `partly`, or when one is wrong without a mark that was not so before. Checker, regression and seal belong to the engine, so no change
in the folder can loosen them. The seal is a record, not a signature: at a site the digest that the operator names decides.

**After a release with another engine** a profile is refused. `new FOLDER OLD` takes the site's own files over, and each other text that the add-on has not changed since, and names the rest. Then `seal` again.

**A profile holds** texts of the add-on that differ, settings, digests and numbers: no program and no name of one. The names in `data/site` are yours; look at them before the file leaves the site.

<a id="what-needs-a-new-image"></a>
## What needs a new image

Java code of the add-on (reading of programs, following of calls, types and results), the checker, Ghidra, Java, the regression programs. That is a new release, and each profile is sealed again. Much is decided in that code; it is
left out of a profile because a person can read a profile before it is used, and cannot read a program of that size.
