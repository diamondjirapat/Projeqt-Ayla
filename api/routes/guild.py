"""Guild internal HTTP endpoints."""

from collections.abc import Callable
from typing import Any, Optional
from fastapi import FastAPI, Body, HTTPException, Header, Query
from api.dependencies.guild import GuildDependencies
from api.dependencies.validation import validate_dependencies
from config import Config
from utils.greetings import normalize_greetings
from utils.i18n import i18n
from utils.web_validation import parse_integer as _parse_integer
import asyncio
import discord
import logging
from utils.permissions import CAPABILITIES

logger = logging.getLogger(__name__)


def register_routes(
    app: FastAPI,
    provide: Callable[[], GuildDependencies],
) -> dict[str, Callable[..., Any]]:
    validate_dependencies(provide(), GuildDependencies)

    @app.get('/internal/auth/check-admin')
    async def internal_check_admin(
        user_id: int = Header(..., alias='X-User-Id'),
        query_user_id: Optional[int] = Query(None, alias='user_id'),
    ):
        """Check whether the calling user has access to any server dashboard capability.

        The identity is the authenticated X-User-Id; a query user_id is accepted only when it is the
        same user, so this cannot be used as an oracle about other accounts.
        """
        if query_user_id is not None and int(query_user_id) != int(user_id):
            raise HTTPException(status_code=403, detail='You can only check your own access.')
        services = provide()
        is_admin = int(user_id) in Config.OWNER_IDS
        if not is_admin:
            for guild in services.get_all_guilds():
                if await services.get_user_guild_capabilities(user_id, guild.id):
                    is_admin = True
                    break
        return {'is_admin': is_admin}

    @app.get('/internal/guilds/manageable')
    async def internal_get_manageable_guilds(
        user_id: int = Header(..., alias='X-User-Id'),
    ):
        services = provide()
        is_admin = int(user_id) in Config.OWNER_IDS

        guilds = services.get_all_guilds()
        if is_admin:
            all_capabilities = [sorted(CAPABILITIES)] * len(guilds)
        else:
            # Resolve guilds concurrently (bounded, since uncached members cost a REST call each).
            limit = asyncio.Semaphore(10)

            async def capabilities_for(guild: discord.Guild) -> list[str]:
                async with limit:
                    return await services.get_user_guild_capabilities(user_id, guild.id)

            all_capabilities = await asyncio.gather(*(capabilities_for(guild) for guild in guilds))

        manageable = []
        for guild, capabilities in zip(guilds, all_capabilities):
            if capabilities:
                icon_url = ''
                if guild.icon:
                    icon_format = 'gif' if guild.icon.is_animated() else 'webp'
                    icon_url = str(guild.icon.with_format(icon_format).with_size(128))
                manageable.append(
                    {
                        'id': str(guild.id),
                        'name': guild.name,
                        'icon': icon_url,
                        'capabilities': capabilities,
                    }
                )
        return manageable

    @app.get('/internal/guild/greetings')
    async def internal_get_guild_greetings(
        user_id: int = Header(..., alias='X-User-Id'),
        guild_id: int = Query(...),
    ):
        services = provide()
        if not await services.check_user_guild_permission(user_id, guild_id):
            raise HTTPException(status_code=403, detail='You do not have permission to edit greetings for this server.')

        guild = services._find_guild(guild_id)
        if guild is None:
            raise HTTPException(status_code=404, detail='Server not found.')

        user = {'id': user_id, 'username': str(user_id)}

        i18n_svc = getattr(services, 'i18n', i18n)
        guild_locale = await i18n_svc.get_guild_locale(guild_id) or 'en'
        greetings = await services.guild_model.get_greetings_config(guild_id)
        for config in greetings.values():
            config['channel_id'] = str(config['channel_id']) if config['channel_id'] else None

        return {
            'guild_id': str(guild_id),
            'guild_name': guild.name,
            'guild_icon_url': str(guild.icon.url) if guild.icon else '',
            'locale': guild_locale,
            'preview_context': services._guild_preview_context(guild, user),
            'can_edit': True,
            'text_channels': [{'id': str(channel.id), 'name': channel.name} for channel in guild.text_channels],
            'greetings': greetings,
        }

    @app.post('/internal/guild/greetings')
    async def internal_save_guild_greetings(
        user_id: int = Header(..., alias='X-User-Id'),
        data: dict = Body(...),
    ):
        services = provide()
        guild_id = _parse_integer(data.get('guild_id'), 'guild_id', minimum=1)
        if not await services.check_user_guild_permission(user_id, guild_id):
            raise HTTPException(status_code=403, detail='You do not have permission to edit greetings for this server.')

        guild = services._find_guild(guild_id)
        if guild is None:
            raise HTTPException(status_code=404, detail='Server not found.')

        if not isinstance(data.get('greetings'), dict):
            raise HTTPException(status_code=400, detail='greetings must be an object.')

        greetings = normalize_greetings(data['greetings'])
        for kind, config in greetings.items():
            channel_id = config['channel_id']
            # Unbound greetings stay silent until a channel is selected.
            if channel_id is not None:
                channel = guild.get_channel(channel_id)
                if channel is None or not isinstance(channel, discord.TextChannel):
                    raise HTTPException(
                        status_code=400,
                        detail=f'{kind}.channel_id must identify a text channel in this server.',
                    )

        await services.guild_model.set_greetings_config(guild_id, greetings)
        response_greetings = {kind: {**config, 'channel_id': str(config['channel_id']) if config['channel_id'] else None} for kind, config in greetings.items()}
        return {'success': True, 'greetings': response_greetings}

    @app.post('/internal/guild/reaction-roles/generate')
    async def internal_generate_reaction_role_message(
        user_id: int = Header(..., alias='X-User-Id'),
        data: dict = Body(...),
    ):
        services = provide()
        guild_id = _parse_integer(data.get('guild_id'), 'guild_id', minimum=1)
        channel_id = _parse_integer(data.get('channel_id'), 'channel_id', minimum=1)

        can_edit = await services.check_user_guild_permission(user_id, guild_id)
        if not can_edit:
            raise HTTPException(status_code=403, detail='You do not have permission to edit settings for this server.')

        guild = services._find_guild(guild_id)
        if not guild:
            raise HTTPException(status_code=404, detail='Guild not found')

        channel = guild.get_channel(channel_id)
        if channel is None or not isinstance(channel, discord.TextChannel):
            raise HTTPException(status_code=400, detail='channel_id must identify a text channel in this server.')

        # The editor may only post where they could post themselves.
        member = guild.get_member(int(user_id))
        if member is None and int(user_id) not in Config.OWNER_IDS:
            raise HTTPException(status_code=403, detail='You are not a member of this server.')
        if member is not None:
            permissions = channel.permissions_for(member)
            if not (permissions.view_channel and permissions.send_messages):
                raise HTTPException(status_code=403, detail='You cannot send messages in that channel.')

        i18n_svc = getattr(services, 'i18n', i18n)
        guild_locale = await i18n_svc.get_guild_locale(guild_id) or 'en'
        default_title = i18n_svc.get_text('reactionrole.defaults.title', guild_locale)
        default_desc = i18n_svc.get_text('reactionrole.defaults.description', guild_locale)
        title = str(data.get('title') or '').strip() or default_title
        description = str(data.get('description') or '').strip() or default_desc
        if len(title) > 256:
            raise HTTPException(status_code=400, detail='title must be 256 characters or fewer.')
        if len(description) > 4096:
            raise HTTPException(status_code=400, detail='description must be 4096 characters or fewer.')

        embed = discord.Embed(title=title, description=description, color=discord.Color.blue())
        try:
            msg = await channel.send(embed=embed)
        except discord.Forbidden:
            raise HTTPException(status_code=403, detail='The bot cannot send messages in that channel.') from None
        except discord.HTTPException:
            logger.exception('Reaction-role message could not be sent in guild %s', guild_id)
            raise HTTPException(status_code=502, detail='Discord rejected the message. Try again.') from None
        return {'message_id': str(msg.id), 'channel_id': str(channel.id)}

    return {
        'internal_check_admin': internal_check_admin,
        'internal_get_manageable_guilds': internal_get_manageable_guilds,
        'internal_get_guild_greetings': internal_get_guild_greetings,
        'internal_save_guild_greetings': internal_save_guild_greetings,
        'internal_generate_reaction_role_message': internal_generate_reaction_role_message,
    }
