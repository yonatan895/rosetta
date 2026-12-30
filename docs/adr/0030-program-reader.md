# ADR-0030: A load module is read as text, by the z/OS connector itself

- **Status:** accepted in direction 2026-12-26; this text, the texts for the model and the limits are proposed. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and D6. **No real z/OS system has sent it a program;** the transfers were tested with stand-ins, the
  reading with public programs. Amended 2026-12-28 (decided by the coordinator under the maintainer's delegation): it reads program objects of formats 1 and 2 too; formats 3 and 4 since 2026-12-29, decided in the same way (decision 10).
  Where a site has the decompiler, a masked copy of a program goes to that service and to nothing else ([ADR-0034](0034-decompiler.md)).
- **Context:** When a program fails, a message or a dump gives an offset in it, and often neither its source nor its listing is at hand. What ran is in the load
  library, which `dataset_read` refuses because it holds no text.
- **Decision:** One more read-only operation, `zos_program_text`, transfers one member of a load library as bytes and returns text about it: an overview, the
  place of an offset, or a part of the instructions. Nothing of the program runs, and its bytes leave the connector for nowhere.

## Decisions

1. **The same way as every read.** The connector's checks of names, its one z/OS user, its limits, its filter for passwords and its frame hold, over FTP and z/OSMF. The
   security product, or a site's own lists where it has them, decides which libraries. There is no list for programs.
2. **One switch, off,** for each connector: constants stand in a program, and what the z/OS user may read all its groups can then read. It is no word in the list of
   tools, because that list is one for all connectors.
3. **A cut transfer is never read.** A load module says how long each record is and which is the last. If one is missing or runs over the end, nothing is shown.
4. **The library's entry decides first.** Only a library with undefined record format on disk is read, a PDS or a PDSE. An overlay program and an object deck are refused.
5. **A program is input that nobody vouches for.** A process of its own reads it, without environment, with limits on memory, time and text; as many at once as the pod has memory for, four at most. When it
   fails or takes too long, the answer is a refusal.
6. **The text says how it knows.** What was reached from an entry is an instruction; what only looks like one is marked `?`. An offset outside, or a section that is not
   there, is said and never replaced by another place. With the bytes at the PSW the answer says whether this is the program that ran.
   - A part of an assembler program is told in statements, conditions and loops; an instruction whose meaning is not certain stands as it is.
   - What a place in an assembler program holds stands behind its name with "at first", in a part, around a place and in a DISPLAY, also where it is most likely a
     constant: which stores a register, a routine or a service can lead there is not provable from the instructions. Only a COBOL compiler's constants stand alone.
     Addresses are followed as the constants hold them at first.
   - "The caller's registers" and "return" are said only where
   registers 13 and 14 still hold, on every way that is known, what the caller gave.
   - Lengths of stores and condition codes that LLVM leaves out or gives differently are laid
   over its table from the Principles of Operation; a test holds the whole table against what the statements say.
   - A program can be entered elsewhere by an alias than by its own name. A load module holds neither place, so the start is taken, and the text says that. A program object holds the entry of its own
     name, and a list of its names: the place of an alias in it counts only where a name of the program stands there. Else the text says whose entry it gives, and that the other one is not known.
7. **Values behind a key word** such as `PASSWORD=` are hidden in the one copy of the program from which everything shown is made, since a line can end between the two;
   the text says which bytes. ASCII, which C programs can hold, is looked through as well. Instructions, address constants and the comparison with the bytes at the PSW take the program as it is, but no
   instruction runs through a key word into its value, none that only looks like code covers one, and hidden data is not compared. A password that stands alone cannot be recognised and is shown.
   - A program object goes to another tool only as a copy in which the same values are hidden wherever they stand, names and remarks included.
8. **A COBOL program is told as COBOL,** if a compiler from COBOL/370 to Enterprise COBOL 4 made it: paragraphs, conditions, files by DD name, fields by offset and type, CICS
   commands by name. The words of an SQL statement stand only in its DBRM, so its kind, section and number are given. What is not understood stays an instruction with `?`;
   what only the books tell has a `?` too, and no way of telling a line leaves it out.
   - Enterprise COBOL 5 and 6 make other code. It is told as instructions with the names of the run-time routines, and the text says that files and a `CALL` by the name in a field are not recognised.
   - A program on which this reader fails is told as instructions, and the text says so. When the time is over, it shows what it has read and says from where on something is missing.
9. **A question about a program that was read a short time ago** (proposed 2026-12-27) costs the transfer, not the reading. z/OS sends the member for every question: if its
   digest, the question, the z/OS user and the system are the same, the finished text is given again.
   - The directory entry is no proof. AMASPZAP changes a program and leaves name, place and size as they are, and who may list a library may still be refused its members. Only the
     read itself is refused when the program would be.
   - Texts are kept, never the bytes: in the connector's memory alone, for 10 minutes, at most 8 MiB for each program that the pod reads at once. A refused logon empties it. An answer
     that is cut, or that ran near its time, is not kept.
10. **A program object, the form of a program in a PDSE, is read where it bears itself out** (decided by the coordinator under the maintainer's delegation: formats 1 and 2 on 2026-12-28, 3 and 4 on 2026-12-29). It was refused, because IBM does not publish its layout. But where a
   site keeps its programs in PDSEs nothing was left to read, and a call map ended at its first program.
   - **What is known of the layout.** IBM's book of data areas shows the attribute record inside an object, and marks the fields used here as no programming interface. The rest was learned
     from 43 public objects, with their sources, a listing or the names that a compiler leaves in the code: five of format 1, from COBOL; nine of format 2, eight from the assembler and one
     from PL/I; 29 of formats 3 and 4, from C, C++ and Enterprise COBOL 5 and 6. No part of them is kept here.
   - **What the reader relies on instead.** An object says twice where its addresses stand: the loader's list gives each place with its value, the binder's gives it with the name it belongs
     to. The two must have the same places and lengths, the values must stand in the program, and a constant for a call must hold the place of the entry it names, or zero for a name that is not there.
     It was so at all 17,008 places and in all 4,942 constants for calls inside these objects.
   - **Its sections** must fit too: in format 1 each one that anything belongs to must be there, and from format 2 on the object's map and its records must name the same sections, entries and parts.
   - **Several classes, and static data** (formats 3 and 4). Code can stand in more than one class, and static data is loaded apart, at a place that only a run knows. So each class is told by
     itself, the static data with its own offsets and with what it holds at first. A constant that is only an offset in it is told as that, never as an address. A class that is not loaded is named, not told.
   - **Pages that hold nothing** can be missing in a copy, as in five of the objects, from libraries that were unloaded. The object notes them. The text says so where they stand and never tells
     zeros as constants; any other gap is refused.
   - **Its list of names** stood in all 43 objects. Two have an alias, each entered at the entry name that is the same. For the program's own name the list gives 0, also where the object is entered elsewhere, so
     it is asked about aliases only. A list that does not fit together is left out, and nothing else rests on it.
   - **What stays refused,** with its format and the reason, and with nothing told of the program: every other format, an overlay, text in more than one part, names that the binder did
     not keep, a kind of record or name that is not known, and whatever does not fit together. A program is told whole or not at all; only static data over the limit is left out, and named.
   - **What is not proven.** No z/OS system has sent the member of a PDSE yet, so it is not known either whether it would leave empty pages out. No COBOL program of format 2 was at hand, no
     PL/I of formats 3 and 4, and none that AMASPZAP had changed: the text says that one was, without the date. Four of the 14 objects of formats 1 and 2 hold no address, so for them the
     comparison of the two lists shows nothing. The place where a program is entered, and the letters of a name, stand in an object only once.
11. **Who asks for a program's text gets all of it, and not from the model** (ordered by the maintainer on 2026-12-30; the form and the texts are proposed). One mechanism for this
    reader, for [C](0034-decompiler.md) and for [Java](0031-java-reader.md):
    - *When.* The model adds `complete: "yes"` to the read when the user wants to see the program itself; its tool line says not to do so to explain a failure. Code checks the
      form, and drops the word for an investigation and for the coding loop, which have no reader at that moment. A rule that looked for words such as "source" in the question would
      fail in other languages, and showing the text after every read would bury the answer.
    - *What.* The program, the section, the function, the class or the method that the request names. The model gets the same part as without the word.
    - *How.* The connector makes the text from the bytes that it has already, in a second process, screens it and sends it beside the answer of the read. The agent takes it out before a prompt, a check of
      the answer, a log or a record can see it, and gives it to the client as `complete_texts`. It is kept nowhere, not even as decision 9 keeps the model's part. The docs Pipe shows it folded and never
      sends it back.
    - *How much.* 400,000 characters under one answer. The head says how much there is in all and which part this is, and that it is not the source. The time is that of the one read.
    - *A longer one* comes in parts, for each of which the user writes "continue". A part ends behind a section, function or method, or at the end of a line in one that is long; one below
      the other, the parts are the whole. Where the next begins stands in the line of the answer that names the read, with a mark of the program, of the reader and of the text before it. From this line code writes the exact request
      into the next planning prompt, so nothing is kept anywhere. With another mark nothing is shown, and the answer says that the program has changed.
    - *Whole or not* is said in one place, from what each reader returns with its text; one that says nothing counts as not whole. The limits that keep the model's part short do not hold here. Where one
      has to stay, the head names what is missing. It also says what a reader never tells: constants of COBOL and Java that nothing uses, annotations of Java, the data of a program shown as C. No part is made of a reading that its time broke off: another request would get another text. The user is told so and can ask again.
    - *Seen* in Open WebUI v0.13.4 with real programs: a chat with five parts, 1.3 million characters, loads in half a second and scrolls smoothly; what its button copies equals the text.

*Refused:* reuse on the word of the directory; a job that lists the program on z/OS, or copies it from a PDSE into a PDS (this connector's reads submit nothing, and six of the 14 objects of formats 1 and 2
say that they cannot be converted); a disassembler in an image of its own, or as a dependency (a table of the instructions is
enough); the bytes for the model; the names of the sections alone (they do not lead to the place that failed).

## Consequences

- The table of instructions comes from LLVM and is recorded with [its licence](../../licenses/vendored/llvm/LICENSE).
- How the COBOL compilers make their code was learned from public programs with their source. What none of them shows comes from IBM's public *CICS Transaction Server User
  Exit Reference* and from the compiler listings of `bec-denmark/becut` (MIT); the text marks such a statement. Only facts were taken, nothing of these programs or texts.
- The text is no source: names of fields are missing, those of z/OS's own blocks too (block and offset stand there), and a program that was changed while it ran looks different.
- A later format of program object stays closed until objects of it prove its layout in the same way. Where z/OS does not send the member of a PDSE, only a copy of the library as a PDS is left,
  which the site makes itself; a program that uses what only formats 3 and 4 can hold has no such copy.
- A kind of program with another format, such as a Java class, needs its own decision, its reader and the same process.
