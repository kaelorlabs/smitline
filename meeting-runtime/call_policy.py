"""Guardrails for outbound phone calls.

Before Smitline dials, it checks that the number is not premium-rate or satellite, that the
person has not asked not to be called again, that it is daytime where they are, and that the
number has not been called too often already. Emergency numbers are refused earlier, when the
brief is read (call_brief.emergency_number). Rehearsals ring the owner and skip these checks.
A meeting's dial-in number gets them too, unless it is a meeting platform's published bridge
(call_hooks.check_dial_in).
"""
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
import re
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phonenumbers
from phonenumbers import timezone as number_timezones

from call_brief import normalize_phone


# Inmarsat, satellite services, international networks, and international premium rate:
# a minute can cost dollars, and fraud schemes are paid through such numbers.
HIGH_COST_CODES = frozenset({870, 881, 882, 883, 979})
DEFAULT_HOURS = (time(8), time(21))
DEFAULT_MAX_PER_NUMBER = 5
DEFAULT_MAX_PER_HOUR = 20
# States whose rules on automated calls can reach an ordinary call by an AI voice, sales or not:
# Google's assistant does not call businesses there either "due to state regulations"
# (support.google.com/gemini/answer/18961634, read 2026-12-26). Kept out until a lawyer has read them.
DEFAULT_BLOCKED_STATES = ('IN', 'LA', 'MN', 'MT')
# Their area codes, overlays included (924 since 2024 and 457 since 2025, which phonenumbers 9.0.41
# does not place). A number tells where it was given out, not where its owner is now.
STATE_AREA_CODES = {
    'IN': ('Indiana', (219, 260, 317, 463, 574, 765, 812, 930)),
    'LA': ('Louisiana', (225, 318, 337, 457, 504, 985)),
    'MN': ('Minnesota', (218, 320, 507, 612, 651, 763, 924, 952)),
    'MT': ('Montana', (406,)),
}
HOURS = re.compile(r'^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$')
# For a refused dial-in: what dials in without calling hours or limits.
BRIDGE_HINT = ("Zoom's own dial-in numbers have no calling hours or call limits: if this is a Zoom "
               'meeting, dial in with one of the numbers its invitation lists (dialIn.number, or '
               'the whole invitation as dialIn.invite).')


class PolicyProblem(Exception):
    """A call the policy refuses, with a code agents can act on."""

    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _parse(number):
    try:
        return phonenumbers.parse(number)
    except phonenumbers.NumberParseException:
        return None


def check_cost(number, env):
    """Refuse premium-rate and satellite numbers unless SMITLINE_ALLOW_PREMIUM_NUMBERS=1."""
    if str(env.get('SMITLINE_ALLOW_PREMIUM_NUMBERS') or '').strip() == '1':
        return
    parsed = _parse(number)
    if parsed is None:
        return
    if parsed.country_code in HIGH_COST_CODES:
        kind = 'a satellite or international-network number'
    elif phonenumbers.number_type(parsed) == phonenumbers.PhoneNumberType.PREMIUM_RATE:
        kind = 'a premium-rate number'
    else:
        return
    raise PolicyProblem('high_cost_number',
                        f'{number} is {kind}, which can cost several dollars a minute. To call such '
                        'numbers anyway, set SMITLINE_ALLOW_PREMIUM_NUMBERS=1.')


def blocked_states(env):
    """The states not called, from SMITLINE_BLOCKED_STATES (IN,LA,MN,MT unless set; off for none)."""
    raw = str(env.get('SMITLINE_BLOCKED_STATES') or '').strip()
    if not raw:
        return DEFAULT_BLOCKED_STATES
    if raw.lower() == 'off':
        return ()
    states = tuple(dict.fromkeys(item.strip().upper() for item in raw.split(',') if item.strip()))
    if not states or any(state not in STATE_AREA_CODES for state in states):
        raise PolicyProblem('invalid_blocked_states',
                            'SMITLINE_BLOCKED_STATES must be off, or a list of '
                            f'{", ".join(sorted(STATE_AREA_CODES))}.')
    return states


