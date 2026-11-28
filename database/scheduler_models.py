"""Scheduled announcements and events storage.

Items live in the ``scheduled_items`` collection. The scheduler cog claims
due items atomically with expiring leases. Durable attempts and history reconciliation
prevent automatic resends after uncertain delivery. Unconfirmed attempts need manual review.
"""

import calendar
import logging
import re
import secrets
import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from pymongo import ReturnDocument

from database.models import BaseModel

logger = logging.getLogger(__name__)

SCHEDULER_KINDS = ('announcement', 'event', 'action', 'giveaway')
# Kinds whose main output is a message; actions and giveaways may post one optionally.
MESSAGE_KINDS = ('announcement', 'event')
SCHEDULER_RECURRENCES = ('once', 'daily', 'weekly', 'monthly', 'weekdays', 'interval')
REPEATING_RECURRENCES = tuple(rule for rule in SCHEDULER_RECURRENCES if rule != 'once')
SCHEDULER_STATUSES = ('scheduled', 'sending', 'done', 'cancelled', 'failed', 'paused')
INTERVAL_UNITS = {'hours': timedelta(hours=1), 'days': timedelta(days=1), 'weeks': timedelta(weeks=1)}
SCHEDULER_ACTION_TYPES = ('lock_channel', 'unlock_channel', 'add_role', 'remove_role')

MAX_PING_ROLES = 5
MAX_REMINDERS = 5
MAX_REMINDER_MINUTES = 30 * 24 * 60
MAX_DELETE_AFTER_MINUTES = 30 * 24 * 60
MAX_RUNS = 1000
MAX_GIVEAWAY_MINUTES = 30 * 24 * 60
HISTORY_LIMIT = 20
# Bulk role actions touch members one by one; keep one run inside the claim lease.
MAX_ROLE_ACTION_MEMBERS = 250

SCHEDULER_TITLE_LIMIT = 256
SCHEDULER_CONTENT_LIMIT = 2000
SCHEDULER_LOCATION_LIMIT = 128

SCHEDULER_EMBED_TEXT_LIMITS = {'title': 256, 'description': 3500, 'footer': 512}
SCHEDULER_EMBED_URL_FIELDS = ('image_url', 'thumbnail_url', 'footer_icon_url')
SCHEDULER_MEDIA_VARIABLES = {'{avatar}', '{server_icon}', '{server_banner}'}

STALE_AFTER = timedelta(hours=24)
MAX_CLAIM_PER_TICK = 25
CLAIM_LEASE = timedelta(minutes=5)


