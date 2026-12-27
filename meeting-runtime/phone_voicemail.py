"""Calls that leave no message on a voicemail (briefs with leaveVoicemail: false).

A call normally leaves a short message, and hangs up once it has played (phone_line.py). With the
setting off a voicemail hears nothing and is hung up on. What the line says is judged each time it
pauses, for holds and menus (phone_hold.py); whether it is a voicemail is asked in the same request
(hold_judge.VOICEMAIL_QUESTION), in any language. Only a sure answer ends the call: a person, a call
screener and a phone menu must never be hung up on.

The words of an English voicemail prompt ("after the tone") are known before that answer is, so from
then on the voice is not heard, as at a menu. A screener says them too: once it is known to be one,
the voice is heard again, from the first thing it answered.
"""
import asyncio
import time

from meeting_lifecycle import SCREENING_PROMPT, voicemail_prompt


# With no judge to ask, what the words say counts once the line has said nothing more for this long.
UNJUDGED_QUIET = 3.0
# How long a sound on the line puts off the hang-up: the tone, or someone picking up, whose words
# come a moment later and are judged anew.
PICKUP_SECONDS = 2.5
POLL = 0.05
GREETING_CHARS = 1000
# VOICEMAIL_QUESTION's answers for what is on the line instead, in words.
NOT_VOICEMAIL = {'person': 'a person', 'screener': 'an assistant asking who is calling',
                 'menu': 'a phone menu'}


class VoicemailMixin:
    """Leaves no message, for PhoneSession: needs its brief, live, pacer and spawn helpers, and the
    menu and hold mixins'."""

    def _init_voicemail(self):
        self._maybe_voicemail = False  # the voice is not heard until it is known whether it is one
        self._not_one = None           # what the line surely was instead, by its latest words
        self._greeting = ('', 0.0)     # the words judged last, and when the line began to say them

    def leaves_no_message(self):
        return self.voicemail_possible and not self.inbound and not self.brief.leave_voicemail

    def _whole_greeting(self, text):
        """The words to judge: `text`, after those judged last when the line has not begun to talk
        anew since. Its words are written down late and in pieces, and the end of a greeting ("and
        I'll call you back") says little alone. Someone who picks up begins anew, and is judged by
        their own words."""
        said, began = self._greeting
        if not said or began != self._line_began or self._person_on or self._machine_on:
            return text
        return f'{said} {text}'[-GREETING_CHARS:]

    def _suspect_voicemail(self):
        if self._maybe_voicemail or self._hanging_up:
            return
        self._maybe_voicemail = True
        if not self.at_menu:
            self._forget_held()
            self.at_menu = True  # what the voice says from here is kept, not played (phone_menu.py)
        if self.pacer is not None and self.pacer.speech_pending():
            self.pacer.flush()
            self._spawn(self._twilio_send({'event': 'clear'}))
        self._spawn(self._voicemail_unjudged())

    async def _voicemail_judged(self, found, kind, answer, confidence, *, quiet):
        """What the judge made of the line's latest words; True when the call ends here. `found` and
        `kind`: its answer to LINE_QUESTION, and that answer when it was sure. A voicemail is 'other'
        there, so an answer of anything else that is sure, or of a person at all, keeps the call.
        `quiet`: a menu or a hold is on the line, and the voice stays unheard."""
        from hold_judge import SURE
        self._not_one = answer if confidence >= SURE and answer in NOT_VOICEMAIL else None
        if answer is None:
            return False  # it could not be asked: _voicemail_unjudged decides
        if answer == 'voicemail' and confidence >= SURE and found != 'person' and kind in ('other', None):
            self._suspect_voicemail()
            until = time.monotonic() + PICKUP_SECONDS
            while self._other_speaking() and time.monotonic() < until:
                await asyncio.sleep(POLL)  # new words cancel this, and are judged themselves
            self._start_voicemail_hangup('no_message')
            return True
        if self._maybe_voicemail:
            await self._not_voicemail(quiet=quiet or self._opening_cut)
        return False

    def _voicemail_end_asked(self, call):
        """The voice's backend ends the call at a voicemail. It is refused when the line's latest
        words were surely something else."""
        if self._not_one is None or not self.leaves_no_message():
            self._start_voicemail_hangup('voicemail_left')
            return
        self.ctx.event('call.voicemail_end_refused', line=self._not_one)
        if self.live is not None:
            from call_requests import tool_output
            self._spawn(self.live.submit_function_output(call['call_id'], tool_output(
                {'ok': False, 'error': f'That was not a voicemail but {NOT_VOICEMAIL[self._not_one]}. The '
                                       'call goes on: tell the voice assistant to answer.'})))

    async def _not_voicemail(self, *, quiet=False):
        self._maybe_voicemail = False
        self._other_recent = ''  # those words are dealt with
        if not quiet:
            await self._leave_menu(person=True)

    async def _voicemail_unjudged(self):
        """The words decide when nothing else can: the judge is turned off or out of reach, or the
        call's sound does not pass through Smitline (SIP)."""
        while self._maybe_voicemail and not self._hanging_up and not self.finished.is_set():
            await asyncio.sleep(POLL)
            judging = bool(self._unjudged) or (self._judge_timer is not None
                                               and not self._judge_timer.done())
            if (judging or self._other_speaking()
                    or time.monotonic() - (self._other_spoke_at or 0.0) < UNJUDGED_QUIET):
                continue
            if voicemail_prompt(self._other_recent) and not SCREENING_PROMPT.search(self._other_recent):
                self._start_voicemail_hangup('no_message')
            else:
                await self._not_voicemail()
            return