def check_state(number, env):
    """Refuse a number given out in a state that is not called."""
    blocked = blocked_states(env)
    if not number.startswith('+1'):
        return
    for state in blocked:
        name, codes = STATE_AREA_CODES[state]
        if number[2:5].isdigit() and int(number[2:5]) in codes:
            names = [STATE_AREA_CODES[item][0] for item in blocked]
            listed = names[0] if len(names) == 1 else ', '.join(names[:-1]) + ' or ' + names[-1]
            raise PolicyProblem('state_not_allowed',
                                f'{number} is a {name} number. Smitline does not call {listed} numbers for '
                                "now, because of those states' rules on automated calls. The user can "
                                'make this call themselves.', state=state)


def calling_hours(env):
    """(start, end) from SMITLINE_CALLING_HOURS such as 08:00-21:00; None when it is off."""
    raw = str(env.get('SMITLINE_CALLING_HOURS') or '').strip().lower()
    if not raw:
        return DEFAULT_HOURS
    if raw == 'off':
        return None
    match = HOURS.fullmatch(raw)
    if match:
        start_h, start_m, end_h, end_m = map(int, match.groups())
        if start_h < 24 and end_h < 24 and start_m < 60 and end_m < 60 and \
                (start_h, start_m) < (end_h, end_m):
            return time(start_h, start_m), time(end_h, end_m)
    raise PolicyProblem('invalid_calling_hours',
                        'SMITLINE_CALLING_HOURS must look like 08:00-21:00, or be off.')


def _clock(moment):
    return moment.strftime('%I:%M %p').lstrip('0')


def recipient_zones(number):
    """Time zones the number may ring in; empty when the number does not tell."""
    parsed = _parse(number)
    if parsed is None:
        return ()
    zones = []
    for name in number_timezones.time_zones_for_number(parsed):
        try:
            zones.append(ZoneInfo(name))
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return tuple(zones)


def _next_start(start, local):
    """(how long until calling hours begin again in one of the zones, that moment there)."""
    waits = []
    for moment in local:
        day = moment + timedelta(days=1) if moment.time() >= start else moment
        begin = day.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        waits.append((begin.astimezone(timezone.utc) - moment.astimezone(timezone.utc), begin))
    return min(waits, key=lambda wait: wait[0])


def check_hours(number, now, env, *, dial_in=False):
    """Refuse a call when it is outside calling hours in every zone the number may ring in.

    A number with one zone (most landlines, North American mobiles) is checked exactly. For
    one that spans zones, such as a Russian or Australian mobile, the call goes ahead while it
    is daytime in any of them. `dial_in`: the number is a meeting's dial-in number, which is not
    a published bridge; the refusal says when it can dial in and what has no calling hours.
    """
    hours = calling_hours(env)
    zones = recipient_zones(number)
    if hours is None or not zones:
        return
    start, end = hours
    local = [now.astimezone(zone) for zone in zones]
    if any(start <= moment.time() < end for moment in local):
        return
    if len(local) == 1:
        where = f'It is {_clock(local[0])} for {number} ({zones[0].key}).'
    else:
        where = f'It is outside those hours in every time zone {number} may ring in.'
    if dial_in:
        wait, begin = _next_start(start, local)
        when = f'at {_clock(begin)} there, {_in_hours(wait)}' if len(local) == 1 else _in_hours(wait)
        raise PolicyProblem('outside_calling_hours',
                            f"{number} is not a meeting platform's published dial-in number, so "
                            'Smitline dials it as it calls a person: between '
                            f'{_clock(start)} and {_clock(end)} where it rings. {where} It can dial '
                            f'in {when}. {BRIDGE_HINT} Or set afterHours to true if the user '
                            'confirms this is the meeting\'s number and the meeting is on now.')
    raise PolicyProblem('outside_calling_hours',
                        f'Smitline calls people between {_clock(start)} and {_clock(end)} their '
                        f'time. {where} Try again later, or set afterHours to true if the user '
                        'confirms this person expects a call now.')


