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
| `agrees` | the same calls, storage and result for each input with which both came to an end, and at least nine of ten lines of the C were reached |
| `partly` | the same, but fewer lines were reached |
| `differs` | the C says something else than the machine code; `why` and `line` say what and where |
| `not_checked` | `why` says the reason; the C may be right or wrong |

A verdict comes from inputs that were tried and is no proof: `inputs` is their number, `lines` how many lines of the C they reached, and of how many. `marks` are the places where the add-on itself is not sure.

**A known fault,** rare and without a mark: where a loop or a `switch` is the last thing in a `case` of another `switch`, a `break` in the C can stand for leaving both. The verdict is `differs` only if an input reaches it. Check
a `break` in front of a `case` against the assembler listing.

The add-on is made for C of the z/OS compilers. Of C++ it has the names of the methods, and of a class no more than that. PL/I, COBOL and assembler are told better by [the program reader](adr/0030-program-reader.md). The service
cannot tell in which language a program was written, so whoever asks has to know.

<a id="one-request"></a>
## One request

`POST /v1/c`, the program as body (a load module or a program object, at most 8 MiB, with `Content-Length`), `Authorization: Bearer`.

| In the query | |
|---|---|
| `function`, or `offset` | the function wanted: its name, or a byte in it, hexadecimal, from the start of the program. With neither, the list alone. Of several with one name comes the first, and `same_name` counts them |
| `from` | only with a function: the character of its C, hexadecimal, from which on `text` is given |
| `section` | only with `offset`, which then counts from the start of this section |
| `entry`, `amode` | of a load module, from its directory entry: hexadecimal; 24, 31, 64 or `any`. Without a mode 31 is assumed, and `mode_assumed` is true: with a wrong one C and verdict can both be wrong. Without an entry its start is assumed. A program object says both itself |
| `wait` | seconds, 0 to 60, that the answer may take; 0 without it |

**200:** `language`, `compiler`, `base`, `mode_assumed`, `functions_total`, `functions` (`name`, `section`, `offset`, `length`, `verdict`, `why`, `line`, `inputs`, `lines`, `marks` as a number), `function` (the same with `marks`
as texts, `marks_total`, `same_name`, `text`, `from` and `chars`, the length of all its C), `checked` (how many have one of the first three verdicts), `gaps`, `truncated`, `state`, `engine`, `profile`. While `state` is `running`, more verdicts come; the same request gets them.

- **Places:** `offset` counts from the start of the program, `length` from there to the end of the last instruction, constants between included. Addresses in `text`, `marks` and made-up names (`FUN_2a3001ac`) count from `base`,
  `line` from 1 in `text`; it is -1 for none.
- **The list** has what the analysis found: by names, by marks of the compiler, by calls. Code to which none of these leads is not in it, nor is a routine of the runtime system (`CEE…`, `CELQ…`, `EDC…`, `IGZ…`).
- **Names** are those of the compiler's marks, and of a load module or a program object of format 3 or 4 also the binder's. Of format 1 the engine has none of the binder's and of format 2 the entry's alone: a function there has a
  made-up name, and a call in the C leads to an address. The program reader knows the names; ask by `offset`.