def ensure_utc(value: datetime) -> datetime:
    """Return *value* as an aware UTC datetime (naive values are assumed UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_scheduler_time(raw: Any, field: str = 'starts_at') -> datetime:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f'{field} is required.')
    try:
        parsed = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
        return ensure_utc(parsed)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f'{field} must be an ISO-8601 date or timestamp.') from exc


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or 'UTC'))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo('UTC')


def advance_recurrence(after: datetime, recurrence: str, *, interval_value: int = 1, interval_unit: str = 'days', timezone: str = 'UTC') -> datetime:
    """Return the next occurrence after *after* for a recurrence rule."""
    moment = ensure_utc(after)
    if recurrence == 'daily':
        return moment + timedelta(days=1)
    if recurrence == 'weekly':
        return moment + timedelta(weeks=1)
    if recurrence == 'interval':
        if interval_unit not in INTERVAL_UNITS or int(interval_value) < 1:
            raise ValueError('Invalid interval.')
        return moment + INTERVAL_UNITS[interval_unit] * int(interval_value)
    if recurrence == 'weekdays':
        # Monday to Friday as the server's members see it, not as UTC sees it.
        zone = _zone(timezone)
        upcoming = moment + timedelta(days=1)
        while upcoming.astimezone(zone).weekday() >= 5:
            upcoming += timedelta(days=1)
        return upcoming
    if recurrence == 'monthly':
        year, month = moment.year, moment.month + 1
        if month > 12:
            year += 1
            month = 1
        last_day = calendar.monthrange(year, month)[1]
        return moment.replace(year=year, month=month, day=min(moment.day, last_day))
    raise ValueError(f'Unknown recurrence: {recurrence}.')


def normalize_scheduler_embed(raw_config: Any, *, strict: bool = False) -> Dict[str, str]:
    """Return a Discord-safe scheduler embed configuration."""
    if raw_config is None:
        return {}
    if not isinstance(raw_config, dict):
        if strict:
            raise ValueError('embed must be an object.')
        return {}

    normalized: Dict[str, str] = {}
    for field, maximum in SCHEDULER_EMBED_TEXT_LIMITS.items():
        value = str(raw_config.get(field, '') or '').strip()
        if len(value) > maximum:
            if strict:
                raise ValueError(f'embed.{field} must be {maximum} characters or fewer.')
            value = value[:maximum]
        if value:
            normalized[field] = value

    raw_color = str(raw_config.get('color', '') or '').strip()
    if raw_color:
        color = raw_color if raw_color.startswith('#') else f'#{raw_color}'
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
            if strict:
                raise ValueError('embed.color must be a six-digit hex color.')
        else:
            normalized['color'] = color.lower()

    for field in SCHEDULER_EMBED_URL_FIELDS:
        value = str(raw_config.get(field, '') or '').strip()
        if not value:
            continue
        if len(value) > 2048:
            if strict:
                raise ValueError(f'embed.{field} must be 2048 characters or fewer.')
            continue
        if value in SCHEDULER_MEDIA_VARIABLES:
            normalized[field] = value
            continue
        try:
            parsed = urllib.parse.urlsplit(value)
            valid_url = parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
        except ValueError:
            valid_url = False
            parsed = None
        if not valid_url or (parsed and (parsed.username or parsed.password)):
            if strict:
                raise ValueError(f'embed.{field} must be a valid HTTP or HTTPS URL.')
            continue
        normalized[field] = value

    return normalized


def _snowflake_list(raw: Any, field: str, limit: int) -> List[str]:
    if raw in (None, ''):
        return []
    if not isinstance(raw, list):
        raise ValueError(f'{field} must be a list.')
    values: List[str] = []
    for item in raw:
        text = str(item).strip()
        if not text.isdigit() or not 15 <= len(text) <= 20:
            raise ValueError(f'{field} must contain Discord IDs.')
        if text not in values:
            values.append(text)
    if len(values) > limit:
        raise ValueError(f'{field} allows at most {limit} entries.')
    return values


def _bounded_int(raw: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not minimum <= raw <= maximum:
        raise ValueError(f'{field} must be a whole number from {minimum} to {maximum}.')
    return raw


def normalize_scheduler_action(raw: Any) -> Dict[str, str]:
    """What a scheduled action does: lock/unlock a channel, or add/remove a role for members."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError('action must be an object.')
    action_type = str(raw.get('type', '') or '').strip()
    if action_type not in SCHEDULER_ACTION_TYPES:
        raise ValueError(f'action.type must be one of: {", ".join(SCHEDULER_ACTION_TYPES)}.')
    action = {'type': action_type}
    fields = ('channel_id',) if action_type in ('lock_channel', 'unlock_channel') else ('role_id', 'filter_role_id')
    for field in fields:
        value = raw.get(field)
        if value in (None, ''):
            continue
        action[field] = _snowflake_list([value], f'action.{field}', 1)[0]
    return action


