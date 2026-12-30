"""How long someone on a phone call waits for the voice, and what happens when it does not answer.

GPT-Live decides by itself when to speak, and sends nothing when it decides not to. On a real call
(2026-12-25) a person said a few words the voice could make nothing of, and it was silent for 12
seconds, until the check on a quiet line had it ask whether they were still there. They hung up. So
Smitline times every reply, and when a person has finished and nothing comes for a long while, it tells
the voice that they are waiting: once for each thing they say, and never at a menu, on hold, at a
voicemail, while the owner's phone rings, or after a goodbye, where being quiet is right.

That note is a net under a voice that stays silent, not a nudge for one that is slow. The first one
came after 2 seconds and said what to say: on a real call (2026-12-28) it reached a voice that was
just starting to answer clear words, which then said it had not caught them and asked its question
again. Left alone, the voice starts within 2 or 3 seconds, now and then after 4 or 5; one still silent
after that stayed silent in every simulated call. So the note comes late, says only that they are
waiting, never comes once the voice has started, and goes as silent context: OpenAI's guides say that
an appended instruction can interrupt speech in progress, and one was answered out loud.
"""
# Prompt text here follows the note at the top of phone_prompts.py: general behavior, never one example.
import asyncio
import logging
import time

import ops_log

log = logging.getLogger('smitline.calls')

# A person who has been quiet this long, with not a word or a sound from the voice since, is waiting
# for it, and it will not answer by itself.
ANSWER_DUE_SECONDS = 5.0
ANSWER_POLL = 0.1
# Whose turn it is (hold_judge.TURN_QUESTION) is asked this long before: someone who thinks aloud, or
# asked for a moment, is left alone.
TURN_CHECK_AHEAD = 0.7
# When whose turn it is cannot be told, the voice gets this long. The check on a quiet line comes
# later still (phone_line.SILENCE_PROMPT_SECONDS), so a voice told here has answered by then.
ANSWER_UNSURE_SECONDS = 8.0
# Sound on the line counts as them still talking for this long after their last words. Longer than
# that with no new words is noise, and their words say when they stopped.
STILL_TALKING_SECONDS = 4.0
# A reply this late is an event of the call and a warning in the log.
SLOW_REPLY_SECONDS = 5.0
# A transcript arrives about a second after the words were said.
WORDS_LAG = 1.0
# A reply's time counts without words of theirs only when it comes this soon: their words may still
# be on the way. A later one with no words answered a cough or a passing car.
WORDLESS_REPLY_SECONDS = 2.0

# Sent as silent context (session.thinking.append): it says what is so, and what to say is the voice's.
ANSWER_CUE = 'They have finished talking and are waiting for your reply.'


def answer_cue():
    return ANSWER_CUE


