# ADR-0035: Text files and directories of z/OS UNIX are read, and the security product alone decides which

- **Status:** accepted 2026-12-30 by the maintainer: built, off, with no list of paths. The texts for the model are proposed. It ends the refusal of `uss_read` in
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and [ADR-0017](0017-tool-directed-research.md) D3. **No real z/OS system has answered it;** both connections were
  tested with stand-ins made from IBM's books.
- **Context:** Configuration, scripts and logs of web servers, Java programs and z/OS's own services stand in z/OS UNIX. A chat could read a data set and a Java class there, but not these.
- **Decision:** Two more read-only operations: `uss_read` gives the numbered lines of one text file, `uss_list` the entries of one directory.

## Decisions

1. **Two ordinary names of the tool lists,** in no default, without a key of their own. Each has rows in the [tool qualification](../eval.md#tool-research-qualification).
2. **z/OS alone decides which paths.** Code checks the form only: absolute, no pattern, no blank, no `..`. A site that keeps lists of data sets cannot
   switch the tools on: its lists name no path, so they would open more than the site chose. Validate, the chart, the agent and the connector each refuse that.
3. **A path that is refused counts** towards [the limit of refused names](../deploy.md#zos-no-lists), and the call names its caller. A good read of another path, or a list of its
   directory, forgives nothing: in z/OS UNIX each file has its own permission. This holds for `zos_java_text` too. The path, or for a file its directory, must stand in the user's
   words, an excerpt, a read or the site map.
4. **A path is looked at first,** and only a regular file is opened. A read of a pipe would take its data away and could wait without end. Over FTP the look is one `LIST`, which shows a link as a link:
   four in a row are followed, but one whose target holds `..` or a symbol only to a directory. z/OSMF follows them itself.
   A list in which no name begins with a dot is never called complete over FTP: IBM's book does not say that `LIST` shows such names.
5. **The bytes come unconverted,** and code decides what they are: UTF-8 if all that was read is valid text in it, else EBCDIC in the connector's page, else no text, and then nothing is shown. The
   answer names the page. Over z/OSMF that page is `code_page`; over FTP, whose `ZOS_FTP_ENCODING` is no EBCDIC page, it is IBM-1047, after IBM-424 where that encoding is a Hebrew one.
6. **The lines are those of `dataset_lines`:** the same frame, masking of secrets, size, time and first line to show. A search for a text in a file is left out until somebody needs it.

*Refused:* a list of paths (a second place that decides beside the security product); the conversion by the FTP server (it needs the page before the file is seen, and a wrong one gives
wrong text without a word); the tag of a file as the rule (many files have none).

## Consequences

- Everybody in the groups can read every text file that the z/OS user may read. Passwords that nothing marks as one are shown.
- A file in another EBCDIC page is shown with some wrong characters. The answer names the page that was used.