def normalize_scheduler_giveaway(raw: Any) -> Dict[str, Any]:
    """The giveaway a scheduled item starts."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError('giveaway must be an object.')
    prize = str(raw.get('prize', '') or '').strip()
    if not prize or len(prize) > 1000:
        raise ValueError('giveaway.prize is required (1000 characters or fewer).')
    title = str(raw.get('title', '') or '').strip()
    if len(title) > 256:
        raise ValueError('giveaway.title must be 256 characters or fewer.')
    return {
        'prize': prize,
        'title': title,
        'winners_count': _bounded_int(raw.get('winners_count', 1), 'giveaway.winners_count', 1, 50),
        'duration_minutes': _bounded_int(raw.get('duration_minutes'), 'giveaway.duration_minutes', 1, MAX_GIVEAWAY_MINUTES),
    }


def check_scheduler_item(item: Dict[str, Any]) -> None:
    """Cross-field rules for a whole item (a new payload, or a stored item merged with an edit)."""
    kind = item.get('kind', 'announcement')
    if kind in MESSAGE_KINDS and not str(item.get('content') or '').strip():
        raise ValueError('content is required.')
    if kind == 'action':
        action = item.get('action') or {}
        if not action.get('type'):
            raise ValueError('Choose what the scheduled action should do.')
        if action['type'] in ('add_role', 'remove_role') and not action.get('role_id'):
            raise ValueError('Choose the role the action should add or remove.')
        if item.get('reminders'):
            raise ValueError('Reminders are not available for scheduled actions.')
    if kind == 'giveaway':
        if not (item.get('giveaway') or {}).get('prize'):
            raise ValueError('Describe the giveaway prize.')
        if item.get('delete_after_minutes'):
            raise ValueError('Giveaway messages cannot be auto-deleted; they hold the entries.')
    if item.get('recurrence') == 'interval' and (item.get('interval_unit') not in INTERVAL_UNITS or not item.get('interval_value')):
        raise ValueError('Repeating on an interval needs a number and a unit.')
    starts_at, end_at = item.get('starts_at'), item.get('end_at')
    if starts_at is not None and end_at is not None and ensure_utc(end_at) <= ensure_utc(starts_at):
        raise ValueError('end_at must be after starts_at.')


def validate_scheduler_payload(raw: Any, *, partial: bool = False) -> Dict[str, Any]:
    """Validate a create/update payload, returning normalized values.

    Raises ``ValueError`` with a human-readable message for invalid input.
    With ``partial=True`` every field is optional (PATCH semantics).
    """
    if not isinstance(raw, dict):
        raise ValueError('Payload must be an object.')
    now = datetime.now(UTC)
    normalized: Dict[str, Any] = {}

    if 'kind' in raw or not partial:
        kind = str(raw.get('kind', '') or '').strip().lower()
        if kind not in SCHEDULER_KINDS:
            raise ValueError(f'kind must be one of: {", ".join(SCHEDULER_KINDS)}.')
        normalized['kind'] = kind

    if 'title' in raw:
        title = str(raw.get('title', '') or '').strip()
        if len(title) > SCHEDULER_TITLE_LIMIT:
            raise ValueError(f'title must be {SCHEDULER_TITLE_LIMIT} characters or fewer.')
        normalized['title'] = title

    if 'content' in raw or not partial:
        content = str(raw.get('content', '') or '').strip()
        # Actions and giveaways may run without a message; whole-item rules live in check_scheduler_item.
        if not content and not partial and normalized.get('kind') in MESSAGE_KINDS:
            raise ValueError('content is required.')
        if len(content) > SCHEDULER_CONTENT_LIMIT:
            raise ValueError(f'content must be {SCHEDULER_CONTENT_LIMIT} characters or fewer.')
        normalized['content'] = content

    if 'embed' in raw:
        try:
            normalized['embed'] = normalize_scheduler_embed(raw.get('embed'), strict=True)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    if 'starts_at' in raw or not partial:
        starts_at = parse_scheduler_time(raw.get('starts_at'), 'starts_at')
        if starts_at <= now:
            raise ValueError('starts_at must be in the future.')
        normalized['starts_at'] = starts_at

    if 'recurrence' in raw:
        recurrence = str(raw.get('recurrence', '') or '').strip().lower() or 'once'
        if recurrence not in SCHEDULER_RECURRENCES:
            raise ValueError(f'recurrence must be one of: {", ".join(SCHEDULER_RECURRENCES)}.')
        normalized['recurrence'] = recurrence

    if 'event_end_at' in raw and raw.get('event_end_at') not in (None, ''):
        event_end_at = parse_scheduler_time(raw.get('event_end_at'), 'event_end_at')
        starts_at = normalized.get('starts_at')
        if starts_at is not None and event_end_at <= starts_at:
            raise ValueError('event_end_at must be after starts_at.')
        normalized['event_end_at'] = event_end_at
    elif 'event_end_at' in raw:
        normalized['event_end_at'] = None

    if 'location' in raw:
        location = str(raw.get('location', '') or '').strip()
        if len(location) > SCHEDULER_LOCATION_LIMIT:
            raise ValueError(f'location must be {SCHEDULER_LOCATION_LIMIT} characters or fewer.')
        normalized['location'] = location

    if 'ping_role_ids' in raw:
        normalized['ping_role_ids'] = _snowflake_list(raw.get('ping_role_ids'), 'ping_role_ids', MAX_PING_ROLES)

    if 'reminders' in raw:
        reminders_raw = raw.get('reminders') or []
        if not isinstance(reminders_raw, list):
            raise ValueError('reminders must be a list of minutes.')
        reminders = sorted({_bounded_int(value, 'reminders', 1, MAX_REMINDER_MINUTES) for value in reminders_raw}, reverse=True)
        if len(reminders) > MAX_REMINDERS:
            raise ValueError(f'At most {MAX_REMINDERS} reminders.')
        normalized['reminders'] = reminders

    if 'interval_value' in raw:
        normalized['interval_value'] = _bounded_int(raw.get('interval_value'), 'interval_value', 1, 365)
    if 'interval_unit' in raw:
        unit = str(raw.get('interval_unit') or '').strip()
        if unit not in INTERVAL_UNITS:
            raise ValueError(f'interval_unit must be one of: {", ".join(INTERVAL_UNITS)}.')
        normalized['interval_unit'] = unit

    if 'end_at' in raw:
        normalized['end_at'] = None if raw.get('end_at') in (None, '') else parse_scheduler_time(raw.get('end_at'), 'end_at')
    if 'max_runs' in raw:
        normalized['max_runs'] = None if raw.get('max_runs') in (None, '', 0) else _bounded_int(raw.get('max_runs'), 'max_runs', 1, MAX_RUNS)

    if 'timezone' in raw:
        zone_name = str(raw.get('timezone') or 'UTC').strip()
        try:
            ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError('timezone must be an IANA time zone such as Asia/Bangkok.') from exc
        normalized['timezone'] = zone_name

    if 'pin_message' in raw:
        if not isinstance(raw.get('pin_message'), bool):
            raise ValueError('pin_message must be true or false.')
        normalized['pin_message'] = raw['pin_message']
    if 'delete_after_minutes' in raw:
        normalized['delete_after_minutes'] = _bounded_int(raw.get('delete_after_minutes') or 0, 'delete_after_minutes', 0, MAX_DELETE_AFTER_MINUTES)

    if 'action' in raw:
        normalized['action'] = normalize_scheduler_action(raw.get('action'))
    if 'giveaway' in raw:
        normalized['giveaway'] = normalize_scheduler_giveaway(raw.get('giveaway'))

    if not partial:
        check_scheduler_item(normalized)
    return normalized


def next_reminder_at(next_run_at: Any, reminders: Any, done: Any, now: datetime) -> Optional[datetime]:
    """When the next reminder for this occurrence is due; offsets already in the past are skipped."""
    if not next_run_at or not reminders:
        return None
    run = ensure_utc(next_run_at)
    done_set = set(done or [])
    pending = [run - timedelta(minutes=int(offset)) for offset in reminders if offset not in done_set]
    upcoming = [moment for moment in pending if moment > ensure_utc(now)]
    return min(upcoming) if upcoming else None


def next_occurrence(item: Dict[str, Any], after: datetime, now: datetime) -> Optional[datetime]:
    """The series' next run strictly after *now*, or None once its end date or run limit is reached."""
    recurrence = item.get('recurrence', 'once')
    if recurrence not in REPEATING_RECURRENCES:
        return None
    rule = {
        'interval_value': int(item.get('interval_value') or 1),
        'interval_unit': item.get('interval_unit') or 'days',
        'timezone': item.get('timezone') or 'UTC',
    }
    upcoming = advance_recurrence(after, recurrence, **rule)
    while upcoming <= ensure_utc(now):
        upcoming = advance_recurrence(upcoming, recurrence, **rule)
    end_at = item.get('end_at')
    if end_at is not None and upcoming > ensure_utc(end_at):
        return None
    return upcoming


