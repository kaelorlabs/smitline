"""When a phone call is over: both sides are done, the line is quiet, and nobody has hung up.

The backend's end_call ends most calls. When it does not come, the call stayed open unless the voice
had said one of a list of English goodbyes: after a French "Merci, au revoir" on both sides the line
was quiet for 14 seconds, and then the voice asked whether they were still there (simulated call,
2026-12-26). The same list took "I'll take care of it" for a goodbye. So once the line is quiet, the
model that tells a person from a hold queue (hold_judge.py) is asked whether the call is over, in any
language: once for each thing said. The list still counts when it is not sure or cannot answer, and
at voicemails.
"""
import asyncio
from collections import deque
import time

from hold_judge import LEANS, SURE
from meeting_lifecycle import GOODBYE_QUIET_SECONDS, only_closing, says_goodbye

GOODBYE_POLL = 0.1
# Whether the call is over is asked after this much quiet, so the answer is there in time.
OVER_ASK_SECONDS = 0.7
# A call that is probably over ends after this much quiet, and one with no answer by then goes by the
# list of goodbyes.
OVER_LATE_SECONDS = 3.0
# Someone who goes on this soon after their last word is still in the same sentence, whoever talked in
# between. A quick answer to what was said in between comes later than that.
SAME_BREATH_MS = 500
TURNS_KEPT = 12


class Turns:
    """What was said lately, in whole turns. When both talk at once, as people do in their goodbyes,
    their words come in turn and in pieces ("Bye", "Bye-b", "now", "ye."): asked about those, the
    judge was 2% sure that the call was over, and 88% about the same words whole."""

    def __init__(self):
        self._turns = deque(maxlen=TURNS_KEPT)  # [speaker, text, start, end]

    def add(self, speaker, text, start=None, end=None):
        """`start` and `end`: when it was said, in ms on the call's clock (start_ms and end_ms of the
        voice's events). Without them, what comes later was said later."""
        mine = next((turn for turn in list(self._turns)[-2:] if turn[0] == speaker), None)
        if mine is not None and (mine is self._turns[-1] or self._soon(mine[3], start)):
            mine[1] += text
            mine[3] = end
        else:
            self._turns.append([speaker, text, start, end])

    @staticmethod
    def _soon(before, after):
        return before is not None and after is not None and abs(after - before) < SAME_BREATH_MS

    def lines(self):
        """[(speaker, text)], most recent last. What they said while the voice was talking comes
        after it: the voice has not answered that yet."""
        turns = list(self._turns)
        if len(turns) > 1 and (turns[-2][0], turns[-1][0]) == ('other', 'agent'):
            theirs, ours = turns[-2:]
            if self._soon(theirs[3], ours[3]) and ours[2] is not None and theirs[3] > ours[2]:
                turns[-2:] = [ours, theirs]
        return [(speaker, ' '.join(text.split())) for speaker, text, _start, _end in turns]


class GoodbyeMixin:
    """Hangs up a PhoneSession once the goodbyes have been said."""

    def _init_goodbye(self):
        self._goodbye_watch = None
        self._said_after_goodbye = ''  # in a meeting (dial_in.py)
        self._turns = Turns()
        self._words_said = 0           # by either side: an answer counts for the words it was about
        self._over = (None, None)      # (words said, how sure it is that the call was over then)

    def _goodbye_words(self, source, delta, start=None, end=None):
        """Something was said, by either side: see whether it was the last of it."""
        self._turns.add(source, delta, start, end)
        self._words_said += 1
        if not self.answers_all:  # a meeting joined by phone: dial_in.py decides, after a goodbye
            if source == 'other':
                if self._goodbye_watch is not None:
                    self._said_after_goodbye += delta
            elif says_goodbye(self._agent_latest):
                self._watch_goodbye()
            return
        if self._agent_latest:
            self._watch_goodbye()

    def _watch_goodbye(self):
        if self._machine_on and not self.voicemail_heard:
            return  # nobody has answered yet: a goodbye to a recording ends nothing
        if self._hanging_up or (self._goodbye_watch is not None and not self._goodbye_watch.done()):
            return
        if not self.answers_all:
            self._said_after_goodbye = ''
        self._goodbye_watch = self._spawn(self._after_goodbye())

    def _goodbyes_by_words(self):
        """The voice ended with an English goodbye, and they said no more than thanks or bye."""
        lines = self._turns.lines()
        after = lines.pop()[1] if lines and lines[-1][0] == 'other' else ''
        return bool(lines) and says_goodbye(lines[-1][1]) and only_closing(after)

    def _sureness(self, answer):
        """How sure it is that the call is over, given the judge's answer (None: it had none)."""
        if not self._goodbyes_by_words():
            return answer or 0.0
        if answer is None:
            return 1.0
        return answer if answer <= -SURE else max(answer, LEANS)

    def _call_over(self):
        """Whether both are done, as far as is known by now."""
        words, over = self._over
        if over is None or words != self._words_said:
            return self._goodbyes_by_words()
        return over >= LEANS

    async def _after_goodbye(self):
        """Once what was said has been heard and nobody has said anything for GOODBYE_QUIET_SECONDS
        (OVER_LATE_SECONDS when the call is only probably over), hang up, without waiting for the
        backend's end_call. Anything said meanwhile is asked about anew, and a call that is not over
        goes on."""
        quiet_since = asked = asking = None
        try:
            while not self.finished.is_set() and not self._hanging_up:
                await asyncio.sleep(GOODBYE_POLL)
                if self._not_talking_now() or (self._machine_on and not self.voicemail_heard):
                    return  # a menu, a hold, the owner's phone rings: the next words start this again
                if self._agent_speaking() or self._other_speaking():
                    quiet_since = None
                    continue
                now = time.monotonic()
                quiet_since = quiet_since or now
                quiet = now - quiet_since
                # Someone who has not said a word is not asked about: nobody can be done with them.
                asks = self.heard_other.is_set() and not self.voicemail_heard
                answer, judge = None, self._hold_judge() if asks else None
                if judge is not None:
                    if asked != self._words_said:
                        if asking is not None:
                            asking.cancel()
                        asking = None
                        if quiet < OVER_ASK_SECONDS:
                            continue
                        asked, asking = self._words_said, self._spawn(judge.is_over(self._turns.lines()))
                    if asking.done():
                        answer = asking.result()
                        self._over = (asked, self._sureness(answer))
                    elif quiet < OVER_LATE_SECONDS:
                        continue
                over = self._sureness(answer)
                if over < LEANS:
                    return  # the next words start this again
                if quiet >= (GOODBYE_QUIET_SECONDS if over >= SURE else OVER_LATE_SECONDS):
                    self.ctx.event('call.goodbye_hangup')
                    self._start_hangup('hangup')
                    return
        finally:
            if asking is not None and not asking.done():
                asking.cancel()