- **All the C:** one request for each function of the list, by `offset`. Once `state` is not `running` each comes at once. The connector does so for the [complete text](agent.md#complete-text), part by part.
- **No C:** `why` begins with `no text: ` for a function of which the decompiler gave none. Whoever asks for it gets `damaged`, `too_large` or `timeout`.
- **`truncated`:** the list was cut (2,000 functions), or more of the text stands behind the 400,000 characters of one answer; `from` gives it, or `gaps` says that functions can be missing.
- **`gaps`:** what could not be had of the program, empty when nothing is missing. A function at such a place, or one that refers to it, has a mark.

| In `gaps` | Functions can be missing | |
|---|---|---|
| `time` | yes | the analysis reached its limit |
| `broken_off` | yes | a pass of the analysis failed and broke off |
| `overlay` | yes | a section at the place of another one was left out |
| `section` | yes | a section was left out |
| `text` | yes | code or data of no section was left out |
| `relocation` | yes | an address in the program was not understood, so one in the C can be wrong too |
| `marks` | no | not all marks were written: a doubtful place can be without one |

**202:** `state`, `phase` and `seconds`: it is at work; send the same again.

| Code | Status | |
|---|---|---|
| `not_c` | 422 | the whole program was looked at, and no function was found |
| `damaged` | 422 | no program that can be read, or one that is not whole or has no text, or Ghidra fails on it or on the function wanted |
| `too_large` | 413 | over 8 MiB, or the program or the function wanted needs more storage than it may take |
| `timeout` | 504 | no text of the function wanted within the limits, or the analysis reached its own before it found one |
| `busy` | 503 | another program is at work, for longer than `wait` |
| `not_found` | 404 | the whole program was looked at, and the list has no such function, or none at this offset |

The function wanted is worked out and checked first, then all others. One program at a time: a second one waits, but not for functions that nobody asked for. `GET /healthz` and `GET /readyz` need no token; `/healthz`
says 503 when the pod has to be started anew, `/readyz` names engine and profile.

<a id="what-holds-a-program-in"></a>
## What holds a program in

Nobody vouches for a program. It gets a Java process of its own, started before it comes, and shares it with no other. Afterwards every other process in the pod is ended, also a shell from `oc exec`, and its folder is gone.

- **Time:** each function, each pass of the analysis over one, and the whole program have a limit, in the profile. A program over it still gives the function that was asked for, if that one can be had.
- **Storage:** taken from the pod's limit. Java has a fixed share. When one function lets the decompiler grow beyond the rest, that decompiler is ended and the function has no text.
- **Disk:** 768 MiB, 512 MiB in one file.
- **Results** stay in the server's storage, under the digest of the bytes: at most 32, 48 MiB, one hour.
- **The log** holds sizes, times, codes, and the first digits of digests. No name, no text.

Measured on 2 CPUs and 3 GiB until the function and its verdict were there: 37 KB 3 s, 193 KB 15 s, 455 KB 16 s, 406 KB with 388 functions 28 s; until all functions were done 7, 22, 55 and 74 s, with at most 1.1 GB. A few very
large functions, of 60 KB and more, cost minutes: 520 KB with three of them 4.5 minutes and 2.3 GB.

<a id="the-image"></a>
## The image

`images/decompiler/`: `pins.txt` names Ghidra and the Java runtime as their makers publish them; `addon/` and `checker/` are ours, each from one commit; `engine/` drives them; `own/` holds programs of ours for the
regression; `NOTICE` says whose parts are in the image, under which licence, and where their sources are. Build it on the connected host only, from the root of the repository, without a network:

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
| `build FOLDER` | compiles, in about 6 s; an error names file and line, and each line of the tables of functions that was not understood |
| `check FOLDER PROGRAM...` | runs programs and says of each function what the checker found; the texts stand in `FOLDER/out` |
| `regress FOLDER` | the engine's programs and those in `FOLDER/programs`, in about a minute |
| `compare FOLDER` | function by function against the profile before: lost, different without a mark, no longer found, better |
| `undo FOLDER` | back to the build before the last |
| `seal FOLDER VERSION` | writes `decompiler-profile-VERSION.json` and prints its digest |

| What is wrong | Where to change it in `FOLDER` |
|---|---|
| parameters or result of a function of a library | `data/site/functions.txt`, one line `name:letters`; the head of `data/names/functions.txt` explains the letters |
| an instruction | `data/site/instructions.sinc`, one constructor; it replaces the add-on's with the same operation code |
| registers of a calling convention | `data/languages/*.cspec` |
| limits, options of the analysis and of the decompiler | `settings.json`: `limits`, `analysis` (Ghidra's names of its options), `decompiler`; names, ranges and defaults stand in `LIMITS` and `DECOMPILER` of `src/rosetta/decompiler/profile.py` |

1. Lay a program that shows the fault into `FOLDER/programs`, so that the regression keeps it. A load module needs its directory entry before it, behind the 12 octets `ZOSPDS21`, 0001 and its length; without
   that its start and its mode are assumed. A copy of a program object can leave out its empty pages: such a file is `damaged` here, while Rosetta puts the pages back before it asks the service.
2. `check` it, and read the C and the reason. Change one thing. `build`, `check`, `compare`.
3. Go on only when something is better and nothing is lost. Else `undo`.

**The seal** is refused when a function without a difference has one now or is not checked any more, also from `agrees` to `partly`, or when one differs without a mark that did not so before. A regression that did not work out
every program whole is none and is not kept. Checker, regression and seal belong to the engine, so no change in the folder can loosen them. The seal is a record, not a signature: at a site the digest that the operator names decides.

**After a release with another engine** a profile is refused. `new FOLDER OLD` takes the site's own files over, and each other text that the add-on has not changed since, and names the rest. Then `seal` again.

**A profile holds** texts of the add-on that differ, settings, digests and numbers: no program and no name of one. The names in `data/site` are yours; look at them before the file leaves the site.

<a id="what-needs-a-new-image"></a>
## What needs a new image

Java code of the add-on (reading of programs, following of calls, types and results), the checker, Ghidra, Java, the regression programs. That is a new release, and each profile is sealed again. Much is decided in that code; it is
left out of a profile because a person can read a profile before it is used, and cannot read a program of that size.