def _history_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    allowed = ('at', 'ok', 'kind', 'manual', 'message_id', 'channel_id', 'detail')
    return {key: entry[key] for key in allowed if key in entry}


def serialize_scheduler_item(item: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Convert a scheduler document into a JSON-safe mapping."""
    if not item:
        return {}
    res = dict(item)
    if '_id' in res:
        res['_id'] = str(res['_id'])
        res['item_id'] = str(res['_id'])
    res.pop('claim_token', None)
    res.pop('claim_owner', None)
    for key in ('starts_at', 'next_run_at', 'event_end_at', 'created_at', 'updated_at', 'sent_at', 'lease_until', 'end_at', 'next_reminder_at'):
        if hasattr(res.get(key), 'isoformat'):
            res[key] = res[key].isoformat()
    if isinstance(res.get('history'), list):
        res['history'] = [
            {
                **entry,
                'at': entry['at'].isoformat() if hasattr(entry.get('at'), 'isoformat') else entry.get('at'),
                **({'message_id': str(entry['message_id'])} if entry.get('message_id') else {}),
                **({'channel_id': str(entry['channel_id'])} if entry.get('channel_id') else {}),
            }
            for entry in res['history']
            if isinstance(entry, dict)
        ]
    return res


def _coerce_object_id(item_id: Any) -> Optional[ObjectId]:
    try:
        return ObjectId(str(item_id))
    except Exception:
        return None


class ScheduledItemModel(BaseModel):
    """Persist scheduled announcements and Discord events."""

    def __init__(self):
        super().__init__('scheduled_items')

    async def create_item(
        self,
        guild_id: int,
        channel_id: int,
        creator_id: int,
        payload: Dict[str, Any],
        *,
        discord_event_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Store a validated payload as a new scheduled item."""
        now = datetime.now(UTC)
        doc = {
            'guild_id': int(guild_id),
            'channel_id': int(channel_id),
            'creator_id': int(creator_id),
            # Whose authority governs mention pings at dispatch; refreshed whenever content changes.
            'content_author_id': int(creator_id),
            'kind': payload['kind'],
            'title': payload.get('title', ''),
            'content': payload['content'],
            'embed': payload.get('embed', {}),
            'starts_at': payload['starts_at'],
            'next_run_at': payload['starts_at'],
            'recurrence': payload.get('recurrence', 'once'),
            'event_end_at': payload.get('event_end_at'),
            'location': payload.get('location', ''),
            'discord_event_id': int(discord_event_id) if discord_event_id else None,
            'status': 'scheduled',
            'last_error': '',
            'sent_at': None,
            'created_at': now,
            'updated_at': now,
            # Repeats, reminders, pings, message handling, and the action/giveaway a non-message kind runs.
            'interval_value': payload.get('interval_value', 1),
            'interval_unit': payload.get('interval_unit', 'days'),
            'timezone': payload.get('timezone', 'UTC'),
            'end_at': payload.get('end_at'),
            'max_runs': payload.get('max_runs'),
            'run_count': 0,
            'ping_role_ids': payload.get('ping_role_ids', []),
            'reminders': payload.get('reminders', []),
            'reminders_done': [],
            'next_reminder_at': next_reminder_at(payload['starts_at'], payload.get('reminders'), [], now),
            'pin_message': payload.get('pin_message', False),
            'delete_after_minutes': payload.get('delete_after_minutes', 0),
            'action': payload.get('action', {}),
            'giveaway': payload.get('giveaway', {}),
            'history': [],
        }
        await self.collection.insert_one(doc)
        return doc

    async def get_item(self, item_id: Any) -> Optional[Dict[str, Any]]:
        """Fetch a single item by its ID."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        return await self.collection.find_one({'_id': object_id})

    async def list_guild_items(
        self,
        guild_id: int,
        *,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        include_done: bool = True,
        include_cancelled: bool = False,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """List a guild's items, optionally bounded to a time window."""
        query: Dict[str, Any] = {'guild_id': int(guild_id)}
        if start is not None or end is not None:
            window: Dict[str, Any] = {}
            if start is not None:
                window['$gte'] = ensure_utc(start)
            if end is not None:
                window['$lte'] = ensure_utc(end)
            query['$or'] = [
                {'next_run_at': window},
                {
                    'recurrence': {'$in': ['daily', 'weekly', 'monthly']},
                    'status': {'$in': ['scheduled', 'sending', 'failed']},
                    'next_run_at': {'$lte': ensure_utc(end)} if end is not None else {'$exists': True},
                },
            ]
        excluded = []
        if not include_done:
            excluded.append('done')
        if not include_cancelled:
            excluded.append('cancelled')
        if excluded:
            query['status'] = {'$nin': excluded}
        cursor = self.collection.find(query).sort('next_run_at', 1).limit(limit)
        return await cursor.to_list(length=limit)

    async def update_item(self, item_id: Any, guild_id: int, changes: Dict[str, Any], *, editor_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Apply validated changes to a scheduled item; returns the updated doc."""
        allowed = {
            'kind',
            'title',
            'content',
            'embed',
            'recurrence',
            'channel_id',
            'event_end_at',
            'location',
            'interval_value',
            'interval_unit',
            'timezone',
            'end_at',
            'max_runs',
            'ping_role_ids',
            'reminders',
            'pin_message',
            'delete_after_minutes',
            'action',
            'giveaway',
        }
        values = {key: changes[key] for key in allowed if key in changes}
        # Whoever last shaped what the item posts or does is the authority checked at dispatch.
        if editor_id is not None and any(key in values for key in ('content', 'embed', 'channel_id', 'kind', 'ping_role_ids', 'action', 'giveaway')):
            values['content_author_id'] = int(editor_id)
        if 'starts_at' in changes:
            values['starts_at'] = changes['starts_at']
            values['next_run_at'] = changes['starts_at']
        if not values:
            return None
        values['updated_at'] = datetime.now(UTC)
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        # Paused items stay editable; they simply do not run until resumed.
        query = {'_id': object_id, 'guild_id': int(guild_id), 'status': {'$in': ['scheduled', 'paused']}}
        if any(key in changes for key in ('starts_at', 'event_end_at', 'reminders', 'end_at')):
            existing = await self.collection.find_one(query)
            if existing is None:
                return None
            starts_at = changes.get('starts_at', existing.get('next_run_at') or existing.get('starts_at'))
            event_end_at = changes.get('event_end_at', existing.get('event_end_at'))
            if event_end_at is not None and ensure_utc(event_end_at) <= ensure_utc(starts_at):
                raise ValueError('event_end_at must be after starts_at.')
            end_at = changes.get('end_at', existing.get('end_at'))
            if end_at is not None and ensure_utc(end_at) <= ensure_utc(starts_at):
                raise ValueError('end_at must be after starts_at.')
            # Reminders restart for the (possibly new) occurrence time.
            values['reminders_done'] = []
            values['next_reminder_at'] = next_reminder_at(starts_at, changes.get('reminders', existing.get('reminders')), [], datetime.now(UTC))
            # Guard both halves of the validated pair against concurrent edits.
            query.update({field: existing.get(field) for field in ('starts_at', 'next_run_at', 'event_end_at')})
        return await self.collection.find_one_and_update(
            query,
            {'$set': values},
            return_document=ReturnDocument.AFTER,
        )

    async def cancel_item(self, item_id: Any, guild_id: int) -> Optional[Dict[str, Any]]:
        """Mark an item cancelled; returns the doc for native-event cleanup."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        return await self.collection.find_one_and_update(
            {'_id': object_id, 'guild_id': int(guild_id), 'status': {'$in': ['scheduled', 'failed', 'paused']}},
            {'$set': {'status': 'cancelled', 'next_reminder_at': None, 'updated_at': datetime.now(UTC)}},
            return_document=ReturnDocument.AFTER,
        )

    async def claim_due_items(self, now: datetime, *, guild_ids: list[int], channel_ids: list[int], owner: str, limit: int = 1) -> List[Dict[str, Any]]:
        """Claim reachable jobs, including expired leases left by a crashed worker."""
        if not guild_ids or not channel_ids:
            return []
        now = ensure_utc(now)
        # Pre-upgrade sending records have no durable attempt. Their outcome is
        # unknowable, so quarantine instead of replaying a potentially accepted send.
        await self.collection.update_many(
            {
                'guild_id': {'$in': [int(guild_id) for guild_id in guild_ids]},
                'channel_id': {'$in': [int(channel_id) for channel_id in channel_ids]},
                'status': 'sending',
                'delivery_protocol': {'$ne': 1},
                '$or': [
                    {'lease_until': {'$lte': now}},
                    {'lease_until': {'$exists': False}, 'updated_at': {'$lte': now - CLAIM_LEASE}},
                ],
            },
            {
                '$set': {
                    'status': 'failed',
                    'last_error': 'Legacy interrupted delivery requires manual channel-history review before retry.',
                    'updated_at': now,
                }
            },
        )
        query = {
            'guild_id': {'$in': [int(guild_id) for guild_id in guild_ids]},
            'channel_id': {'$in': [int(channel_id) for channel_id in channel_ids]},
            'next_run_at': {'$lte': now},
            '$or': [
                {'status': 'scheduled'},
                {'status': 'sending', 'delivery_protocol': 1, 'lease_until': {'$lte': now}},
                {
                    'status': 'sending',
                    'delivery_protocol': 1,
                    'lease_until': {'$exists': False},
                    'updated_at': {'$lte': now - CLAIM_LEASE},
                },
            ],
        }
        claimed: List[Dict[str, Any]] = []
        for _ in range(limit):
            doc = await self.collection.find_one_and_update(
                query,
                {
                    '$set': {
                        'status': 'sending',
                        'delivery_protocol': 1,
                        'updated_at': now,
                        'lease_until': now + CLAIM_LEASE,
                        'claim_owner': owner,
                        'claim_token': secrets.token_hex(16),
                    }
                },
                sort=[('next_run_at', 1)],
                return_document=ReturnDocument.AFTER,
            )
            if not doc:
                break
            claimed.append(doc)
        return claimed

    async def begin_delivery(self, item_id: Any, now: datetime, *, claim_token: str, marker: str, bot_id: int) -> bool:
        """Reserve one external send before contacting Discord; never reset on lease recovery."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return False
        result = await self.collection.update_one(
            {
                '_id': object_id,
                'status': 'sending',
                'claim_token': claim_token,
                'delivery_attempt': {'$exists': False},
                'lease_until': {'$gt': now},
            },
            {'$set': {'delivery_attempt': {'marker': marker, 'bot_id': bot_id, 'started_at': now}}},
        )
        return result.modified_count > 0

    async def resolve_item(self, item_id: Any, now: datetime, *, claim_token: str, history: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Mark a dispatched item done, or advance it when it recurs (until its end date or run limit)."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        identity = {'_id': object_id, 'status': 'sending', 'claim_token': claim_token}
        doc = await self.collection.find_one(identity)
        if not doc:
            return None
        run_count = int(doc.get('run_count') or 0) + (1 if history is None or history.get('ok', True) else 0)
        max_runs = doc.get('max_runs')
        upcoming = None
        if not max_runs or run_count < int(max_runs):
            upcoming = next_occurrence(doc, ensure_utc(doc.get('next_run_at') or now), now)
        if upcoming is not None:
            values = {
                'status': 'scheduled',
                'next_run_at': upcoming,
                'reminders_done': [],
                'next_reminder_at': next_reminder_at(upcoming, doc.get('reminders'), [], now),
            }
        else:
            values = {'status': 'done', 'next_reminder_at': None}
        values.update({'sent_at': now, 'updated_at': now, 'run_count': run_count})
        update: Dict[str, Any] = {
            '$set': values,
            '$unset': {'claim_token': '', 'claim_owner': '', 'lease_until': '', 'delivery_attempt': ''},
        }
        if history is not None:
            update['$push'] = {'history': {'$each': [_history_entry({'at': now, **history})], '$slice': -HISTORY_LIMIT}}
        return await self.collection.find_one_and_update(identity, update, return_document=ReturnDocument.AFTER)

    async def record_history(self, item_id: Any, entry: Dict[str, Any]) -> None:
        """Append to an item's recent send log (manual sends, reminders, partial actions)."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return
        entry = _history_entry({'at': datetime.now(UTC), **entry})
        await self.collection.update_one({'_id': object_id}, {'$push': {'history': {'$each': [entry], '$slice': -HISTORY_LIMIT}}})

    async def pause_item(self, item_id: Any, guild_id: int) -> Optional[Dict[str, Any]]:
        """Stop an item from running (and reminding) until it is resumed."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        return await self.collection.find_one_and_update(
            {'_id': object_id, 'guild_id': int(guild_id), 'status': 'scheduled'},
            {'$set': {'status': 'paused', 'updated_at': datetime.now(UTC)}},
            return_document=ReturnDocument.AFTER,
        )

    async def resume_item(self, item_id: Any, guild_id: int, now: datetime) -> Optional[Dict[str, Any]]:
        """Resume a paused item at its next future run. Raises ValueError when there is none."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return None
        query = {'_id': object_id, 'guild_id': int(guild_id), 'status': 'paused'}
        doc = await self.collection.find_one(query)
        if not doc:
            return None
        upcoming = ensure_utc(doc.get('next_run_at') or doc.get('starts_at'))
        if upcoming <= ensure_utc(now):
            # Runs missed while paused are skipped, not sent in a burst.
            upcoming = next_occurrence(doc, upcoming, now)
            if upcoming is None:
                raise ValueError('This schedule has no future runs left. Edit its time to resume it.')
        query['next_run_at'] = doc.get('next_run_at')
        return await self.collection.find_one_and_update(
            query,
            {
                '$set': {
                    'status': 'scheduled',
                    'next_run_at': upcoming,
                    'reminders_done': [],
                    'next_reminder_at': next_reminder_at(upcoming, doc.get('reminders'), [], now),
                    'updated_at': ensure_utc(now),
                }
            },
            return_document=ReturnDocument.AFTER,
        )

    async def claim_due_reminders(self, now: datetime, *, guild_ids: list[int], channel_ids: list[int], limit: int = 10) -> List[tuple[Dict[str, Any], int]]:
        """Claim reminders that are due, at most once each (a failed send is not retried).

        Returns ``(item, minutes_before)`` pairs. When several reminders became due together
        (e.g. after downtime) only the one closest to the start is sent.
        """
        if not guild_ids or not channel_ids:
            return []
        now = ensure_utc(now)
        cursor = self.collection.find(
            {
                'guild_id': {'$in': [int(guild_id) for guild_id in guild_ids]},
                'channel_id': {'$in': [int(channel_id) for channel_id in channel_ids]},
                'status': 'scheduled',
                'next_reminder_at': {'$lte': now},
            }
        ).limit(limit)
        claimed: List[tuple[Dict[str, Any], int]] = []
        for doc in await cursor.to_list(length=limit):
            run = ensure_utc(doc['next_run_at'])
            done = list(doc.get('reminders_done') or [])
            due = [int(offset) for offset in doc.get('reminders') or [] if offset not in done and run - timedelta(minutes=int(offset)) <= now]
            new_done = done + due
            result = await self.collection.update_one(
                {'_id': doc['_id'], 'status': 'scheduled', 'next_run_at': doc['next_run_at'], 'next_reminder_at': doc['next_reminder_at']},
                {'$set': {'reminders_done': new_done, 'next_reminder_at': next_reminder_at(run, doc.get('reminders'), new_done, now)}},
            )
            if result.modified_count and due and run > now:
                claimed.append((doc, min(due)))
        return claimed

    async def release_claim(self, item_id: Any, *, claim_token: str) -> bool:
        """Return a claimed item to scheduled (used when dispatch is retried later)."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return False
        result = await self.collection.update_one(
            {'_id': object_id, 'status': 'sending', 'claim_token': claim_token},
            {
                '$set': {'status': 'scheduled', 'updated_at': datetime.now(UTC)},
                '$unset': {'claim_token': '', 'claim_owner': '', 'lease_until': ''},
            },
        )
        return result.modified_count > 0

    async def mark_failed(self, item_id: Any, error: str, *, claim_token: str) -> bool:
        """Record a dispatch failure on an item."""
        object_id = _coerce_object_id(item_id)
        if object_id is None:
            return False
        result = await self.collection.update_one(
            {'_id': object_id, 'status': 'sending', 'claim_token': claim_token},
            {
                '$set': {'status': 'failed', 'last_error': str(error)[:500], 'updated_at': datetime.now(UTC)},
                '$unset': {'claim_token': '', 'claim_owner': '', 'lease_until': ''},
            },
        )
        return result.modified_count > 0


class ScheduledMessageDeletionModel(BaseModel):
    """Messages a schedule posted with "auto-delete after"; survives bot restarts."""

    def __init__(self):
        super().__init__('scheduled_message_deletions')

    async def add(self, guild_id: int, channel_id: int, message_id: int, delete_at: datetime) -> None:
        await self.collection.insert_one({'guild_id': int(guild_id), 'channel_id': int(channel_id), 'message_id': int(message_id), 'delete_at': ensure_utc(delete_at)})

    async def claim_due(self, now: datetime, *, guild_ids: list[int], limit: int = 25) -> List[Dict[str, Any]]:
        if not guild_ids:
            return []
        claimed = []
        for _ in range(limit):
            doc = await self.collection.find_one_and_delete(
                {'guild_id': {'$in': [int(guild_id) for guild_id in guild_ids]}, 'delete_at': {'$lte': ensure_utc(now)}},
                sort=[('delete_at', 1)],
            )
            if not doc:
                break
            claimed.append(doc)
        return claimed
