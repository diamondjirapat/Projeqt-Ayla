"""Custom command options: validation shared by the web API and the bot runtime.

Options are optional fields on a ``custom_commands`` document. Snowflakes are
stored as strings so they survive JSON round trips through the web client.
"""

import re
import time
from collections.abc import Iterable
from typing import Any

from utils.role_delegation import assignable_role_problem as assignable_role_problem, delegation_problem

NAME_PATTERN = re.compile(r'^[a-z0-9_-]{1,32}$')
ROLE_ACTION_TYPES = ('add_role', 'remove_role', 'toggle_role')
ACTION_TARGETS = ('author', 'mentioned')
RESPONSE_MODES = ('channel', 'reply', 'dm')

MAX_ALIASES = 10
MAX_ACTIONS = 10
MAX_REQUIRED_ROLES = 25
MAX_ALLOWED_CHANNELS = 50
MAX_RANDOM_RESPONSES = 20
MAX_RESPONSE_LENGTH = 2000
MAX_COOLDOWN_SECONDS = 24 * 60 * 60

OPTION_DEFAULTS: dict[str, Any] = {
    'aliases': [],
    'actions': [],
    'required_role_ids': [],
    'allowed_channel_ids': [],
    'cooldown_seconds': 0,
    'response_mode': 'channel',
    'delete_trigger': False,
    'random_responses': [],
}
OPTION_FIELDS = tuple(OPTION_DEFAULTS)


def _snowflake(value: Any, field: str) -> str:
    text = str(value).strip() if value is not None else ''
    if not text.isdigit() or not 15 <= len(text) <= 20:
        raise ValueError(f'{field} must contain Discord IDs.')
    return text


def _snowflakes(raw: Any, field: str, limit: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f'{field} must be a list.')
    values = list(dict.fromkeys(_snowflake(item, field) for item in raw))
    if len(values) > limit:
        raise ValueError(f'{field} allows at most {limit} entries.')
    return values


def normalize_command_name(raw: Any) -> str:
    return str(raw or '').strip().lower()


def normalize_command_options(raw: dict, *, partial: bool = False) -> dict[str, Any]:
    """Validate option shapes. With ``partial`` only the fields present are returned."""
    if not isinstance(raw, dict):
        raise ValueError('Command options must be an object.')
    result: dict[str, Any] = {}

    def wanted(field: str) -> bool:
        return field in raw or not partial

    if wanted('aliases'):
        aliases_raw = raw.get('aliases') or []
        if not isinstance(aliases_raw, list):
            raise ValueError('aliases must be a list.')
        aliases = list(dict.fromkeys(normalize_command_name(alias) for alias in aliases_raw if str(alias or '').strip()))
        if len(aliases) > MAX_ALIASES:
            raise ValueError(f'A command can have at most {MAX_ALIASES} aliases.')
        for alias in aliases:
            if not NAME_PATTERN.match(alias):
                raise ValueError(f"Alias '{alias}' may only use lowercase letters, numbers, dashes and underscores (max 32).")
        result['aliases'] = aliases

    if wanted('actions'):
        actions_raw = raw.get('actions') or []
        if not isinstance(actions_raw, list):
            raise ValueError('actions must be a list.')
        if len(actions_raw) > MAX_ACTIONS:
            raise ValueError(f'A command can have at most {MAX_ACTIONS} actions.')
        actions = []
        for action in actions_raw:
            if not isinstance(action, dict):
                raise ValueError('Each action must be an object.')
            kind = str(action.get('type', '')).strip()
            if kind not in ROLE_ACTION_TYPES:
                raise ValueError(f'Action type must be one of: {", ".join(ROLE_ACTION_TYPES)}.')
            target = str(action.get('target', 'author') or 'author').strip()
            if target not in ACTION_TARGETS:
                raise ValueError(f'Action target must be one of: {", ".join(ACTION_TARGETS)}.')
            actions.append({'type': kind, 'role_id': _snowflake(action.get('role_id'), 'actions.role_id'), 'target': target})
        result['actions'] = actions

    if wanted('required_role_ids'):
        result['required_role_ids'] = _snowflakes(raw.get('required_role_ids'), 'required_role_ids', MAX_REQUIRED_ROLES)

    if wanted('allowed_channel_ids'):
        result['allowed_channel_ids'] = _snowflakes(raw.get('allowed_channel_ids'), 'allowed_channel_ids', MAX_ALLOWED_CHANNELS)

    if wanted('cooldown_seconds'):
        cooldown = raw.get('cooldown_seconds', 0)
        if isinstance(cooldown, bool) or not isinstance(cooldown, int) or not 0 <= cooldown <= MAX_COOLDOWN_SECONDS:
            raise ValueError(f'cooldown_seconds must be a whole number from 0 to {MAX_COOLDOWN_SECONDS}.')
        result['cooldown_seconds'] = cooldown

    if wanted('response_mode'):
        mode = str(raw.get('response_mode') or 'channel').strip()
        if mode not in RESPONSE_MODES:
            raise ValueError(f'response_mode must be one of: {", ".join(RESPONSE_MODES)}.')
        result['response_mode'] = mode

    if wanted('delete_trigger'):
        delete_trigger = raw.get('delete_trigger', False)
        if not isinstance(delete_trigger, bool):
            raise ValueError('delete_trigger must be true or false.')
        result['delete_trigger'] = delete_trigger

    if wanted('random_responses'):
        responses_raw = raw.get('random_responses') or []
        if not isinstance(responses_raw, list):
            raise ValueError('random_responses must be a list.')
        responses = [str(item).strip() for item in responses_raw if str(item or '').strip()]
        if len(responses) > MAX_RANDOM_RESPONSES:
            raise ValueError(f'A command can have at most {MAX_RANDOM_RESPONSES} random responses.')
        if any(len(item) > MAX_RESPONSE_LENGTH for item in responses):
            raise ValueError(f'Each random response must be {MAX_RESPONSE_LENGTH} characters or fewer.')
        result['random_responses'] = responses

    return result


