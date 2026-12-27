"""The limits of a goal, each a named setting (ADR-0029). Proposed values, to be adjusted once real goals were measured."""

from __future__ import annotations

from dataclasses import dataclass

WINDOW = 262_144
ANSWER_TOKENS = 32_000  # about 3,000 lines of a program, besides what the model needs to think
SUMMARY_TOKENS = 8_000  # of the model's own summary, besides its thinking
WORDS_TOKENS = 1_000  # for what the loop itself says, and for what an estimate leaves out
NEWEST_TOKENS = 40_000  # of the newest steps, which a compaction leaves word for word
CHARS_A_TOKEN = 2.5  # of listings and programs, which take more tokens than prose


@dataclass(frozen=True, slots=True)
class Limits:
    """Work is counted, not time: a task may wait for a job, for the model or for its user. The first four count for the whole goal."""

    calls: int = 300  # reads, runs and all other calls of tools, over the whole goal
    # Every check takes one for each agreed test (8 to 16 of them, seen so far), and as many are kept for the last check. A model made 25 to 35
    # tries before the first check, and once 94 with one check in between.
    jobs: int = 200
    hand_ins: int = 6  # of files that changed, between two words of its user
    tokens: int = 20_000_000  # sent and answered, over all model calls of the goal
    # Tokens: the model's window, or this much of a larger one; goals.window_tokens in the systems file sets another. What a conversation may
    # hold and what the second writer hears of the site grow with it; one result, the newest steps and what a compaction says of the files do not.
    window: int = WINDOW
    compact_at: int = 0  # tokens at which a compaction comes, if earlier than it must
    thinking: int = 8_192  # tokens that the model gets to think, in each answer
    run_minutes: float = 60.0  # for z/OS to end a run, and to delete what it left; then the task goes on without it, or rests
    look_s: float = 5.0
    tasks_at_once: int = 3  # of all users, one of each
    rights_hours: float = 24.0  # after the user's last order the task rests, because it acts with their rights
    keep_days: int = 30
    # Of what is read once and kept with its task (goals/copies.py), in characters. No connector gives more than the first in one read, and 5 GiB
    # hold some hundred tasks that are full. What is beyond is shown and not kept.
    copy_chars: int = 1_000_000
    copies_chars: int = 10_000_000  # of one task, with those that a later read took the place of

    @property
    def one_result(self) -> int:
        """Characters of one result, and twice that for all of one step; the model asks for the rest by line."""
        return min(self.window, WINDOW, 2 * self.compact_at or WINDOW) * 3 // 20

    @property
    def first_view(self) -> int:
        """Characters that a long text shows at first when it is kept: the rest is looked up."""
        return self.one_result // 3

    @property
    def answer(self) -> int:
        """Tokens of the longest answer."""
        return min(ANSWER_TOKENS + self.thinking, self.window * 3 // 20)

    @property
    def summary(self) -> int:
        """Tokens that are always left for the answer which sums up."""
        return min(SUMMARY_TOKENS + self.thinking, self.window * 3 // 20)

    @property
    def fits(self) -> int:
        """Tokens that a request may hold so that all that can come still fits behind it: the longest answer, the results of its calls, and then the
        request for the summary with its answer."""
        return self.window - self.answer - self.one_result * 4 // 5 - self.summary - WORDS_TOKENS  # 4/5: two results, in tokens

    @property
    def conversation(self) -> int:
        """Tokens after which the conversation is compacted, before the next request."""
        return min(self.compact_at or self.fits, self.fits)

    @property
    def compacted(self) -> int:
        """Tokens that it has at most after that, so that a quarter is free for the next steps: it cannot be full again at once."""
        return self.conversation * 3 // 4

    def agreed(self) -> dict[str, int]:
        """What a proposal names, so that its user agrees to it; a change here reaches only later proposals."""
        return {"calls": self.calls, "jobs": self.jobs}
