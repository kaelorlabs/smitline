"""Whether a start_call asks for a call that is already under way.

AI apps send a tool call again when its answer is lost or slow, and models sometimes repeat one by
themselves. Nobody should be phoned twice for that, so CallService.create keeps one unfinished call
per owner to a phone number and in a meeting (docs/calls.md#one-call-at-a-time-to-a-number-or-a-meeting).
Here is what it compares, where two briefs go (destinations_of) and whether they ask for the same
thing (same_request), and what the agent is told. Pure functions, with no call or clock behind them.
"""
import json
import unicodedata

from briefing import parse_session_context
from call_brief import NEW_ROOM
from meeting_urls import meeting_name


# The code of a start_call refused because another call to its number or meeting is under way.
CALL_IN_PROGRESS = 'call_in_progress'
# Seconds in which the same request for a new room (to: "new") is taken for the same room, sent
# again: longer than apps wait for a tool's answer (one minute in most, five at most), and short
# enough that a room wanted later is a new one.
NEW_ROOM_REPEAT_SECONDS = 300
# Seconds a request waits, in all, for earlier ones to the same place that are still being set up,
# which takes a few seconds each. Apps give up on an answer after about a minute: a call placed much
# later, for a request nobody waits for any more, would ring somebody unannounced.
SETUP_WAIT_SECONDS = 30
# Meeting IDs as long as Zoom's name one meeting whatever number is dialed; a shorter one can be
# anyone's, on a bridge of their own.
LONG_MEETING_ID = 9


def destinations_of(brief):
    """Where a brief's call goes, as names to compare, the same however the brief writes them. A
    meeting can have two, its link's and its dial-in's: briefs that share one are for one meeting."""
    if brief.channel == 'phone':
        return frozenset([('phone', brief.to)])
    if brief.to == NEW_ROOM:
        # There is no room to name yet. Only the same request, sent again, is for the same one.
        return frozenset([(NEW_ROOM, json.dumps(asked_for(brief.to_dict()), sort_keys=True))])
    names = set()
    if not brief.joins_by_phone:
        names.add(meeting_name(brief.to))
    if brief.dial_in:
        names.add(_dial_in_name(brief.dial_in))
    return frozenset(names)


def _dial_in_name(dial_in):
    """The meeting a dial-in is for. Its ID is the same on every number of the platform's bridge."""
    meeting_id, platform = dial_in['meetingId'], dial_in.get('platform')
    if platform in ('teams', 'meet'):
        return platform, 'dial-in', meeting_id  # for the phone only: their links have another
    if len(meeting_id) >= LONG_MEETING_ID:
        return 'zoom', meeting_id  # as in its link (a one-tap number alone names no platform)
    return dial_in['number'], meeting_id


def asked_for(stored):
    """A stored brief (CallBrief.to_dict) as it is compared: without where the call goes and how
    long it may last (destinations_of and same_request look at those), without fields left empty,
    and without differences of spacing or Unicode form."""
    left = {key: value for key, value in stored.items() if key not in ('to', 'maxMinutes')}
    left['context'] = parse_session_context(left.get('context'))  # context as text is its summary
    return _plain(left)


def _plain(value):
    if isinstance(value, str):
        return ' '.join(unicodedata.normalize('NFC', value).split())
    if isinstance(value, dict):
        plain = {key: _plain(item) for key, item in value.items()}
        return {key: item for key, item in plain.items() if item not in (None, '', [], {})}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def same_request(stored, brief, *, minutes_given):
    """Whether `brief`, which goes to the same place, asks for what the call with the stored brief
    was asked for. minutes_given: the request itself says maxMinutes. A length it leaves out is
    filled in, by a hosted service from what the wallet affords at that moment, which the first
    call has changed: it says nothing about whether the request is the same."""
    asked = brief.to_dict()
    if minutes_given and stored.get('maxMinutes') != asked['maxMinutes']:
        return False
    return asked_for(stored) == asked_for(asked)


# What the agent is told --------------------------------------------------------------------------

def already_started(brief):
    """One sentence for a start_call answered with the call it had already started."""
    if brief.channel == 'phone':
        once = 'the number was not dialed again'
    elif brief.to == NEW_ROOM:
        once = 'no second room was opened'
    else:
        once = 'Smitline did not join the meeting again'
    return f'This call was already started by the same request, so {once}: this is that call.'


def in_the_way(record):
    """Why a start_call with another brief is refused, and what to do instead."""
    if record['channel'] == 'phone':
        found, once = 'A call to this number is already in progress', 'this one was not placed'
    else:
        found, once = 'Smitline is already on a call for this meeting', 'it did not join again'
    return (f'{found} ({record["id"]}), started with a different brief, so {once}. Follow that call '
            'with wait_for_call and add what is new with send_call_instruction, or start this one '
            'once that call has ended.')


def still_being_set_up(brief):
    """Why a start_call that waited for an earlier one was not placed, and what to do."""
    place = 'number' if brief.channel == 'phone' else 'meeting'
    return (f'An earlier request for this {place} is still being set up, so this one was not placed. '
            'Send it again in a minute: if that call has started by then, you get it back.')


def would_repeat(record):
    """check_call_brief's warning for a brief whose call is already under way."""
    return (f'This call is already in progress ({record["id"]}), started with the same brief: '
            'start_call would answer with that call, not place another.')