def command_options(cmd: dict) -> dict[str, Any]:
    """A stored command's options with defaults for commands saved before options existed."""
    return {field: cmd.get(field, default) for field, default in OPTION_DEFAULTS.items()}


def validate_options_for_guild(options: dict[str, Any], guild: Any, editor: Any) -> None:
    """Check roles and channels belong to the guild and the editor may delegate the roles.

    Raises ``ValueError`` with a message suitable for the dashboard.
    """
    bot_member = getattr(guild, 'me', None)
    for action in options.get('actions', []):
        role = guild.get_role(int(action['role_id']))
        problem = assignable_role_problem(role, bot_member)
        if problem:
            raise ValueError(problem)
        problem = delegation_problem(role, editor)
        if problem:
            raise ValueError(problem)
    for role_id in options.get('required_role_ids', []):
        if guild.get_role(int(role_id)) is None:
            raise ValueError('A required role does not belong to this server.')
    for channel_id in options.get('allowed_channel_ids', []):
        if guild.get_channel(int(channel_id)) is None:
            raise ValueError('An allowed channel does not belong to this server.')


def conflicting_names(names: Iterable[str], existing_commands: Iterable[dict], *, ignore_name: str = '') -> list[str]:
    """Names (or aliases) already used by another custom command in the guild."""
    taken: set[str] = set()
    for cmd in existing_commands:
        if cmd.get('name') == ignore_name:
            continue
        taken.add(cmd.get('name', ''))
        taken.update(cmd.get('aliases') or [])
    return sorted(set(names) & taken)


class CommandCooldowns:
    """Per-user cooldowns for one bot process (the guild's primary bot answers every trigger)."""

    def __init__(self, clock=time.monotonic, max_entries: int = 50_000):
        self._clock = clock
        self._max_entries = max_entries
        self._until: dict[tuple[int, str, int], float] = {}

    def remaining(self, guild_id: int, name: str, user_id: int) -> float:
        until = self._until.get((guild_id, name, user_id))
        if until is None:
            return 0.0
        left = until - self._clock()
        if left <= 0:
            self._until.pop((guild_id, name, user_id), None)
            return 0.0
        return left

    def start(self, guild_id: int, name: str, user_id: int, seconds: int) -> None:
        if seconds <= 0:
            return
        if len(self._until) >= self._max_entries:
            now = self._clock()
            self._until = {key: until for key, until in self._until.items() if until > now}
            while len(self._until) >= self._max_entries:
                self._until.pop(next(iter(self._until)))
        self._until[(guild_id, name, user_id)] = self._clock() + seconds