class ReplyMixin:
    """Reply times for PhoneSession, and the cue when none comes."""

    # Whether what the other side says is said to the voice. In a meeting most of it is not.
    answers_all = True

    def _init_reply(self):
        self._awaiting_reply_since = None  # their last word, until the voice answers it
        self._reply_times = []             # ms, from their last word to the voice's first sound
        self._answer_task = None
        self._line_kind = (None, 0.0, 0.0)  # what the last words came from, how sure, and when
        self._cues = 0

    # Timing -------------------------------------------------------------------------------

    def _they_finished(self, at):
        """Heard on the line: they stopped talking at `at`. The reply is timed from here, not from
        when the quiet after it was long enough to call the turn over."""
        self._awaiting_reply_since = at

    def _voice_replied(self, now):
        """The voice makes a sound (its streamed silence is not one)."""
        since, self._awaiting_reply_since = self._awaiting_reply_since, None
        if since is None:
            return
        waited = now - since
        # A cough or a passing car is no turn: a late reply counts only when there were words.
        if waited > WORDLESS_REPLY_SECONDS and (self._other_spoke_at or 0.0) < since - WORDS_LAG:
            return
        self._reply_times.append(int(waited * 1000))
        if waited >= SLOW_REPLY_SECONDS and not self._nobody_waits():
            self._slow_reply(waited, answered=True)

    def _reply_never_came(self, now):
        """The call is over. Were they still waiting to be answered?"""
        since, self._awaiting_reply_since = self._awaiting_reply_since, None
        if (since is None or now - since < SLOW_REPLY_SECONDS or self._nobody_waits()
                or (self._other_spoke_at or 0.0) < since - WORDS_LAG):
            return
        self._slow_reply(now - since, answered=False)

    def _slow_reply(self, waited, *, answered):
        waited = int(waited * 1000)
        self.ctx.event('call.slow_reply', waitedMs=waited, answered=answered)
        ops_log.event(log, logging.WARNING, 'slow reply', callId=self.ctx.call_id, waitedMs=waited,
                      answered=answered)

    # The cue ------------------------------------------------------------------------------

    def _nobody_waits(self):
        return self._quiet_is_right() or self._call_over()

    def _quiet_is_right(self):
        """Whether the voice has a reason to say nothing: no person is waiting for it to talk."""
        return bool(self._machine_on or self.voicemail_heard or self._pending_hangup is not None
                    or self._not_talking_now())

    def _not_talking_now(self):
        """The call is not between the voice and whoever answered: a menu, a hold, the owner."""
        return bool(
            not self.answers_all or self.asleep or self._hanging_up or self.keying
            or (self.at_menu and not self._opening_cut)
            or self.holdbook.on_hold or self._waking is not None
            or (self.owner_leg or {}).get('state') in ('ringing', 'answering', 'connected'))

    def _voice_began(self, since):
        """Whether the voice has started on its turn since `since`. GPT-Live has no event for the start
        of a turn: the first word of its transcript is the earliest sign, a moment before its sound."""
        return any(at is not None and at >= since for at in (self._words_out_at, self._speech_out_at))

    def _answer_soon(self):
        """They said something: see that it is answered."""
        if not self.answers_all:
            return
        if self._answer_task is not None and not self._answer_task.done():
            self._answer_task.cancel()  # they talk on: timed from their last words
        self._answer_task = self._spawn(self._answer_due(time.monotonic()))

    async def _whose_turn(self):
        """'assistant' when they are waiting for the voice; None when that could not be told."""
        judge = self._hold_judge()
        if judge is None:
            return None
        earlier = [(entry.get('speaker'), entry.get('text')) for entry in self.ctx.transcript[-12:]
                   if entry.get('speaker') in ('agent', 'other')]
        while earlier and earlier[-1][0] == 'other':  # a line already: part of what they just said
            earlier.pop()
        return await judge.whose_turn(earlier, ' '.join(self._other_turn.split()))

    async def _answer_due(self, heard):
        turn = None  # whose it is, being asked
        try:
            while self.live is not None and not self.finished.is_set() and not self._quiet_is_right():
                now = time.monotonic()
                # On a line too noisy to hear them stop, their words say when they did.
                since = max(self._awaiting_reply_since or 0.0, heard - WORDS_LAG)
                if self._voice_began(since):
                    return  # it answers: nothing is sent to a voice that has started
                # They talked over the hello: a new one is seen to first (phone_menu.py), and the voice
                # gets as long from when it was last asked for that.
                hello = self._opening_cut or self._hello_coming()
                quiet = now - max(since, self._hello_asked_at)
                talking = self.detector.speaking and now - heard < STILL_TALKING_SECONDS
                judging = bool(self._unjudged) or (self._judge_timer is not None
                                                   and not self._judge_timer.done())
                # Goodbyes need no answer: the call ends (phone_goodbye.py), unless it is not over.
                if not talking and not judging and not hello and not self._call_over():
                    if turn is None and quiet >= ANSWER_DUE_SECONDS - TURN_CHECK_AHEAD:
                        turn = self._spawn(self._whose_turn())
                    asked = turn is not None and turn.done()
                    if asked and turn.result() in ('them', 'nobody'):
                        self._awaiting_reply_since = None  # so nor is a reply late
                        return
                    theirs = asked and turn.result()  # they are waiting for the voice
                    if quiet >= (ANSWER_DUE_SECONDS if theirs else ANSWER_UNSURE_SECONDS):
                        break
                await asyncio.sleep(ANSWER_POLL)
            else:
                return
        finally:
            if turn is not None and not turn.done():
                turn.cancel()
        kind, confidence, at = self._line_kind
        if at >= heard - WORDS_LAG:
            from hold_judge import SURE
            if kind in ('hold', 'menu') or (kind == 'other' and confidence >= SURE):
                self._awaiting_reply_since = None
                return  # a recording: it is not waiting for anyone
        self._cues += 1
        self.ctx.event('call.reply_cued', waitedMs=int((now - since) * 1000))
        await self.live.append('session.thinking.append', answer_cue())