def _limit(env, name, default):
    raw = str(env.get(name) or '').strip()
    if not raw:
        return default
    if not raw.isdigit() or len(raw) > 4:
        raise PolicyProblem('invalid_call_limit',
                            f'{name} must be a whole number; 0 turns the limit off.')
    return int(raw)


def call_limits(env):
    """(calls to one number in any 24 hours, calls in an hour), 0 for no limit:
    SMITLINE_MAX_CALLS_PER_NUMBER and SMITLINE_MAX_CALLS_PER_HOUR."""
    return (_limit(env, 'SMITLINE_MAX_CALLS_PER_NUMBER', DEFAULT_MAX_PER_NUMBER),
            _limit(env, 'SMITLINE_MAX_CALLS_PER_HOUR', DEFAULT_MAX_PER_HOUR))


def _created(record):
    try:
        return datetime.fromisoformat(str(record.get('createdAt')).replace('Z', '+00:00'))
    except ValueError:
        return None


def _in_hours(delta):
    hours = max(1, math.ceil(delta.total_seconds() / 3600))
    return 'in about an hour' if hours == 1 else f'in about {hours} hours'


def never_placed(record):
    """A finished call that never reached the phone provider: refused when it started (no
    credit, say), or failed or canceled before it was dialed. Nobody's phone rang."""
    if record.get('status') not in ('completed', 'failed', 'canceled'):
        return False
    line = record.get('line') or {}
    return record.get('endReason') == 'refused' or not (line.get('providerCallSid') or line.get('liveSessionId'))


def dialed_number(record):
    """The number a call dialed: a phone call's `to`, or the dial-in number of a meeting that
    joined by phone; None for any other call."""
    brief = record.get('brief') or {}
    if record.get('channel') == 'phone':
        return brief.get('to')
    if (record.get('line') or {}).get('joinedBy') == 'phone':
        return (brief.get('dialIn') or {}).get('number')
    return None


def check_repeats(number, records, now, env, *, own_number=False, dial_in=False):
    """Limit calls to one number per 24 hours, and outbound calls per hour.

    `records` are earlier calls, meetings joined by phone included; rehearsals, incoming calls,
    and calls that never reached the phone provider do not count. The owner's own phone has no
    per-number limit. `dial_in`: the number is a meeting's dial-in number, not a published bridge.
    """
    per_number, per_hour = call_limits(env)
    day_ago, hour_ago = now - timedelta(days=1), now - timedelta(hours=1)
    to_number, last_hour = [], []
    for record in records:
        brief = record.get('brief') or {}
        dialed = dialed_number(record)
        if dialed is None or record.get('direction') != 'outbound' or \
                brief.get('rehearsal') or never_placed(record):
            continue
        created = _created(record)
        if created is None:
            continue
        if created > hour_ago:
            last_hour.append(created)
        if dialed == number and created > day_ago:
            to_number.append(created)
    hint = f' {BRIDGE_HINT}' if dial_in else ''
    if per_number and not own_number and len(to_number) >= per_number:
        raise PolicyProblem('too_many_calls_to_number',
                            f'Smitline has called {number} {len(to_number)} times in the last 24 '
                            'hours, the most SMITLINE_MAX_CALLS_PER_NUMBER allows. It can call '
                            f'again {_in_hours(min(to_number) + timedelta(days=1) - now)}.{hint}')
    if per_hour and len(last_hour) >= per_hour:
        raise PolicyProblem('too_many_calls',
                            f'Smitline has placed {len(last_hour)} calls in the last hour, the most '
                            'SMITLINE_MAX_CALLS_PER_HOUR allows. It can call again '
                            f'{_in_hours(min(last_hour) + timedelta(hours=1) - now)}.{hint}')


