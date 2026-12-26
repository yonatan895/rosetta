# ADR-0032: IPCS reads a dump in a job, on the user's order

- **Status:** proposed (2026-12-26). The maintainer asked for the job, switched off by default. Its texts, the list of reports and the limits await them.
  Built and off: without `dumps` in a `jobs` block no order for a dump exists, and every rendered object, prompt and answer is as before.
  **No real z/OS system has run it.** The forms of the reports come from the books of z/OS 2.2 and 3.2.
- **Context:** A program that ended abnormally leaves its best evidence in a dump. A dump from `SYSMDUMP`, an SVC dump and a transaction dump are
  binary, and only IPCS reads them. The [jobs on a test system](0027-jobs-on-a-test-system.md) already submit fixed templates and read what they left.
- **Decision:** A third job beside assembly and disassembly. A user names a dump and a system; a fixed batch job starts IPCS, which makes reports
  from a fixed list; code tells what they say. All decisions of ADR-0027 hold for it. Those below are its own.

## Decisions

1. **Nobody writes an IPCS command.** An order holds the name of a data set, one word of a list and, for three of the words, an address, an address
   space and a length. Each is checked by its form, and the template takes only lines that this code can make. IPCS can call TSO commands and
   programs, so a free command would be a free job.
2. **The security product decides which dumps may be read,** by the z/OS user of the entry. There is no list and no refusal of ours by name.
   So whoever may order jobs there can read the storage in every dump that this user may read. That is why jobs alone do not switch it on.
3. **The dump stands in no DD statement.** A data set that is missing or closed to the user would end the job before IPCS could say so. IPCS
   allocates it, and its message comes back.
4. **The first look shows no storage.** It has the abend and reason code, module, CSECT, PSW, registers, address space and the traceback of Language Environment.
   Lines with storage in these reports are left out of the answer and of the listing. Storage comes only with a section that names it, up to 256 bytes at an address,
   and the answer says that it can hold data of customers. The screening for passwords applies to all of it.
   - What is left out follows from the job, also after dumps are switched off; a job of a kind that is not known is screened as one that read a dump.
   - *The limit:* with results in data sets the whole listing lies
   under the prefix, where the reading groups of the entry can read it, as they can the results of the other jobs.
5. **A report counts only behind a mark with the job's id.** The program that failed chose what stands in its dump, but it cannot know the id of a later job.
   A report without its known heading is told as missing, with the message of IPCS where there is one. A value that no report states is not told, and a cause only where the job shows it.
   The distance from an entry point is called an offset only on the condition that the address lies in that module.
6. **The level is told, not judged.** IPCS should be of the level of the system that wrote the dump. Where IPCS says that the levels differ, the answer says it
   first and shows the reports all the same. `miglib` and `parmlib` give IPCS the libraries of the other level.
7. **One dump directory for each prefix,** made at the start of a job and deleted at its end and before the next. A second job waits for the first, because both
   name one data set for as long as the directory exists. *The price:* it holds an initiator while it waits, and each section reads the dump anew.
8. **A model starts no such job.** Goals and tool research have no way to it. The next question in the chat can be about the answer, as with the other jobs.

## Rejected

- **A directory kept for each dump,** so that a second section is quicker: it would have to be found, aged and deleted, and would hold storage for a day.
- **The disassembler or a parser of our own on the dump:** the layout of system control blocks changes with each release, and IPCS knows it.
- **`IP ANALYZE` and free verbs for experts:** they can use IPCS itself.
- **An existing setting instead of `dumps`:** `enabled` of the jobs would let everybody with an assembly read storage of programs, without a word to the operator.

## What a real system must show

1. The job ends, and IPCS runs in batch for a user without a TSO session.
2. A `SYSMDUMP` has the data of the error in `STATUS FAILDATA`. If not, the completion code and the PSW come from the task's control blocks alone.
3. The headings and columns are as the books show them, above all those of the traceback and of the messages about levels.
4. 5 minutes of processor time, 128 MB and 10 cylinders with extensions are enough for a large dump.

The [hand test](../deploy.md#zos-dumps) looks at the first three.
