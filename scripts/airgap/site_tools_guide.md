# How to write a tool of this site

For the model that writes one. site_tools.py new writes this file again each time, so change nothing in it. A tool is a small program: a user asks
a question in the chat, the chat's model calls the tool, the tool asks for a few reads and returns one text. It can only read, with the rights of that user.

## 1. First decide: is it worth a tool?

Decide before you change a file, **also when somebody told you to write a tool.** "No tool" can be the right result. Write one when people ask the same kind of
question again and again, **and** the answer needs work on lines of data sets, files or several reads that a model does badly: a sum, a count, a comparison,
a table, decoding. Write none when the question

| … | Better |
|---|---|
| is answered by one read, such as "show me member X" | nothing: the chat's model makes that read itself |
| is answered by one Splunk search. Splunk itself filters, counts, sums, groups, sorts and takes the last | a Splunk template: ask the operators |
| is asked once | nothing: answer it |
| needs a source that is not in part 5, or has to write, start or send something | nothing here can do it |

Then delete the folder that `new` made, and give the person the reason; for a template also the words for the operators: question, events, filter, columns, how far back.

## 2. The loop

Run the commands in the folder of the release. DIR is the site's GitLab project, the folder that has this file.

```sh
<<self>> new site_NAME --in DIR          # a folder with a small tool that works
<<self>> check DIR                       # after each change; exit 0 is right
<<self>> try DIR/site_NAME NAME=VALUE    # one call on live data; it writes a case
```

1. `new`. Then change the three files: `tool.yaml`, `tool.py`, `cases.yaml`. Replace all of the example, but keep one case, with your arguments
   and two or three invented rows: with an empty `cases.yaml`, `check` and `try` refuse.
2. `check`. Correct what it says, from the first line on. Each line names the file, the line and what is wrong.
3. `try` with real names; put quotes around a value with ( ) in it. If nobody lends the right to try, ask a person to start `author`.
4. `try` adds the call to `cases.yaml` as a case. **Its `must_hold` is what the tool SAID, not what is right.** `check` then passes also for a wrong tool. So work the
   answer out from the reads in that case, without the tool. Is the tool wrong, correct it. Then write into `must_hold` the few words that decide, as they have to be: `review.md` tells the person whether it is still the tool's text.
   Another `try` of the same call keeps a case that you corrected; it ends with 1 when the tool does not hold it, or when no case could be written. Take secrets out. If the reads are very long, delete the case and write a short one by hand.
5. Add the cases of part 6. `check` again. Then read in `review.md` what the tool says when half of one read is held back, for each read of a case in turn: is each text still true?
6. Commit the folder and `review.md`, which `check` wrote. Open a merge request. A person reviews it, and a person puts it live.

## 3. tool.yaml

```yaml
contract: <<contract>>
name: site_report_total
description: "Total and number of the amounts in one report of the payment run. For how much or how many over a whole report; not to show its lines"
reads: [dataset_lines]
arguments:
  report: {kind: mvs_dataset, description: "The report, such as PAY.REPORT.DAILY"}
```

- **name:** `site_` and up to 27 of a-z, 0-9 and _. The same as the folder.
- **description:** in double quotes, as each text with a comma or a colon in this file. One line, at most 300 characters, only <<prose>>. The chat's model chooses by this line alone. Say first what the text
  holds, then for which question it is, then for which it is not. Name the kind of thing that it works on ("one report of the payment run"), not
  "data" or "files". Never promise more than the code does, and never write "always", "best" or "any question": then it is called at the wrong time.
- **reads:** those that the code uses, and no other. A user who may not use one of them is not offered the tool.
- **arguments:** at most 6, each with `kind` and a `description` of at most 120 characters. All are always given. Take only what the user can know; the rest stands in the code.

| Kind | Value |
|---|---|
<<kinds>>

Take `mvs_dataset`, `mvs_member`, `job_name`, `job_id` or `uss_path` for a name of z/OS, never `text` or `identifier`: see "guessed names" in part 4.

## 4. tool.py

One function, `run(reads, …)`, and helpers of your own beside it. It is called with the arguments of `tool.yaml` by name. It returns a text of 1 to <<text_max>> characters.

