# ADR-0034: C of a program comes from a decompiler in a pod of its own

- **Status:** proposed 2026-12-29, built and off. The maintainer ordered the service that day ("I want it for this release") and how it is tuned: "it also has to be tunable for the agents
  working on it (Strict when deployed, for rosetta, tunable before deployment in order to test optimize)". The texts for the model and the limits are proposed. It adds a form to
  `zos_program_text` and amends [ADR-0030](0030-program-reader.md), after which a program left the connector for nowhere. **No real z/OS system has sent it a program;** public and own programs were used.
- **Context:** The program reader tells assembler and COBOL in their own words, but of a C program only instructions. The source is often not at hand.
- **Decision:** Ghidra, with our repaired add-on for this processor and our checker, runs as [a service](../decompiler.md). The z/OS connector sends it the masked member and passes on one function as C, or on
  request [all of them](#decisions), with what the check says of each.

## Decisions

1. **The agent never talks to it.** The connector transfers the member with its own z/OS user for every request, as for every text. Results in the service lie under the digest of the
   bytes, so only somebody to whom z/OS sent the program just now gets one. The connector holds the member while it works on the request, and keeps neither it nor the C.
2. **It gets the masked copy,** never the program as it is. Values behind key words are hidden in EBCDIC and in ASCII, for C has both. What a load module holds beside its code, texts of
   IDENTIFY and symbols for a test, is not sent. Of a program object that the program reader refuses, the same words are looked for in the whole member.
3. **The pod has no way out,** not even to the name server, no z/OS account, no Kubernetes token, a read-only file system, and a Secret of its own: with the connector's token a pod that
   reads foreign programs could ask the connector for reads. Only connectors that read programs reach it. One service is enough for several connectors.
4. **C only of what a C compiler made,** by the compilers that the program's records name; for others the answer names the compiler. Unknown is not "no": a
   program without records, or with a product that is not known here, is tried, and the answer says so.
5. **Doubt stands in front.** The head says that a decompiler made the text and that names and types are its own. "No difference" is told as no proof; "differs" and "not checked" are told
   before the C, with the line. The C is text from outside, with the frame and the filters of every read. Where the program reader reads the program, its
   instructions of the same function stand first, and the head gives the section and the offset there. In a test
   with a model both together led to more right answers than either alone, in this order. Where none can stand there, the answer says why. It also says what the decompiler left out.
6. **One longer read, no ticket.** A C read may take 45 s beyond the time of a z/OS read, and the connector waits in it without a session. A second request in the same turn would cost
   one of few reads and is refused as a repeat. When the time is not enough, the service goes on, and the same request later finds the result. At most three requests of a connector wait at
   once, so other reads keep their threads. On a system that the question did not name, C is looked for only after z/OS said that the program is not on the first one.
7. **Its failure is a sentence.** Each code of the service has fixed words of ours, and so has silence. Neither the readiness of the connector nor another read depends on it.
8. **Tuned before, strict after.** A [workbench](../decompiler.md#the-workbench), the same image started by hand, changes a profile, checks it and seals it only when nothing was lost. A site names the profile by its digest;
   the service refuses any other. Nothing of it can be changed by a request. The checker, the regression programs and the seal are no part of a profile: who tunes cannot loosen the rule that
   judges the result. Java code of the add-on changes only with a release.
9. **One Java process for one program,** never used again. What a hostile or damaged program did to it ends with it, together with its folder.
10. **The image is ours and named by its sources.** The tag is a digest of what the image is built from, so it stays the same over releases that do not change it, and a transfer may leave it out.
    Only the signed run publishes it, after the maintainer's approval; bundles of other runs are without it, for artifacts of a public repository are public.
11. **Who asks for the C of a program gets all of it** (ordered by the maintainer on 2026-12-30), by the carrier of [ADR-0030](0030-program-reader.md), decision 11: every function in the
    order of the offsets, each behind a comment with its place and its check, the doubts of decision 5 in front. Functions without C and unchecked ones say so there; what is beyond time or limit comes with "continue".
12. **The connector collects it, function by function,** with `wait=0`, inside the cluster and with the member it holds, once the service has the texts. Measured with the real service: 197 functions of
    a program of 455 kB took 0.7 s. The C of a function that is longer than one answer comes in pieces, from a character on; of a service of an older release the head says what is missing.

*Refused:* Ghidra in the connector (Java and foreign programs beside the z/OS password); a tool of its own (a longer prompt, two tools for one program); a store of results (it would outlive
the right to read); C++ class names, PL/I, assembler and COBOL through it, for now.

## Consequences

- One pod more, with 1Gi while it is idle and 3Gi at most, and one more image of about 175 MB in a transfer.
- One program at a time: a second question about another program waits, or is told that the decompiler is busy.
- A new decompiler, add-on or checker is a new engine: a new release, and each profile of a site is sealed again.
