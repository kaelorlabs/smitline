"""What is talking on the other end of a phone call: a person, a hold queue, a menu, or something
else, judged from the other side's latest words by OpenAI's Decisions API.

In simulated calls GPT-Live never asked its backend to wait on hold, even when told plainly that
only its backend could (it sat through whole queues, paid, and greeted the recordings). So
Smitline does not wait for it: each thing the other side says is judged once they pause, and a
hold queue's announcement ("all of our representatives are busy", "please stay on the line") puts
the call on hold. After the voice is woken, the same question tells a person picking up from the
hold loop's next recording. See phone_hold.py and docs/phone.md#waiting-on-hold.

The Decisions API picks one of fixed choices and says how sure it is, about 10 times faster than
a Responses call, and bills input tokens only: a check of about 230 tokens costs about $0.00002
(gpt-6-luna, $0.10 per million). Tried on 2026-11-11: a queue message, a rep's greeting, a menu
and a French hold message came back hold, person, menu and hold, at 0.89 to 0.97 confidence.
On 2026-12-22 a bank's voice bot ("I understand you're calling about your account, is that
correct?") passed for a person at 0.91 to 0.95; with the voice bots named below it is a menu at 0.96
and up, and people who answer are still people.
"""
# Prompt text here follows the note at the top of phone_prompts.py: general behavior, never one example.
import json


DECISIONS_URL = 'https://api.openai.com/v1/decisions'
HOLD_JUDGE_MODEL = 'gpt-6-luna'
HOLD_JUDGE_TIMEOUT = 8.0
HOLD_JUDGE_LINES = 8
KINDS = ('person', 'hold', 'menu', 'other')
# What the call does with an answer: only one this sure.
SURE = 0.7
LINE_QUESTION = {
    'type': 'choice',
    'name': 'line',
    'instructions': ('The latest words from the other end of a phone call an AI assistant placed. '
                     'What is talking? Judge by what the words are, in any language.'),
    'choices': [
        {'value': 'person', 'description': 'A live person speaking: greeting the caller, asking or '
                                           'answering something, or saying they will be right back. '
                                           'Not a machine that talks like one.'},
        {'value': 'hold', 'description': 'A recording or message meaning the caller is waiting on hold '
                                         'or in a queue (everyone is busy, calls are answered in order, '
                                         'stay on the line, an expected wait), or anyone saying that the '
                                         'caller is being put on hold, or put through to someone.'},
        {'value': 'menu', 'description': 'An automated phone system: a menu reading options or asking '
                                         'the caller to press or say something, or a voice bot (it '
                                         'called itself a voice or virtual assistant earlier on the '
                                         'call, asks for the reason for the call in a few words, gives '
                                         'examples of what to say, or repeats back what it '
                                         'understood).'},
        {'value': 'other', 'description': 'Anything else: a voicemail greeting, a call screener, or '
                                          'words that fit nothing here.'},
    ],
}


def connect_question(who):
    """Asked along with LINE_QUESTION once the assistant has asked a person whether the owner may
    come on the line (connectOwner): the owner's phone rings on their yes, never before."""
    return {
        'type': 'choice',
        'name': 'connect',
        'instructions': (f'The AI assistant has asked the person on the line whether {who}, whom it '
                         'is calling for, may come on the line and talk with them. Going by their '
                         'latest words: did they agree?'),
        'choices': [
            {'value': 'yes', 'description': 'They agreed, or asked for it themselves: yes, sure, go '
                                            'ahead, put them on, I will hold for them.'},
            {'value': 'no', 'description': 'They declined: not now, they cannot talk, they would '
                                           'rather deal with the assistant, or they want to end the '
                                           'call.'},
            {'value': 'unclear', 'description': 'Neither yet: a question, a greeting, something else, '
                                                'or the question has not been put to them yet.'},
        ],
    }