```python
import decimal
import re
ROW = re.compile(r"\d{7} +([\d,]+\.\d\d)(-?)\s*$")

def run(reads, report):
    total, count, strange, at = decimal.Decimal(0), 0, 0, 1
    for _ in range(<<reads_max>>):
        part = reads.dataset_lines(dataset=report, from_line=at)
        for row in part.rows:
            found = ROW.match(row["text"])
            if found:
                amount = decimal.Decimal(found[1].replace(",", ""))
                total += -amount if found[2] else amount
                count += 1
            elif re.match(r"\d{7} ", row["text"]):
                strange += 1
        if part.whole:
            break
        at = part.last + 1
    text = f"{count} amounts, total {total:,} in {report}."
    if not part.whole:
        text = f"At least {count} amounts, total {total:,}, in lines 1 to {part.last} of {report}. The rest was not read."
    if strange:
        text += f" {strange} rows have no amount that can be read and are not in the total."
    return text
```

- **The code runs again from its beginning after each round of reads,** with the reads made so far. So it must do the same each time: no random numbers;
  the time is `reads.now`, a `datetime` with its zone, UTC (times of z/OS are local). A time without a zone cannot be subtracted from it.
- **At most <<reads_max>> reads in one question,** and the chat's model may call tools at most twice in it. Ask for reads that do not need each other in one round; the answers come in the same order. One member on two systems,
  `one` and `two` of the kind `system`: `a, b = reads.several([("dataset_read", {"dataset": member, "system": one}), ("dataset_read", {"dataset": member, "system": two})])`.
  When there is more to read than that, read what fits and say in the text what was not read.
- **A run has <<cpu>> s of the processor, 10 s in all and <<memory>> MB.** Over 1 s it is a slow tool and waits longer. Go through the rows once.
- **Guessed names.** A name that the user gave, or that a read returned, may be read. A name that the code puts together is a guess. After two refused names of a user,
  guessed or not, or six of all users, guesses are `refused` unsent for up to 15 minutes (as shipped). Find names with `member_list`, `uss_list` or `dataset_list`; a `dataset_list` without a row counts as refused too.
- **Numbers:** `decimal.Decimal`, never `float`. Look at a real line first: `1,234.56-` and `1,234.56CR` are amounts too, headings and page totals are not. Say how many rows could not be read.
- **The text:** first the answer with its unit, then what it is about, then what is missing. Short: the chat's model reads it. No advice, no headings.
- **Imports,** no others: <<modules>>.
- **Codecs:** <<codecs>>.

### A read can fail, be cut, or find nothing

This is where tools go wrong. **Each read** has beside its fields:
- **`ok`:** if `False`, it brought nothing. `why` says why, `told` has a sentence on it or is empty.
- **`whole`:** if `False`, there is more than you got. A sum, a count, a "last" or a "none" is then true of that part only.

- **One read, and the answer needs it:** do nothing. If it failed, touching `rows` or `lines` ends the tool with a right sentence. So does an empty part of a cut read.
  Once your code has asked `ok` of a failed read (then `last` is None) or `whole` of a cut one, it goes on with empty `rows`, and has to write the sentence itself, in **each** branch.
- **One of several reads:** ask `if not one.ok:` first, and write a line for it: its name, "not read" and `one.why`. Never leave it out silently, and never
  count it as zero, as "no difference" or as "not found". Ask `whole` before `rows` or `lines` too: else an empty part of one cut read ends the call, and the others are lost.
- **Always ask `whole`** before you say a total, a count, "last", "none" or "no difference". If it is `False`, say so **in the same sentence**: "At least
  120 rows, total 4,510.00, in lines 1 to 900. The rest was not read." With `last` or `next` go on first, as in the example.
- **Two reads compared, one of them cut:** what the cut one lacks is **no difference**, not "added" and not "missing": nobody has looked. Leave it out, and say how much was compared.
- **It found nothing and is whole:** then "none" is true. Say where you looked.

`why` is one of these. "Not found" and "not permitted" are one answer on z/OS. So never write "does not exist": write "it does not exist, or you may not read it".

<<why>>

## 5. The reads

