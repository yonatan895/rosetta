# ADR-0031: A Java class is read as text, by the z/OS connector itself

- **Status:** proposed 2026-12-26, with the texts for the model and the limits; the direction was accepted that day. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and uses the process and the rules of [ADR-0030](0030-program-reader.md). **No real z/OS system has sent it a file;** the
  transfers were tested with stand-ins, the reading against `javap`.
- **Context:** A Java program that fails names class, method and line in its stack trace. Where its source is lost, only the class file is left, in z/OS UNIX, alone or in a jar.
- **Decision:** One more read-only operation, `zos_java_text`, transfers one z/OS UNIX file as bytes and returns text about one class in it: an overview, the
  instructions of a source line, or those of a method. Nothing of the class runs, no Java is needed, and the bytes leave the connector for nowhere.

## Decisions

1. **A tool of its own.** One tool for both readers would save the model at most 264 of the 1,086 characters that this one adds to a prompt. But that tool would have two sets of arguments of which only one may be given, an `offset` that is hexadecimal in one and decimal in the other, and a different text for each
   combination of switches. A site with one reader pays for one only.
2. **A switch of its own, off,** for each connector: it opens files of z/OS UNIX, of which the connector read none before, and a site may want one reader without the other.
3. **z/OS alone decides which files.** A path is checked for its form only: absolute, one file, no pattern, no `..`. There is no list for paths, also where a site has lists for data
   sets. Therefore every such call names its caller, and every refused path counts towards [the limit of refused names](../deploy.md#zos-no-lists).
4. **The transfer.** Over FTP `TYPE I` and `RETR` of the path. IBM's books do not give the replies for a missing and for a forbidden file, so both are one answer. Over
   z/OSMF `GET /zosmf/restfiles/fs/<path>` with `X-IBM-Data-Type: binary`; its two reports of a missing and of a forbidden file become the same answer. A reply must prove its end.
5. **The file is input that nobody vouches for.** The process of ADR-0030 reads it, and the text of the same file is given again under the rules there (decision 9). A jar is opened in memory, an entry only when its class is asked for, up to 4 MiB
   unpacked and with its checksum proven; no name in it is used as a path. Limits: 16 MiB for a file, 50,000 entries in a jar.
6. **The text says how it knows.** A line is found by the class's own table of line numbers. Without one, or when no instruction belongs to the line, the text says so and shows the methods
   instead: another version of the class may have run.
7. **Values that look like passwords** are replaced where a key word, the name of a field or variable, or the call that takes them marks them. A password that nothing marks is shown.
8. **Who asks for a class gets all of it** (ordered by the maintainer on 2026-12-30), by the carrier of [ADR-0030](0030-program-reader.md), decision 11: what the class holds and
   the instructions of every method, or one method whole. Of a jar the class that is named; without a name the list stays. A long one goes on with "continue".

*Refused:* a decompiler, or Java in an image (a runtime to maintain, for a text that looks like the source and is not); the bytes for the model; classes in a jar inside a jar (they are counted,
not opened); a search for the file on z/OS (the class path stands in the job).

## Consequences

- The text shows names, types, constants and calls as they are in the class; comments are lost, and names of variables where the compiler left them out.
- A method is told in instructions. A loop or a condition has to be read from its jumps.
