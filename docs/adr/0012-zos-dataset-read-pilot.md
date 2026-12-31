# ADR-0012: Read-only z/OS dataset reads (and opt-in JES reads) over FTP for the Docs chat (pilot)

- **Status:** accepted 2026-12-09, last amended 2026-12-27. Reads are off until a site turns them on by the steps of D8.
  On 2026-12-19 the maintainer confirmed how the build reads D3 (d) and (e), D6 and G2.
  A part marked (proposed) is built and waits for the maintainer. This shorter wording changes no decision (proposed).
- **Owners:** what the agent does with a read: [agent.md](../agent.md#source-observations). Settings and the site's
  procedure: [deploy.md](../deploy.md#zos-read-deploy). Reads that a model chooses:
  [ADR-0017](0017-tool-directed-research.md). Jobs on a test system: [ADR-0027](0027-jobs-on-a-test-system.md).

## Context

Why the pilot exists, and why it began with FTP.

- The maintainer ranked reading z/OS as the most useful next capability (2026-11-18), first for shared libraries such as
  a PARMLIB, a PROCLIB or team JCL. An answer can then explain the site's own member with the manuals.
- The pilot had to work where z/OSMF is not set up and FTP is, also FTP without TLS. A job's own log may be in no other
  system, so reading it is an opt-in part.
- [ADR-0003](0003-zowe-mcp-read.md) had approved only `job_status`. [ADR-0011](0011-gateway-caller-classes.md) said that
  one shared credential "does not qualify" for users, because mainframe rights differ for each user. This record answers
  both.

## Decision

The operations of this record only read z/OS: exact names that the site permits, through one small bridge with one
read-only z/OS user, for signed-in people who may read the same with their own user.

### D1. A closed set of read-only operations, and who names the target

What can be read, and where the name comes from (last changed 2026-12-26).

| Operation | What it returns | |
|---|---|---|
| `dataset_read` | one data set or member | the default, and the only one until a site adds others |
| `job_status`, `jes_spool_read` | the state of a job; one of its two system logs, or a file that the site opens (D3) | opt-in, after the site's steps in D4 |
| `member_list` | the members of one library | opt-in (proposed) |
| `dataset_list` | the data set names that fit a pattern | opt-in |
| `dataset_lines` | the lines of a long data set that hold a text, or those from a line on | opt-in |
| `zos_program_text` | what one load module holds, as text ([ADR-0030](0030-program-reader.md)) | opt-in, by a key of its own (2026-12-26) |
| `zos_java_text` | what one Java class of a z/OS UNIX file holds, as text ([ADR-0031](0031-java-reader.md)) | opt-in, by a key of its own (proposed) |
| `zos_program_map` | which programs a load module or a step of a job calls, level by level ([ADR-0033](0033-call-map.md)) | opt-in, by a key of its own beside the program reader (proposed) |

- `uss_read` and `uss_list` read z/OS UNIX since 2026-12-30, opt-in ([ADR-0035](0035-unix-files.md)). Any other operation is a new decision record.
- In an ordinary turn code takes the target from the user's own question and plans `dataset_read` only. The model never
  chooses, and no text of a manual names a target. In tool research the model may name one, which must pass the same
  checks (ADR-0017 D1 and D3).
- Only the chat routes read. `/v1/answer` has no signed-in user.
- The Docs model in Open WebUI gets no tool of its own (ADR-0010 TD1).

### D2. Exact names that the site permits

Which names reach z/OS (last changed 2026-12-26).

1. **Lists.** The operator lists exact data sets and members (`ZOS_READ_DATASET_ALLOWLIST`) and exact libraries
   (`ZOS_READ_LIBRARY_ALLOWLIST`, 2026-12-09). A library entry admits any one member by its exact name. No entry is a
   pattern or a prefix, and it does not admit a read of the bare library. A name on neither list is `denied`, and
   nothing is sent to z/OS.
2. **Form.** A wildcard, a relative generation, a quote or a symbol in a read is refused before the first command.
3. **How a name is written** differs between FTP servers. With `auto` the bridge finds the form itself (2026-12-16); the
   maintainer: "I want it. It's read only, so why not?", "With limited exploration of course, tunable in the site (relevant to all tool calls
   exploration)". Each known form is tried
   once, for the same permitted name and in the same session, until one has worked ([name
   forms](../deploy.md#zos-name-forms)). The next one is tried only after z/OS has refused the name itself for good; a 53x
   reply (logon, account, security), a temporary refusal, a timeout or a broken connection ends the attempts.
4. **Hebrew written onto a name** (proposed), as in `ב-PROD.X.JCL(ABC)`, is no part of the name, whether it touches the
   name or a hyphen or a maqaf stands between ([the rule](../retrieval.md#names-in-hebrew)). The name must still stand
   there whole: Hebrew inside it, or behind a path, a value's sign or a system's colon, is not cut, and that word is
   refused.

*Refused for 4:* dropping every character that no name can hold; it would read a name out of a word that means another.

<a id="amendment-proposed-2026-12-22-tool-groups-and-no-name-lists"></a>
#### The security product may decide alone

With the word `security-product` in place of a list (2026-12-23) the bridge has no list for that kind of name, and the
permissions of the one z/OS user decide. An empty list stays refused, so a lost line widens nothing. A list that is set
still narrows. Who may ask is the [group
rule](0017-tool-directed-research.md#proposed-amendment-live-tools-are-permitted-by-group).

| What a missing list opens | What bounds it |
|---|---|
| A model, or a text in a manual, proposes a name | It must stand in the question or in a text read in this turn. For a data set the list of earlier reads that the planner was shown counts too, but only on the system that the earlier read names |
| Repeated refusals suspend the shared user | A refused name is not sent again for 10 minutes. After 4 refused names of one person, or 12 of all, in 15 minutes no new name is sent. Names read lately keep working |
| The reply tells whether a data set exists | "Absent" and "not permitted" are one answer, `not_readable`. Where `dataset_list` may be used, `not_cataloged` says that the catalog shows the user no such data set; a hidden name gets it too (proposed 2026-12-26) |
| A load library or an archived data set is read | The bridge always looks at the data set's entry first, whatever `ZOS_READ_DATASET_ATTRIBUTES` says |

A restart clears the counts, and the numbers were chosen without knowing a site's own limit. Where that is lower, the
site lowers them in the [limits file](../deploy.md#limits-file) or keeps the lists.

Both may be 0, which is no limit (proposed 2026-12-26). Top Secret and ACF2 count refused accesses for each session or
job. Where each FTP logon is such a session, a count over many reads protects from nothing that they do; the vendor does
not say that it is, so the site's security team confirms it first. z/OSMF can serve many reads in one session, so there
the limits are kept. A refused name is not sent again for 10 minutes in any case.

An FTP session sends no other command of a kind that z/OS has refused in it (proposed 2026-12-26). z/OS says "not
authorized" when it refuses an access, in its first reply or its last, and has other words for a name that is not there.
The next command of that kind gets the same reply from the bridge. The job filters are one kind; `RETR`, `LIST`, `STOR`
and `DELE` are one each for data sets and for jobs.

*That reply says nothing of the next name.* So the coding loop cleans each run in a session of its own
([ADR-0028](0028-coding-loop.md)), and the cleaning of jobs keeps the numbers of those that it did not ask for
([ADR-0027](0027-jobs-on-a-test-system.md)).

*Known and left,* where z/OS refuses only one: after one refused file of a job its other files read as missing; after one refused job filter a job that is asked for by its number can read as "not known"; where only the first
look at an own job is refused, an order ends without its result, which the next question gets, and a run of the coding
loop on the spool is "not known" when its time is over. The self-test of the jobs fails there too.

*Not bounded by that:* a `dataset_list` (one command, many catalogs), a catalog that may not be searched ("no data sets
found"), an open that fails after the check of the FTP server (abend 913, other words), the program that a job runs, and
z/OSMF, where one logon serves all calls.

*Refused for it:* a new logon after each refusal, which sends the password again; to leave out `SITE JESSTATUS=ALL`, one
command for three permissions: where z/OS then says only "not found", a job that waits would be called absent.

*Refused:* an empty list that means "no list" (a lost line would widen); one limit for the whole bridge (one person's
typing errors would stop everybody); a separate switch (one more key that can contradict the list).

#### Jobs and their logs

- `job_status` takes one exact job id, or a job name with its owner. No pattern such as `PAY*`.
- The name alone is enough too (accepted by the maintainer 2026-12-29). Nobody who asks about a job knows its owner, and a job that runs, waits
  or never started stands in no SMF record, so its number could not be found.
- A name alone that has the form of a job id is taken as the id, because models send ids so. A job that really has such a name is found with
  its owner, and an empty answer to an id says so.
- What may be listed by a name alone does not change: the
  site's prefixes of names and owners, where it keeps them, are applied to every job of the list, and z/OS lists a job only for a
  user with READ to its `JESSPOOL` resource. The `SDSF` resources `ISFCMD.DSP.INPUT`, `.ACTIVE` and `.OUTPUT` decide which states
  are listed, `ISFCMD.FILTER.OWNER` and `ISFCMD.FILTER.PREFIX` whether other owners and names than the user's own can be asked for
  (z/OS 2.2 IP Configuration Reference, `JESINTERFACELEVEL`, pages 744 to 746). All people share this one z/OS user, so all see
  the same jobs.
- `jes_spool_read` reads `JESMSGLG` or `JESYSMSG` of one job, by its name or the number that JES gave it (proposed).
- Another file only under a DD name that the site lists (2026-12-26, D3). Of several with one name none is read before
  it is chosen from their list with the steps: the first can be the dump of a step that did not fail.
- A read of either log first says how each step ended (proposed 2026-12-27), from the messages of the initiator, which are
  the same under JES2 and JES3. It takes no further transfer. It gives codes and counts, never a cause or a judgement,
  and always how much of the file it rests on, since a missing line would otherwise read as "nothing failed".
- A job is checked against the site's prefixes of job names and owners, by what JES itself lists, before its log is
  read; or the security product decides, as above.
- What a list left out is counted and said, and the result is then a part (2026-12-23). A completion that the bridge
  does not know is shown as listed.
- z/OS answers a job filter that its security product refuses as if it were set, and keeps the old one. So no job is
  called absent unless the filters were confirmed (2026-12-25).

*Refused:* leaving jobs out and relying on Splunk alone; `*` for every DD name (nobody would see what it opens).

#### The members of a library, and a look at the entry (proposed)

Tool research cannot find a member whose name it was not given. `member_list` takes one permitted library and optionally
the first characters of the members, and returns names, dates and line counts. A library that is not shown on disk is
not listed, so an archived one is not read.

- **Premise:** whoever may read a library may read its directory. The written approval of D8 is obtained again before a
  site adds it.
- With `ZOS_READ_DATASET_ATTRIBUTES` (off) a read looks at the data set's entry first, also where the lists decide, and
  reads only what is on disk and is text. Otherwise a load library comes back as unreadable characters.
- Over FTP, z/OS refuses the entry of some libraries with 550 though `LIST 'NAME(*)'` works (2026-12-30). So after a 550 the
  members prove the library, once z/OS has confirmed that it recalls and mounts nothing. A name that is not there costs two
  settings and one more list, or one for each name form that `auto` still tries. *Refused:* to list the members without a look at the entry, which can recall an archived library.

It would replace the exclusion of 2026-11-21, which holds until the maintainer agrees and was to be looked at again
after the first dry run.

<a id="amendment-proposed-2026-12-24-data-set-names-by-a-pattern"></a>
#### Data set names by a pattern

A user who asks for a member of "our PARMLIB" gives no whole name, and the names in the manuals are not the site's.
`dataset_list` (2026-12-24) lists the names that fit a pattern.

1. The first qualifier is written out; wildcards stand only in later ones. So a search over all catalogs cannot be asked
   for.
2. It opens no data set, recalls nothing and mounts nothing. If the server does not confirm the settings for that, no
   list is sent.
3. Lines, time and size are bounded, and a list that was cut says so. A first qualifier that owns many thousands of data
   sets is also much work for z/OS; a narrower pattern is the remedy.
4. Where the security product decides, a list that z/OS refuses counts as one refused name, because the reply may mean
   "not permitted". Once a list under a first qualifier has brought names, further patterns under it do not count until
   three in a row were refused.

| Who decides | Names shown | What else can be learned |
|---|---|---|
| The lists | only names that a read could be permitted for. A pattern that fits none is `denied` before any call | how many other names fit, as a number |
| The security product | every cataloged name that fits, **also of libraries that the z/OS user may not read** | that such a library exists, its kind and whether it is on disk; never its members or content |

A name can itself say something, such as a project or a customer. A site that does not want its permitted groups to see
such names keeps the lists, or leaves `dataset_list` off.

*Refused:* a wildcard in `dataset_read` (one read could mean many data sets); a list with recall on (it must not start
tape work); FTP's list of names only (it shows neither kind nor place, and is one more command to permit); hiding how
many names were left out (the model would take a short list for all there is); a key for the bounds (the [limits
file](../deploy.md#limits-file) has them).

*Later:* if names are confidential for a permitted group, a site where the security product decides needs a list of
first qualifiers.

<a id="amendment-proposed-2026-12-24-the-lines-of-a-long-data-set"></a>
#### The lines of a long data set

A read returns the start of a data set, 256 KiB by default. What was asked for may stand further down, and no second
read could reach it. `dataset_lines` (2026-12-24) can.

1. It takes one exact name with 1 to 3 plain texts, a first line, or both. No wildcard and no regular expression: the
   time to look must not depend on what a model writes.
2. It has the rights of a read and no more. The same checks come first, and nothing is recalled that a read would not
   recall.
3. Each search reads from line 1 and keeps only what it shows. FTP documents no way to begin a text transfer in the
   middle of a data set.
4. It looks through 16 MiB or for 8 seconds at most by default, as for a job log, which reads as much.
5. What was not looked at is never "not found". Absence is said only after a search from the first line to the end, and
   never where the bridge cannot judge it, for example because code pages hold a character in different places.
6. The lines are screened together with those around them, so a search does not tell whether a guess at a hidden value
   is right.

*Refused:* a larger read (it fills the model's window with lines nobody asked for); a regular expression; a batch job
that searches (the bridge submits nothing); keeping the data set in the bridge between searches (it would hold content
beyond the call and could show an old state).

#### A library without a member, and a job that is not listed

One text, "not found, or may not be read", stood for cases that z/OS had told apart. The model then asked for other
names, and an investigation ended early. Now (2026-12-25) a library that was named without a member, and a job that is
not in JES's list, each get an answer of their own. The second says no more than "most likely", because JES may leave
out a job that the user may not see. A log that a listed job does not have is `not_found` too and no refused name: JES
showed the job with all of its files, and nothing more was sent. A missing and an unreadable data set stay one answer.

### D3. One read-only z/OS user, for people who may read the same themselves

Who is behind a read (last changed 2026-12-26). The bridge logs on with one dedicated z/OS user, kept in a Secret.

**E3, the named exception to ADR-0011, for this pilot only.** Everybody who can cause a read here may already read, with
their own user ID, all that this z/OS user can. So nobody gets what they could not read directly, which is ADR-0011 D1's
rule. The repository cannot check this. Before a wider group reads, or something is permitted that one of them may not
read, a new decision is needed.

**Dumps and output of production jobs** (2026-12-26) can hold customers' data. The maintainer accepted reading
`CEEDUMP`, `SYSUDUMP` and `SYSOUT`, off by default; other DD names are the site's choice. E3 binds here too: what
somebody in the groups may not read needs a connector of its own, with its own z/OS user and a small group (D4).

- **(a) Review.** The site checks the premise again, and records it, whenever the groups, the people in them, the lists,
  the job prefixes or the z/OS user's permissions change. A person who leaves the team is also demoted or deleted in Open WebUI.
- **(b) Groups.** Only members of `ZOS_TOOL_GROUPS` cause a read, and every admin role must be in that key (proposed,
  ADR-0017 G11). With a systems file the groups stand in each entry instead, and E3 must hold for each z/OS user.
- **(c) No other way to the agent.** Reads are refused while the agent's network rule is off or admits other namespaces.
  No Route reaches the agent ([ADR-0018](0018-retire-operator-console.md)). While reads are on, the platform's
  monitoring does not reach the agent, because the port with the metrics also serves the chat (2026-11-28); inside the
  namespace they stay available.
- Open WebUI admins are bound by the premise and by the site's rule not to share chats that hold a read.
- **(d) Audit tag.** All people share one z/OS user and one address, so z/OS's own records cannot tell them apart. The
  docs Pipe therefore sends a keyed hash of the Open WebUI user ID. The agent logs it with the request, tool, name,
  outcome and size. It permits nothing. Without a usable key or a user ID the Pipe sends no question at all.
- **(e) The Pipe's secret** (2026-11-28). The agent's chat routes ask for no login, so any pod of the namespace could
  cause a read that belongs to nobody. A read therefore needs a secret that the docs Pipe holds, and exactly one
  well-formed tag. A request without them is answered as at a site without reads, and nothing is logged: such a caller
  is not entitled to learn that a read was possible. With tool research on, that mode's secret stands in its place
  (ADR-0017 D4).

*Refused:* the user's verified token in place of the tag (it would change [ADR-0010](0010-team-tools-on-open-webui.md));
the request's ID alone; admitting other namespaces during the pilot.

### D4. z/OS itself enforces read-only, and the bridge is one small workload with one address

Where the control lies, and how the bridge is reached (last changed 2026-12-26).

- **z/OS decides.** The site gives the user read access to the listed data sets and nothing wider, or, where the security
  product decides alone, to what the groups may read; and no right to submit a job or to write over FTP. It records that before the pilot. The bridge's fixed set of commands and its lists
  are a second line of defence, not the control.
- **One exception:** the user of a connector with a `jobs` block (ADR-0027) may submit, and write under one path. That
  its read tools use neither rests on the bridge's code alone.
- **Before the job tools** the site (1) blocks job submission over FTP for this user (RACF example: `JESJOBS` profiles
  and the `FTCHKCMD` exit), and (2) sets `JESINTERFACELEVEL=2` with rules that open only the spool of the approved job
  names and owners (RACF example: `JESSPOOL` profiles, never `JESSPOOL *`).
- **One workload of its own** in the cluster. Only the agent's pods reach it, and they also present a bearer secret.
  Without both, deploy refuses it.
- **One source address.** A cluster admin creates one `EgressIP` for the bridge's pods only (label `app: rag-mcp-ftp`),
  and the site's security product binds the z/OS user to it. So a captured password cannot log on from elsewhere. The
  chart does not make this cluster-wide object. FTP runs in passive mode, and the network rule admits the cluster's DNS
  and the one z/OS address.

*Refused:* a bridge outside the cluster; one address for the whole namespace; the network rule without the bearer.

<a id="amendment-proposed-2026-12-11-worker-node-addresses-as-a-second-source-address-topology"></a>
#### Worker-node addresses as a second topology (proposed)

For a site that cannot get an address for the bridge. The site then permits the z/OS user from the addresses of the
worker nodes on which the bridge may run, and `ZOS_BRIDGE_NODES` can pin the bridge to a few of them. An `EgressIP`
stays recommended ([both side by side](../deploy.md#zos-source-address)).

- **What it gives up:** the address no longer identifies the bridge. A captured password can be used from every workload
  on a permitted node, and each of them can try a logon at the z/OS FTP ports with any user. Where a range is permitted,
  a node added later is admitted without a record here and without a new acceptance.
- **Who accepts it:** the site's security owner, in writing and with the addresses, before the first live read. For a
  range the acceptance also names the range and who reviews nodes that are added. The platform owner confirms the
  addresses, and records them again when a node is added, replaced or gets another address.

*Refused:* one address for the namespace (it needs the same allocation); a pod on the host's network (a change of
privilege).

<a id="amendment-proposed-2026-12-24-several-zos-systems"></a>
#### Several z/OS systems

A site with several systems has a user for each, and `SYS1.PARMLIB` is another data set on each. An answer that does not
say where it read is then wrong without looking so (2026-12-25; off without `ZOS_SYSTEMS_FILE`).

1. **One connector for each z/OS user:** the bridge again, with its own workload, network rule, Secret and bearer. No
   password is held by two processes, except for the moment in which an entry is renamed or a site moves between the
   single keys and the file; and one leaked bearer opens one connector.
2. **Only the security product's profile of that user decides what is read,** never a list of this product, so that the
   two cannot conflict. A hint of the site changes what the model is told and refuses nothing. The product still decides
   which groups may use a connector.
3. An entry may name several systems when they share a catalog and a security database, and several entries may name one
   system (item 8).
4. The connector's tools only read. Jobs on a test system take a second way that the tools cannot reach, and their user
   needs more rights than reading (ADR-0027).
5. Every name carries its system, from the check of a request to the audit line (`SYSA:SYS1.PARMLIB(IEASYS00)`). "Not
   found" is said of that system only. When the question named none, the agent looks on the user's other connectors too
   ([rule](0017-tool-directed-research.md#proposed-amendment-2026-12-24-the-system-of-a-zos-read)). It marks these calls, and a connector
   refuses one with `not_asked` once half of its limit on refused names is used, for the person or for all (2026-12-29). So 2 of 4 names of
   a person and 6 of 12 of all stay for what somebody asked for there. A name that nobody gave is marked in the same way
   (ADR-0017 S57, proposed).
6. A call names its system, and a connector refuses a call for another one before any logon.
7. A refused logon stops its own connector only. Deploy asks the running connectors first, and refuses to start a pod
   with a password that was refused and not changed since ([the check](../deploy.md#zos-logon-stop)).
8. **Several accounts on one system** (2026-12-26). Teams that share a system each have a z/OS user there, with its own rights
   and work path. The user's groups choose the entry. Who may use one gets that one and does not learn that there are others.
   Who may use several, as a member of two teams or an admin, is asked: neither code nor the model guesses.
9. An account has the name of its entry, `SYST as pay`, and only who has several sees it. `SYSTEM:NAME` does not carry it: a
   data set is the same one for every account.
10. What one account has read is not used again for another. A task goes on with the account with which it began, or not at all.
    A chat lists its reads without the account, so they count only while one entry has the system, whichever account made them
    (proposed 2026-12-26).
11. The work paths of two entries for one system lie apart, neither in the other, because a z/OS user may change and delete all
    that stands under its path. Validation refuses the file where a name or an address shows that both reach one system.

The product cannot prove that an entry's host is the system that it names; the operator does, with the site check. All
connectors share one label, so one `EgressIP` on it is one address for all their users.

*Refused:* one bridge with several passwords (a fault or a leak would open all systems); a system that the model names
against the question (a wrong guess reads the wrong one and looks right); a limit of its own for the looks on other systems (the
security product counts all refused names together); a name without its system where only one is meant (the
chat's next question may mean another).

*Refused for the entries:* an account that the model chooses (nobody would see with whose rights it acts); a
title for an account (the site has named its entry); a list of names in the entry (item 2); keeping the count of refused
logons on a volume (one more thing to lose, and a corrected password would need a second step).

### D5. The transport is pinned, and nothing falls back

How a password and a text cross the network (last changed 2026-12-24).

- **Plain FTP** needs the site security owner's written acceptance before the first live read. The remaining risk: the
  user's password and the text that is read cross the network in clear text. What bounds it: the user only reads, and
  only what every person of the groups may read (more with a `jobs` block, D4); it is bound to the bridge's address; the
  site changes the password regularly.
- **FTPS,** where the site has TLS, checks the certificate against the site's authority and the host's name. A check
  that fails ends the call.
- **No fallback from FTPS to plain FTP.** An attacker on the path can make the offer of TLS fail, so a fallback would be
  plain FTP that looks like FTPS.

<a id="amendment-proposed-2026-12-24-reading-over-zosmf"></a>
#### Reading over z/OSMF

FTP gives listings that must be parsed, needs a range of ports, and logs on for every call. z/OSMF, a part of z/OS,
answers the same questions over HTTPS on one port. An entry of the systems file chooses it with `connection: zosmf`
(2026-12-25); the default is `ftp`.

1. Only the connection changes. Policy, limits, screening, frames and audit stay one code above both. It only reads;
   jobs over the same connection are an amendment of [ADR-0027](0027-jobs-on-a-test-system.md) (proposed).
2. TLS always, with authority and name checked. There is no plain mode and no switch for one, and a redirect is not
   followed.
3. One logon serves all calls of the process. The password goes to the logon address and into no other request, log or
   error. Every answer without a token, except 503, stops further logons, and D9 counts both connections together. A token that is refused right
   after its logon brings no second logon in that call.
4. Nothing is recalled from migration.
5. An answer counts only when it proves itself, by its status, kind of content and documented shape. Doubt is a failed
   request, never "not found". A text whose end is not proven is shown as cut.

It was written from IBM's books and tested with a stand-in, never with a real z/OSMF. So a site begins with a test
system and the [site check](../deploy.md#zosmf).

*Refused:* the password in every request (each is a logon that can count); a switch for unverified certificates; trying
FTP when z/OSMF fails (a second logon, and an answer nobody expects); a list of ours for data sets or jobs (the security
product decides alone); a second copy of the policy (two would drift apart).

### D6. What was read goes to the model and the user's chat, and nowhere else (Option 7A)

What happens to a text of z/OS (last changed 2026-12-26).

- **Bounds.** Text only, with a limit of 256 KiB by default; an answer says when it was reached. Of a long job log the
  start and the end are kept. A load module is transferred as bytes, and only the text made of it leaves the bridge
  (2026-12-26, [ADR-0030](0030-program-reader.md)).
- **Screened** before it reaches the prompt: control characters, and text shaped like a password or a private key, also
  where a log was cut.
- **Framed** as data that nobody vouches for, with a mark of its own. It never supports a citation of a manual. Every
  outcome other than a complete read is stated in the answer.
- **Where it may live:** in the prompt, and in the user's Open WebUI chat until that chat is purged, 30 days after
  its last change (ADR-0007 S1 to S4; another time is only proposed there). Never in Qdrant, logs, traces or the feedback
  store, and nothing is cached across requests. *Accepted 2026-12-28:* also on the claim of the goals' worker, until the
  task goes ([ADR-0029](0029-goals.md), decision 11).
- **What people do with it.** The rule binds what product code writes. A person may take a [state-of-play
  draft](../agent.md#state-of-play) to the site's repository, and it may quote an earlier answer (2026-12-10). The mode
  refuses a chat that holds a read, unless `STATE_OF_PLAY_ZOS_STRIP_ENABLED` is on. Its condition: every reader of that
  repository may read the permitted libraries.
- **Ratings.** A turn that read z/OS, or whose chat holds a read, writes no answer record and shows no answer reference.
  All other turns keep both. One limit: while reads are off or the Pipe's secret is being changed, a later turn of such a
  chat gets no mark; once the marked turns have left the request, its answer can reach the feedback store. For the turns without a record, improvement rests on telemetry without content and on cases
  that people write from their chats.
- **With `FEEDBACK_LIVE_AND_FAILED_ENABLED`** (off, 2026-12-23) such a turn does write a record with its answer, and an
  answer can quote what was read. The reading itself still never enters the store. The default export, the only one for
  the coding agents' machine, leaves these records out ([ADR-0005](0005-answer-feedback-data-boundary.md)).

*Refused:* ratings off for everybody during the pilot; keeping such ratings inside the cluster only (7C), or exporting
them (7B, a change of ADR-0011). The last two may come back when ratings lead to cases that can be replayed.

### D7. The bridge registers only approved tools (Option 4A)

`ZOS_READ_ENABLED_TOOLS` selects from the operations of D1; unset, it is `dataset_read` alone. It can never add another
operation, and a call to a tool that is not registered fails.

### D8. The way to the first live read

What a site does before anybody reads (last changed 2026-12-25). The steps are in
[deploy.md](../deploy.md#zos-read-deploy).

- **(a) Purpose:** "explain the site's actual PARMLIB, PROCLIB and JCL members with the manuals", and the team's job
  logs once they are added.
- **(b) Approvals:** the owner of the source approves in writing what may be read, the lists and the transport. The
  platform team gives the address, the security team binds the user to it, and the firewall is opened.
- **(c) Order:** the probe that does not log on, the site check, a dry run that plans and reads nothing, then one live
  read of a permitted member on a test system. Only IDs, outcome and size are recorded.
- **(d) The site check** logs on at most once in each run (the maintainer, 2026-11-22) and never tries again by itself, because every refused logon
  counts towards a suspension of the user. Run it again only after the cause is fixed. It writes nothing on z/OS, and
  its receipt holds no text, name or address. Exit code 0: no check failed; 1: one failed; 2: refused to start; 3:
  stopped by an unexpected error, with the finished checks kept.
  With a data set, a library and a job in one run z/OS can refuse four commands in the one session, so the steps ask for
  the job in a run of its own (proposed 2026-12-26).

| Check | What it shows |
|---|---|
| `zos.tls`, `zos.logon`, `zos.passive_data` | TLS was verified (`inconclusive` with accepted plain FTP), the logon, and a data connection through the passive ports |
| `zos.site_*`, `zos.jes_site_*` | the server took the settings for text. One that it did not take costs room, not safety |
| `zos.stat_sbdataconn`, `zos.dataset_read_ascii` | the code page for `ZOS_FTP_ENCODING`, and that a read gives readable text |
| `zos.jes_filters`, `zos.jes_interface_level2`, `zos.jes_spool_mapping` | the job filters are in force, JES lists at level 2, and a listed log is that log |

The job tools wait until `zos.jes_interface_level2` and `zos.jes_spool_mapping` pass and the site has recorded both
steps of D4.

**What only the first use at a site shows,** because the books do not say it: how the entry of a migrated data set
looks, and that listing it recalls nothing; the reply when nothing fits a pattern; how much text arrives in the time for
one read, and whether a long job log arrives with its first and last lines; whether JES lists a log's size in bytes;
whether line numbers agree with ISPF for a data set with carriage control.

<a id="amendment-proposed-2026-12-22-a-refused-logon-stops-all-logons"></a>
### D9. A refused logon stops all logons

Everybody reads with one z/OS user, and a security product suspends a user after a few refused passwords. Accepted in
2026-11: after a refusal the bridge stops until an operator acts or a pause has passed. **Proposed 2026-12-22 and
built:** time never starts the logons again.

1. After one refused logon none is sent until an operator acts.
2. Every reply to the user name or password other than success is a refusal, except `421` (service not available). The
   replies do not tell a wrong password from an address that is not permitted.
3. A logon without a recorded answer counts half, so the second in a row stops the logons. One lost connection does not.
4. Each logon is counted before it is sent. The count outlives a restart of the container, and the site check shares it.
5. The stop is visible: the pod is not Ready, and its log names the cause.

So one pod sends a wrong password twice at most, the site check included. A new pod starts at zero, because a count that
outlives the pod needs a volume or a cluster permission, and the bridge has neither on purpose. What an operator does is
in [deploy.md](../deploy.md#zos-logon-stop).

With the pause, one more logon went through every 15 minutes, so a wrong password and people who kept asking led to a
suspended user.

*Refused:* a longer pause (it only spreads the refusals); one automatic second attempt (it can only succeed when
somebody acted, and that person can start the logons); a digest of the password, so that a new one starts the logons by
itself (a short password can be found from its digest).

An investigation (ADR-0017 S50) ends at the first refused logon, for all its sources, and after two refused names in
libraries that it had not read (2026-12-24). With several connectors only the refusal of the last one ends it
(proposed).

## Guarantees

What holds, what it rests on, and who can change that.

| Guarantee | Rests on | Who can change that |
|---|---|---|
| G1. Only what the site permits is read, by its exact name | D2: the lists, or the security product; the checks of a name's form | the operator; the security team; for a listed library also whoever can add a member to it on z/OS |
| G2. Nobody gets what they could not read themselves | E3 and D3 (b), (c) and (e); the bearer; the user's scope and its binding to one address | the identity team, the operator, cluster admins, the security team. After a group is taken away an open session lasts up to 8 hours |
| G3. These operations write and submit nothing | the site's rules for the z/OS user; the bridge's fixed commands are not the control. With a `jobs` block that user may write and submit, and only the bridge's code holds | the site's security owner; a release |
| G4. What was read stays out of logs, telemetry, Qdrant, the feedback store and the export for the coding agents' machine | D6, as far as product code writes them. With `FEEDBACK_LIVE_AND_FAILED_ENABLED` the store holds answers that may quote a read | a release; a person may commit a draft that quotes an answer |
| G5. The bridge has one source address and uses passive mode | the `EgressIP`, the network rule, the firewall. With node addresses (proposed): the permitted nodes | cluster admins, namespace admins, the site's network and security teams |
| With several systems: an answer never reads on another system than the one it names | D4, items 5 and 6 | the operator, with an entry whose host is not the system it names |
| With several systems: a system or an account that a user's groups do not permit is neither used nor shown, and one of several accounts is used only once the user has named it | the [choice of the systems](../agent.md#several-zos-systems) from the user's groups | the operator, with a hint, which all groups of its entry see |

## What this record changes in others

| Record | Before | Now |
|---|---|---|
| ADR-0003 decision 2 | only `job_status` approved | the operations of D1, for this pilot |
| ADR-0003 decision 3, and what it requires of the way to an answer | the agent checks each caller's right to a target | the lists or the security product (D2), and E3 |
| ADR-0003 decision 6 | the outcomes and their codes | adds a refused logon (D9), `no_target` for a library without a member, and (proposed) a data set that is not on disk or not text (D2) |
| ADR-0003 decision 8 | plain FTP is a recorded risk | D5 |
| ADR-0003, security boundary | an audit line without a user; the agent's list of tools is the bridge's | adds the audit tag and the target's name; the bridge registers what D7 selects |
| ADR-0003, reactivation gate | | D8 states it for this pilot |
| ADR-0011, matrix and shared credentials, z/OS | a shared credential does not qualify | E3, for this pilot only. Improvement agents still get nothing |
| ADR-0005 | chats hold questions, answers, excerpts and Team models' tool output; every answer is recorded | chats may also hold z/OS text; D6 says which turns are recorded |
| [ADR-0007](0007-open-webui-docs-front-end.md) V2 and R3 | the Pipe takes no user, and users are anonymous to the agent | the Pipe reads the user ID to make the audit tag, and for the user's groups (ADR-0017 G10). That is safe only while E3 holds |

ADR-0003 decisions 1, 4, 5, 7 and 9 stand. ADR-0017 changes D1, D3 and D6 for its own stage.

The draft's seven open points were decided on 2026-11-21, all but 4 and 7 as the draft recommended: 1 in D3(d), 2 and
the source address (Option A) in D4, 3 in D2 (the members of a library), 4 in D2 and D7, 5 in D5, 6 in D3(c), 7 in D6.

## Later

- **Each person's own access** through PassTickets stays the aim; they also shorten the time in which a captured
  password is of use. It needs groups and an audience in the user's token, a set-up in the security product and, for a
  Team model, a change of ADR-0003. First check how the site's product treats a PassTicket that is used twice or late.
- **FTPS or AT-TLS at the site;** the pilot then moves to verified FTPS.

## Consequences

- People get answers that quote the site's own members beside the manuals.
- The pilot rests on a premise that the repository cannot check. Its guards catch only groups that are missing and ways
  to the agent that are open.
- A site provides: the address and the user's binding to it; the Secrets for the z/OS user, the bearer, the audit key,
  the Pipe's secret and the statement of the groups (with a systems file the first two for each entry); the certificate
  authority when FTPS is used; the lists or the word `security-product`; the groups, the code page and the accepted
  transport.