# Asked along with LINE_QUESTION on a call that leaves no message (phone_voicemail.py). A screener and
# a menu talk of tones and messages too, and someone may pick up during the greeting: with "is this a
# voicemail?", their "What?" or "Dana." after one was taken for more of it. Tried on 70 made-up lines in
# several languages (2026-12-26).
VOICEMAIL_QUESTION = {
    'type': 'choice',
    'name': 'voicemail',
    'instructions': ('Do the latest words come from a voicemail that takes a message now? Judge them by '
                     'what they mean, in any language. Someone may pick up during a voicemail greeting, so '
                     'what was said before does not make them a recording.'),
    'choices': [
        {'value': 'voicemail', 'description': 'Yes: a recording has the caller leave a message after '
                                              'the greeting or a tone (it may add what to press when '
                                              'done, or that they will call back), or says that the '
                                              'mailbox is full or not set up.'},
        {'value': 'screener', 'description': 'No: an automated assistant asks who is calling or why, so '
                                             'that it can tell someone who may still answer, or has the '
                                             'caller wait while it checks.'},
        {'value': 'menu', 'description': 'No: a phone system lets the caller choose, and a message is '
                                         'only one of the options, or has the caller wait for someone.'},
        {'value': 'person', 'description': 'No: a live person is talking, also one who offers to take or '
                                           'pass on a message.'},
        {'value': 'unclear', 'description': 'Neither can be told: the latest words break off, or are '
                                            'too few to know, such as a greeting, a name, a question or '
                                            'thanks after a recording.'},
    ],
}


# Asked when someone has stopped talking and the voice says nothing (phone_reply.py).
TURN_QUESTION = {
    'type': 'choice',
    'name': 'turn',
    'instructions': ('After these words the phone line went quiet, and the AI assistant has said '
                     'nothing since. Whose turn is it to talk?'),
    'choices': [
        {'value': 'assistant', 'description': 'The assistant: they greeted it, answered it, asked or '
                                              'told it something. Also when their words make little '
                                              'sense or do not fit the call: they may have been '
                                              'misheard, and somebody has to say something.'},
        {'value': 'them', 'description': 'Theirs still: the words break off before the sentence is '
                                         'complete, they are thinking or looking something up ("um", '
                                         '"let me see"), or they asked the assistant to wait ("one '
                                         'moment").'},
        {'value': 'nobody', 'description': 'Nobody is waiting for an answer: a recording, a voicemail '
                                           'greeting or a machine is talking, or they have said '
                                           'goodbye.'},
    ],
}


# Asked once the line has gone quiet, whoever talked last (phone_goodbye.py), about how the call ends
# (OVER_LINES): shown all of it, a "wait, one more thing" minutes ago kept the call open after the
# next goodbyes. Tried on 132 made-up endings in nine languages (2026-12-26), most of them near misses
# ("I'll take care of it", "bye, and what name is it under?").
OVER_LINES = 3
OVER_QUESTION = {
    'type': 'choice',
    'name': 'over',
    'instructions': ('An AI assistant is on a phone call, and the line has just gone quiet. Where does '
                     'the call stand? Judge by the meaning, in any language.'),
    'choices': [
        {'value': 'over', 'description': 'Finished: goodbyes were said. The assistant wished them a good '
                                         'day or said goodbye in any form, and whatever the other side '
                                         'said after that was only courtesy (thanks, no problem, you '
                                         'too, bye).'},
        {'value': 'open', 'description': 'Still going: no goodbye from the assistant yet (thanks or "I '
                                         'will let them know" is not one), someone is asked, thinking, '
                                         'checking or away for a moment, or the other side brought up '
                                         'something new after the goodbye.'},
    ],
}
# "Finished" with less than SURE, but this much, counts after a longer quiet.
LEANS = 0.2


def over_request(model, said):
    """One decision about the end of the call: `said` is [(speaker, text)], most recent last."""
    lines = [f"{'Assistant' if speaker == 'agent' else 'Other side'}: {text}"
             for speaker, text in list(said)[-OVER_LINES:] if str(text or '').strip()]
    return {'model': model, 'input': 'The call so far, most recent last:\n' + '\n'.join(lines),
            'questions': [OVER_QUESTION]}


def hold_judge_request(model, earlier, latest, also=(), questions=None):
    """One decision: `earlier` is [(speaker, text)] of the call so far, most recent last."""
    lines = [f"{'Assistant' if speaker == 'agent' else 'Line'}: {text}"
             for speaker, text in list(earlier)[-HOLD_JUDGE_LINES:] if str(text or '').strip()]
    context = ('Earlier on the call, most recent last:\n' + '\n'.join(lines) + '\n\n') if lines else ''
    return {
        'model': model,
        'input': f'{context}The latest words from the line:\n{latest}',
        'questions': list(questions) if questions else [LINE_QUESTION, *also],
    }