`?`: may be left out. Every read is called by name: `reads.dataset_read(dataset="A.B.C")`. "or None": the value may be missing, so test it before you compare. The first six take any name of 1 to 64 characters: for one that cannot be, such as `A..B`, `ok` is `False` and `why` is `refused`. In the others a wrong form is an error of your code. `system`: one that the question names; where it names none and Rosetta chose one, such as the site's default, any that the user may read. Left out, it is the one named or chosen. `refused` is any other, none where the question names several, and any at a site that has not listed its systems for Rosetta.

<<dataset_read>>
  For something small, such as a member. Of a long data set only the beginning, not whole.
<<dataset_lines>>
  `find` is a list of 1 to 3 texts, each 2 to 64 characters, no pattern; upper and lower case are the same. `hit` is True on lines that hold one;
  the others stand within 3 lines of it. With `find` at most 200 rows. With `from_line` alone it gives all lines from there, some thousand in one read.
  While it is not whole, go on with `from_line=read.last + 1`. A line of more than 1,000 characters comes cut, with a mark in it, and no later part has the rest: Rosetta then says beside your text that a part is missing.
<<dataset_list>>
  `%` in a pattern is one character, `*` part of a qualifier, `**` any number of them, and so is `*` alone at the end. Generations of a group: `A.B.G%%%%V%%`; the last row is the newest.
  `kind` is library, sequential or ""; **other words may come,** so your code must expect one. There is no date. With no row it is not ok.
<<member_list>>
  Newest first. `changed` is `YYYY/MM/DD HH:MM`, or "" when nobody knows. For the text of a member read `LIBRARY(MEMBER)` with `dataset_read`.
<<job_status>>
  Give `job_id` alone, or `job_name`. `status` is INPUT, HELD, ACTIVE, OUTPUT or UNKNOWN; **other words may come,** so your code must expect one. `completion` is as `RC=0004` or `ABEND=0C7`, or "" for none.
  **No date and no order:** nothing here says which run was the last. For "last" ask Splunk.
<<jes_spool_read>>
  `ddname` is JESMSGLG or JESYSMSG, no other. Of a long log the first and the last lines; `gap` is how many lines stand before the hole.
<<splunk_search>>
  Only templates that the site has: ask for the name, the parameters and the columns. `parameters` also has `earliest` and `latest` and may have `rows`; a
  search over SMF records has `days` instead. The two are **times before now** (`-4h`, `-90m`, `-1d@d`, `now`), never a date: for the time around an event, work out from
  `reads.now` how many hours or minutes ago it was. At most 200 rows, then not whole: so ask for a short time. Each value in a row is a text, also a number.
  Do not trust the order of rows: sort them by their time. Each template has its own form of a time, such as `2026-01-26T15:10:00+0000`: `try` shows it.
<<splunk_explore>>
  Its sources and fields are the site's own: ask the operators, never guess them. Without a row it is not whole, so "none" cannot be said.
<<uss_read>>
  While it is not whole, go on with `from_line=read.last + 1`.
<<uss_list>>
  One directory. A full path is `path + "/" + row["name"]`. No date.
<<zos_program_map>>
  Give `job` and `step`, or `library` and `member`. One row for each call. `why` is "" when the called program was read too. At most <<maps>> in one call.
<<read_file>>
  Of a long file only the beginning, not whole.
<<list_repository_tree>>
  One directory. While `next` is a number, go on with `start=read.next`.
<<search_code>>
  While `next` is a number, go on with `start=read.next`.
<<manuals_search>>
  The best passages, so it is never whole. A manual says how things should be, not how this system is.
<<site_map>>
  What the operators wrote of one system in a file of theirs, **not what the system says,** and it can be old: your text has to say so. `symbols` stand without `&`; `rows` in search order within a `kind`, which is their own word.
  It asks z/OS for nothing and is none of the <<reads_max>> reads; at most <<looks>> in one call. `unavailable`: this site has no such file. What is not in it is not known, never "none". Not `whole`: a library is left out, because a symbol of it is not defined there; of which kind is not said. Where the site has not listed its systems, `system` is any that the file has.
  A library of `rows` may be read; a name that you fill in is a guess. For a symbol in a DD take the values of the procedure first (PROC, SET, START), then those of the map, as here. If an `&` is left, say that the name is not known, and do not read it.
    known = its.symbols if (its := reads.site_map(system=system)).ok else {}
    name = re.sub(r"(?<!&)&([A-Z0-9#$@_]+)\.?", lambda found: known.get(found[1], found[0]), dd)