class DoNotCallLocked(Exception):
    """A removal the list refuses: these numbers asked on a call not to be called again."""

    def __init__(self, numbers, message=None):
        super().__init__(message or ', '.join(numbers) + ' asked on a call not to be called again. '
                         'Only the operator can take a number added that way off the list.')
        self.numbers = list(numbers)


def _stamp(now=None):
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.isoformat(timespec='seconds').replace('+00:00', 'Z')


def _same_number(value):
    """A listed number in E.164 (normalize_phone); None for something that is not one."""
    try:
        return normalize_phone(value, 'number')
    except ValueError:
        return None


def is_removed(entry):
    return bool(entry.get('removedAt'))


def is_locked(entry):
    """Added because the person asked on a call: only the operator can take it off (lift).
    Only the call service sets it (DoNotCallList.lock), never anything an API client sends."""
    return entry.get('locked') is True


class DoNotCallList:
    """People who asked not to be called again, kept as JSON next to the owner's profile.

    Each entry is a number in E.164 with when it was added and why. One added because the person
    asked on a call (`lock`, from the call service) is locked: the API cannot remove it, only the
    operator of the installation can (`lift`). One the owner added by hand (`update`) the owner can
    remove. A removal never deletes an entry: it is marked removed (when, by whom, why), so the
    list keeps its history; checks and listings read only the entries in force (`active`).

    Lists written before version 2 have entries without `source`, `locked` or removals: they
    load as they are. Without a path (tests, hooks that keep no files) the list lives in memory.
    """

    VERSION = 2

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self._memory = []
        self._lock = threading.Lock()

    def entries(self):
        """Every entry, removed ones included, with each number in E.164."""
        if self.path is None:
            return [dict(entry) for entry in self._memory]
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return []
        except ValueError:
            # A damaged list must not quietly allow calls to the people on it.
            raise PolicyProblem('do_not_call_unreadable',
                                'The do-not-call list (.smitline/do-not-call.json) cannot be '
                                'read; fix or remove it.')
        entries = []
        for entry in data.get('numbers') or []:
            if not isinstance(entry, dict):
                continue
            number = _same_number(entry.get('number'))
            entries.append(dict(entry, number=number) if number else entry)
        return entries

    def active(self):
        """The entries in force: calls to these numbers are refused."""
        return [entry for entry in self.entries() if not is_removed(entry)]

    def removed(self):
        """Entries taken off the list, kept on record."""
        return [entry for entry in self.entries() if is_removed(entry)]

    def _shared(self):
        """Held against the other call server of this data folder too (servers.py)."""
        if self.path is None:
            return nullcontext()
        from file_lock import file_lock
        return file_lock(self.path)

    def _save(self, entries):
        if self.path is None:
            self._memory = entries
            return
        from call_store import _atomic_write
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        _atomic_write(self.path, json.dumps({'version': self.VERSION, 'numbers': entries},
                                            ensure_ascii=False, indent=2))

    def update(self, update, *, now=None, locked=is_locked):
        """The owner's change, {'add': [number or {number, reason, callId}], 'remove': [number]}:
        an added number is hand-added (removable); a removed one is marked removed. Returns the
        entries in force.

        Removing a locked number (`locked(entry)`) fails the whole update with DoNotCallLocked:
        nothing in it is applied, so a caller never has to work out which half went through.
        """
        if not isinstance(update, dict) or not update or set(update) - {'add', 'remove'}:
            raise ValueError('a do-not-call update has add, remove, or both')
        adds, removes = update.get('add') or [], update.get('remove') or []
        if not isinstance(adds, list) or not isinstance(removes, list) or \
                len(adds) + len(removes) > 100:
            raise ValueError('add and remove must be lists of at most 100 numbers')
        stamp = _stamp(now)
        gone = {normalize_phone(value, 'remove') for value in removes}
        added = []
        for item in adds:
            item = {'number': item} if isinstance(item, str) else item
            if not isinstance(item, dict) or set(item) - {'number', 'reason', 'callId'}:
                raise ValueError('each added entry is a number or {number, reason, callId}')
            entry = {'number': normalize_phone(item.get('number'), 'add.number'), 'addedAt': stamp,
                     'source': 'manual'}
            reason = str(item.get('reason') or '').strip()
            if reason:
                entry['reason'] = reason[:300]
            if item.get('callId'):
                entry['callId'] = str(item['callId'])[:40]
            added.append(entry)
        with self._lock, self._shared():
            entries = self.entries()
            refused = sorted({entry['number'] for entry in entries
                              if entry.get('number') in gone and not is_removed(entry)
                              and locked(entry)})
            if refused:
                raise DoNotCallLocked(refused)
            for entry in entries:
                if entry.get('number') in gone and not is_removed(entry):
                    entry.update(removedAt=stamp, removedBy='owner')
            for entry in added:
                if any(item.get('number') == entry['number'] and not is_removed(item)
                       for item in entries):
                    continue
                entries.append(entry)
            self._save(entries)
            return [entry for entry in entries if not is_removed(entry)]

    def lock(self, number, *, call_id, reason='Asked on a call not to be called again.', now=None):
        """The person asked on call `call_id` not to be called again: their number goes on the list
        locked. A number already listed by hand is locked in place (it keeps when it was added and
        now carries the call), so adding it by hand during the call cannot leave it removable.
        Returns the entry."""
        number = normalize_phone(number, 'number')
        stamp = _stamp(now)
        with self._lock, self._shared():
            entries = self.entries()
            entry = next((item for item in entries
                          if item.get('number') == number and not is_removed(item)), None)
            if entry is None:
                entry = {'number': number, 'addedAt': stamp}
                entries.append(entry)
            if not is_locked(entry):
                entry.update(source='call', locked=True, lockedAt=stamp, callId=str(call_id)[:40],
                             reason=reason[:300])
            self._save(entries)
            return dict(entry)

    def lift(self, number, *, reason, by, now=None, ref=None):
        """The operator takes a number off the list, locked or not, recording why and by whom (and
        `ref`, the operator's own reference for the lift, when given). Returns the entry it removed,
        or None when the number is not on the list."""
        number = normalize_phone(number, 'number')
        reason = ' '.join(str(reason or '').split())[:300]
        by = ' '.join(str(by or '').split())[:100]
        if not reason or not by:
            raise ValueError('lifting a number needs a reason and who lifts it')
        with self._lock, self._shared():
            entries = self.entries()
            entry = next((item for item in entries
                          if item.get('number') == number and not is_removed(item)), None)
            if entry is None:
                return None
            entry.update(removedAt=_stamp(now), removedBy='operator', removedReason=reason,
                         liftedBy=by)
            if ref:
                entry['liftRef'] = str(ref)[:100]
            self._save(entries)
            return dict(entry)


def check_do_not_call(number, entries):
    """Refuse a number that is on the list (entries removed from it do not count). The refusal for
    a locked number never says how to take it off: only the operator can, once the person has
    agreed to calls again."""
    number = _same_number(number) or number
    entry = next((item for item in entries
                  if item.get('number') == number and not is_removed(item)), None)
    if entry is None:
        return
    if is_locked(entry):
        on = str(entry.get('lockedAt') or entry.get('addedAt') or '')[:10]
        raise PolicyProblem('do_not_call',
                            f'{number} asked on a call' + (f' (on {on})' if on else '') +
                            ' not to be called again. Only the operator can take it off the list.',
                            number=number, locked=True)
    since = str(entry.get('addedAt') or '')[:10]
    raise PolicyProblem('do_not_call',
                        f'{number} is on the do-not-call list' + (f' since {since}' if since else '') +
                        '. Call only if they have since agreed to calls, after removing the number '
                        f'with: smitline do-not-call remove {number}',
                        number=number, locked=False)