class HoldJudge:
    """Asks the Decisions API what is talking; counts its tokens for the call's usage."""

    def __init__(self, api_key, *, model=HOLD_JUDGE_MODEL, post=None):
        self.api_key = api_key
        self.model = model or HOLD_JUDGE_MODEL
        self._post = post or self._aiohttp_post
        self.tokens = {'input': 0, 'cached': 0, 'output': 0}
        self.calls = 0
        self.also = {}  # the answers to the questions asked along with the last decision

    async def _aiohttp_post(self, payload):
        from aiohttp import ClientSession, ClientTimeout
        headers = {'Authorization': f'Bearer {self.api_key}', 'Content-Type': 'application/json'}
        async with ClientSession(timeout=ClientTimeout(total=HOLD_JUDGE_TIMEOUT)) as session:
            async with session.post(DECISIONS_URL, json=payload, headers=headers) as response:
                body = await response.json(content_type=None)
                if response.status >= 400:
                    raise RuntimeError(f'hold check failed ({response.status})')
                return body

    async def decide(self, earlier, latest, also=()):
        """(kind, confidence): 'person', 'hold', 'menu' or 'other', and how sure; (None, 0.0)
        when it could not be judged. `also`: more questions for the same words; their answers are
        in self.also afterwards, by name, as (choice, confidence)."""
        self.calls += 1
        self.also = {}
        try:
            response = await self._post(hold_judge_request(self.model, earlier, latest, also))
        except Exception:
            return None, 0.0
        for item in (response or {}).get('answers') or ():
            if isinstance(item, dict) and item.get('name') != LINE_QUESTION['name']:
                try:
                    self.also[item.get('name')] = (item.get('choice'), float(item.get('confidence') or 0.0))
                except (TypeError, ValueError):
                    pass
        self._count(response)
        answer = next((item for item in (response or {}).get('answers') or ()
                       if isinstance(item, dict) and item.get('name') == LINE_QUESTION['name']), {})
        kind = answer.get('choice')
        try:
            confidence = float(answer.get('confidence') or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return (kind, confidence) if kind in KINDS else (None, 0.0)

    async def whose_turn(self, earlier, latest):
        """'assistant', 'them' or 'nobody' (TURN_QUESTION), or None when it could not be judged."""
        self.calls += 1
        try:
            response = await self._post(hold_judge_request(self.model, earlier, latest,
                                                           questions=[TURN_QUESTION]))
            self._count(response)
            return next((item.get('choice') for item in response.get('answers') or ()
                         if item.get('name') == TURN_QUESTION['name']), None)
        except Exception:
            return None

    async def is_over(self, said):
        """How sure it is that both sides are done (OVER_QUESTION), from 1.0 to -1.0: sure that they
        are not. None when it could not be judged."""
        self.calls += 1
        try:
            response = await self._post(over_request(self.model, said))
            self._count(response)
            answer = next(item for item in response['answers'] if item.get('name') == OVER_QUESTION['name'])
            sure = float(answer.get('confidence') or 0.0)
            return sure if answer['choice'] == 'over' else -sure
        except Exception:
            return None

    def _count(self, response):
        usage = (response or {}).get('usage') or {}
        self.tokens['input'] += int(usage.get('input_tokens') or 0)
        self.tokens['cached'] += int(((usage.get('input_tokens_details') or {}).get('cached_tokens')) or 0)
        self.tokens['output'] += int(usage.get('output_tokens') or 0)


def sure(kind, confidence):
    """The kind when the judge was sure enough to act on it, else None."""
    return kind if kind in KINDS and confidence >= SURE else None


if __name__ == '__main__':  # python hold_judge.py "words": one decision with OPENAI_API_KEY
    import asyncio
    import os
    import sys
    print(json.dumps(asyncio.run(HoldJudge(os.environ['OPENAI_API_KEY']).decide([], ' '.join(sys.argv[1:])))))