## 6. cases.yaml

A case is a question to the tool, what its reads bring, and words that must stand in the text. One good case is not enough. Write at least these, for the same arguments:

1. **The normal one, with a result that you worked out yourself,** not copied from the tool. Put in lines that a wrong program would count: a heading, a total, a negative amount, a second result.
2. **A cut read:** `whole: false` beside `gives`, as `ok` and `why`, never in it; with some rows. `must_hold` has the words that say that a part is missing. `must_not_hold` has the sentence of the whole result.
   Does the tool compare, then cut one of two **equal** things: the text may name no difference.
3. **A read that failed:** `ok: false`, `why: not_readable`, no `gives`. With one read `must_hold` is `was not read`; of several it is your line on that read.
4. **An empty one:** `rows: []` or `lines: []`, whole. The text says "none" and where. For a read that is not ok without a row, case 3 is enough.

```yaml
- question: What is the total of PAY.REPORT.DAILY?
  arguments: {report: PAY.REPORT.DAILY}
  reads:
    - read: dataset_lines
      arguments: {dataset: PAY.REPORT.DAILY, from_line: 1}
      gives:
        rows:
          - {number: 1, text: "ACCOUNT      AMOUNT", hit: false}
          - {number: 2, text: "0000001    1,000.50", hit: false}
          - {number: 3, text: "0000002       10.25-", hit: false}
        last: 3
  must_hold: ["2 amounts", "total 990.25"]
- arguments: {report: PAY.REPORT.DAILY}   # in two parts
  reads:
    - {read: dataset_lines, arguments: {dataset: PAY.REPORT.DAILY, from_line: 1}, whole: false, gives: {rows: [{number: 1, text: "0000001    1.50", hit: false}], last: 1}}
    - {read: dataset_lines, arguments: {dataset: PAY.REPORT.DAILY, from_line: 2}, gives: {rows: [{number: 2, text: "0000002    2.00", hit: false}], last: 2}}
  must_hold: ["2 amounts", "total 3.50"]
- arguments: {report: PAY.REPORT.DAILY}
  reads:
    - {read: dataset_lines, arguments: {dataset: PAY.REPORT.DAILY, from_line: 1}, ok: false, why: not_readable}
  must_hold: ["was not read"]
```

- **question:** in one case, the words of a user, with each value that the arguments need. With it the operators test whether the chat's model chooses the tool.
- `arguments` of a read are just those that the code sends. Each read that the code asks for stands in the case, each once. **`gives` has every field of part 5,** also those that
  the code does not use, such as `last` and `code_page`. `now: 2026-01-28T09:30:00` sets `reads.now`; without it, it is 2026-01-01T00:00:00. `recorded` comes from `try`: leave it there, and never write it by hand. At most 20 cases, 1 MB.

## 7. When something is refused

| You see | Do |
|---|---|
| `the tool asks for … which this case does not hold` | Compare the arguments letter by letter. If the code is right, add the read to the case |
| `the text does not hold …` | First work out which one is right. Never change `must_hold` only to pass |
| `ended by the contract: … was not read` | A read failed and the code did not ask `ok`. Right if the answer needs that read; else ask `ok` |
| `… was cut before anything of it came` | The code took an empty part for "none". Ask `whole`, or go on with the next part |
| `… is not in the contract` | Do without that module or function. There is no way around it |
| `has no argument`, `has no field` | Part 5 has the names |
| `a call may make <<reads_max>> reads` | Read fewer: search with `find`, take the newest, or say what was left out |
| `did not end in time`, `used more memory` | One pass over the rows, no pattern with nested repeats |
| `try`: `not_readable` for a name you know | The person who lends the right may not read it, or it is misspelt. Ask them |
| `try`: `refused` | The operators' lists do not allow that name or template. Ask them; do not try other names |
| `try`: `too_wide` | A shorter time, or one more filter. `told` says what may pass |
| `the filter of system calls cannot be set` | It is this machine. Tell the operators |
| the same refusal three times | Stop. Tell the person what you tried and the last message |
