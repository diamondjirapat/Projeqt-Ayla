"""Who may automate which roles: shared by custom commands and scheduled actions."""

from typing import Any, Optional


def is_superuser(member: Any) -> bool:
    """Server owner or administrator: trusted with any role the bot can manage."""
    guild = getattr(member, 'guild', None)
    if guild is not None and getattr(guild, 'owner_id', None) == getattr(member, 'id', None):
        return True
    return bool(getattr(getattr(member, 'guild_permissions', None), 'administrator', False))


def assignable_role_problem(role: Any, bot_member: Any) -> Optional[str]:
    """Why the bot cannot hand out *role*, or None when it can."""
    if role is None:
        return 'That role no longer exists.'
    if role.is_default() or getattr(role, 'managed', False):
        return f"'{role.name}' is managed by Discord or an integration and cannot be assigned."
    if bot_member is not None and role >= bot_member.top_role:
        return f"'{role.name}' is above the bot's highest role; move the bot's role higher first."
    return None


def delegation_problem(role: Any, editor: Any) -> Optional[str]:
    """Why *editor* may not automate *role* (mirrors the permission-matrix delegation rule)."""
    if is_superuser(editor):
        return None
    if editor is None or role >= editor.top_role:
        return f"You can only automate roles below your highest role ('{role.name}' is not)."
    if role.permissions.administrator:
        return f"Only administrators can automate a role with Administrator ('{role.name}')."
    return None


async def resolve_editor(guild: Any, user_id: int) -> Any:
    """The editing member, fetched when not cached; None when they are not in the server."""
    member = guild.get_member(int(user_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            member = None
    return member
