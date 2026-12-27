# ADR-0030: A load module is read as text, by the z/OS connector itself

- **Status:** accepted in direction 2026-12-26; this text, the texts for the model and the limits are proposed. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and D6. **No real z/OS system has sent it a program;** the transfers were tested with stand-ins, the
  reading with public load modules.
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
4. **The library's entry decides first.** Only a library with undefined record format on disk is read. A program object, which a PDSE holds, is refused: only z/OS's own
   programs know its layout. An overlay program and an object deck are refused too.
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
7. **Values behind a key word** such as `PASSWORD=` are hidden in the one copy of the program from which everything shown is made, since a line can end between the two;
   the text says which bytes. Instructions, address constants and the comparison with the bytes at the PSW take the program as it is, but no instruction runs through a
   key word into its value, none that only looks like code covers one, and hidden data is not compared. A password that stands alone cannot be recognised and is shown.
8. **A COBOL program is told as COBOL,** if a compiler from COBOL/370 to Enterprise COBOL 4 made it: paragraphs, conditions, files by DD name, fields by offset and type, CICS
   commands by name. The words of an SQL statement stand only in its DBRM, so its kind, section and number are given. What is not understood stays an instruction with `?`;
   what only the books tell has a `?` too, and no way of telling a line leaves it out.
   A program on which this reader fails is told as instructions, and the text says so. When the time is over, it shows what it has read and says from where on
   something is missing.
9. **A question about a program that was read a short time ago** (proposed 2026-12-27) costs the transfer, not the reading. z/OS sends the member for every question: if its
   digest, the question, the z/OS user and the system are the same, the finished text is given again.
   - The directory entry is no proof. AMASPZAP changes a program and leaves name, place and size as they are, and who may list a library may still be refused its members. Only the
     read itself is refused when the program would be.
   - Texts are kept, never the bytes: in the connector's memory alone, for 10 minutes, at most 8 MiB for each program that the pod reads at once. A refused logon empties it. An answer
     that is cut, or that ran near its time, is not kept.

*Refused:* reuse on the word of the directory; a job that lists the program on z/OS (this connector's reads submit nothing); a disassembler in an image of its own, or as a dependency (a table of the instructions is
enough); the bytes for the model; the names of the sections alone (they do not lead to the place that failed).

## Consequences

- The table of instructions comes from LLVM and is recorded with [its licence](../../licenses/vendored/llvm/LICENSE).
- How the COBOL compilers make their code was learned from public programs with their source. What none of them shows comes from IBM's public *CICS Transaction Server User
  Exit Reference* and from the compiler listings of `bec-denmark/becut` (MIT); the text marks such a statement. Only facts were taken, nothing of these programs or texts.
- The text is no source: names of fields are missing, those of z/OS's own blocks too (block and offset stand there), and a program that was changed while it ran looks different.
- Program objects stay closed. A kind of program with another format, such as a Java class, needs its own decision, its reader and the same process.
