"""The words about what was read once and is kept with its goal (goals/copies.py), for the model and for its user. Proposed 2026-12-27, and used only where
the key keep_reads is on. They do not stand in `texts`, because the door takes no word that stands there for a secret: there they would change what it
hides where the key is off.
"""

from __future__ import annotations

from typing import Final

KEEPS: Final = ("What you read of a file is kept with this goal: of a data set or member, a program, a GitLab file, and the log of a job that has ended. A long one "
                "shows its first part. For more of it call the same tool for the same file again, with find or from_line: what is kept answers, without a "
                "new read, and says when it was read. Give fresh: true when you need the file as it is now, such as when the user says that it has changed. "
                "After a test run the files of z/OS are read anew without that. Lists, the state of jobs and searches are always read anew.")
FIND: Final = "1 to 3 plain texts of 2 to 64 characters: shows the lines that hold one of them, with the 3 lines before and after"
FROM_LINE: Final = "the first line to show, or to look at with find"
FRESH: Final = "true: read the file as it is now, not what was kept"
KEEP_USAGE: Final = ('Not read: beside its own arguments {tool} takes "find", a list of 1 to 3 plain texts of 2 to 64 characters, "from_line", a whole number from 1, '
                     'and "fresh", true or false.')
FROM_KEPT: Final = "Not read again: this is what was read at {at}, {age} ago{since}. "
WROTE_SINCE: Final = ", and the user has written since then"
LINES: Final = "[lines {first} to {last}]"
LINE_CUT: Final = "[... characters {first} to {last} of {n}]"
HAS_LINES: Final = "Lines {first} to {last} are here. To see others call again with from_line, or with find for a text."
GO_ON_FROM: Final = "It goes on with from_line {line}."
PAST_END: Final = "What came of the file ends with line {last}."
HITS: Final = "Lines that hold it, from line {first} to {last}: {n}."
HITS_LEFT: Final = "Not shown: {n} of them. The next is line {line}."
ONLY_PART: Final = "Only a part of the file came, so what is not here may stand in the rest."
READ_ON: Final = "The rest is read when you call again with {how}."
NOT_ENDED: Final = "(Not kept, because this log does not show that its job has ended: each call reads it anew.)"
TOO_LARGE: Final = "(Not kept, because it is too large or this goal keeps too much already: each call reads it anew.)"
IS_KEPT: Final = "; kept, lines {first} to {last}"
LOOKED_AGAIN: Final = "{source}, looked at again in what was kept, without a new read:"
AGAIN: Final = "{what}, as read {at}"
LOOKED: Final = "looked again, without a new read, at what was read {at}"
