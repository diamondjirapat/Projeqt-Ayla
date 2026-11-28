import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.scheduler_models import (
    CLAIM_LEASE,
    MAX_CLAIM_PER_TICK,
    MAX_ROLE_ACTION_MEMBERS,
    MESSAGE_KINDS,
    SCHEDULER_KINDS,
    SCHEDULER_RECURRENCES,
    STALE_AFTER,
    ScheduledItemModel,
    ScheduledMessageDeletionModel,
    ensure_utc,
    normalize_scheduler_embed,
    serialize_scheduler_item,
    validate_scheduler_payload,
)
from utils.i18n import i18n
from utils.role_delegation import assignable_role_problem, delegation_problem
from runtime.bots import eligible_bot
from services.scheduler_delivery import DeliveryUncertain, delivery_marker, reconcile_delivery

logger = logging.getLogger(__name__)

DEFAULT_SCHEDULER_EMBED_COLOR = '#5865f2'


def render_scheduler_template(template: str, values: Dict[str, str]) -> str:
    """Replace ``{server}``, ``{channel}``, and ``{date}`` placeholders."""
    rendered = str(template or '')
    for name, value in values.items():
        rendered = rendered.replace(f'{{{name}}}', value)
    return rendered


def build_scheduler_embed(
    item: Dict[str, Any],
    guild_name: str = '',
    channel_name: str = '',
    locale: str = 'en',
) -> discord.Embed:
    """Construct the announcement embed for a scheduled item."""
    embed_config = normalize_scheduler_embed(item.get('embed'))
    values = {'server': guild_name, 'channel': f'#{channel_name}' if channel_name else '', 'date': ''}
    default_title = i18n.get_text('scheduler.defaults.announcement_title', locale)
    title_source = item.get('title') or embed_config.get('title') or default_title
    title = render_scheduler_template(title_source, values)
    description_source = embed_config.get('description') or item.get('content', '')
    description = render_scheduler_template(description_source, values)
    raw_color = embed_config.get('color', DEFAULT_SCHEDULER_EMBED_COLOR)
    try:
        color = discord.Color(int(raw_color.removeprefix('#'), 16))
    except ValueError:
        color = discord.Color.blurple()
    embed = discord.Embed(title=title[:256], description=description[:4000], color=color)
    thumbnail_url = render_scheduler_template(embed_config.get('thumbnail_url', ''), values)
    image_url = render_scheduler_template(embed_config.get('image_url', ''), values)
    if thumbnail_url.startswith(('http://', 'https://')):
        embed.set_thumbnail(url=thumbnail_url)
    if image_url.startswith(('http://', 'https://')):
        embed.set_image(url=image_url)
    footer = render_scheduler_template(embed_config.get('footer', ''), values)
    if footer:
        footer_icon = render_scheduler_template(embed_config.get('footer_icon_url', ''), values)
        if footer_icon.startswith(('http://', 'https://')):
            embed.set_footer(text=footer[:2048], icon_url=footer_icon)
        else:
            embed.set_footer(text=footer[:2048])
    return embed


def describe_scheduler_payload_error(exc: ValueError) -> str:
    """Map a payload validation error to a scheduler locale message key."""
    message = str(exc)
    if 'must be in the future' in message:
        return 'scheduler.past_time'
    if 'ISO-8601' in message:
        return 'scheduler.invalid_datetime'
    return 'scheduler.invalid_field'


class Scheduler(commands.Cog):
    """Scheduled announcements and Discord events with calendar management."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.scheduler_model = ScheduledItemModel()
        self.deletion_model = ScheduledMessageDeletionModel()
        self.worker_id = secrets.token_hex(16)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self.check_schedules.start()

    async def cog_unload(self):
        task = self.check_schedules.get_task()
        self.check_schedules.cancel()
        if task:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def cog_before_invoke(self, ctx: commands.Context):
        """Automatically defer slash commands to prevent timeout."""
        if ctx.interaction and not ctx.interaction.response.is_done():
            await ctx.defer()

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.check_schedules.is_running():
            self.check_schedules.start()
        logger.info(f'{self.__class__.__name__} cog loaded successfully')

    @tasks.loop(seconds=30)
    async def check_schedules(self):
        """Periodic background task to dispatch due scheduled items."""
        try:
            guild_ids, channel_ids = [], []
            for guild in self.bot.guilds:
                if guild.me is None:
                    continue
                for channel in guild.text_channels:
                    permissions = channel.permissions_for(guild.me)
                    if not permissions.send_messages or not permissions.embed_links:
                        continue
                    owner = eligible_bot(guild.id, channel.id)
                    if owner is None or owner is self.bot:
                        guild_ids.append(guild.id)
                        channel_ids.append(channel.id)
            # Claim immediately before dispatch so queued work cannot outlive its lease.
            for _ in range(MAX_CLAIM_PER_TICK):
                now = datetime.now(UTC)
                due = await self.scheduler_model.claim_due_items(now, guild_ids=guild_ids, channel_ids=channel_ids, owner=self.worker_id)
                if not due:
                    break
                item = due[0]
                try:
                    await asyncio.wait_for(self.dispatch_item(item, now), CLAIM_LEASE.total_seconds() / 2)
                except asyncio.CancelledError:
                    await self.scheduler_model.release_claim(item['_id'], claim_token=item['claim_token'])
                    raise
                except DeliveryUncertain:
                    logger.warning(f'Scheduled item {item.get("_id")} awaits delivery reconciliation')
                except Exception as e:
                    logger.error(f'Error dispatching scheduled item {item.get("_id")}: {e}')
                    await self.scheduler_model.mark_failed(item['_id'], str(e), claim_token=item['claim_token'])
            await self.send_due_reminders(guild_ids, channel_ids)
            await self.delete_due_messages(sorted(set(guild_ids)))
        except Exception as e:
            logger.error(f'Error in check_schedules task loop: {e}')

    @check_schedules.before_loop
    async def before_check_schedules(self):
        await self.bot.wait_until_ready()

    @staticmethod
    def mentions_for(guild: discord.Guild, channel: Any, item: Dict[str, Any]) -> discord.AllowedMentions:
        """Allow @everyone/role pings only when whoever last wrote the content may ping in that channel."""
        author_id = int(item.get('content_author_id') or item.get('creator_id') or 0)
        author = guild.get_member(author_id) if author_id else None
        can_ping = False
        if author is not None:
            try:
                can_ping = bool(channel.permissions_for(author).mention_everyone)
            except Exception:
                can_ping = False
        if can_ping:
            return discord.AllowedMentions(everyone=True, roles=True, users=True, replied_user=False)
        # Chosen ping roles still ping when the role itself is mentionable by anyone.
        mentionable = [role for role in Scheduler.ping_roles(guild, item) if getattr(role, 'mentionable', False)]
        return discord.AllowedMentions(everyone=False, roles=mentionable or False, users=True, replied_user=False)

    @staticmethod
    def ping_roles(guild: discord.Guild, item: Dict[str, Any]) -> list:
        roles = [guild.get_role(int(role_id)) for role_id in item.get('ping_role_ids') or []]
        return [role for role in roles if role is not None]

    @staticmethod
    def with_pings(guild: discord.Guild, item: Dict[str, Any], content: str) -> str:
        pings = ' '.join(role.mention for role in Scheduler.ping_roles(guild, item))
        return f'{pings}\n{content}' if pings and content else (pings or content)

    def template_values(self, guild: Optional[discord.Guild], channel: Any, item: Dict[str, Any]) -> Dict[str, str]:
        """Build placeholder values for announcement templates."""
        starts_at = ensure_utc(item.get('next_run_at') or item.get('starts_at') or datetime.now(UTC))
        return {
            'server': str(getattr(guild, 'name', '') or ''),
            'channel': str(getattr(channel, 'mention', '') or ''),
            'date': f'<t:{int(starts_at.timestamp())}:F>',
        }

    async def create_native_event(self, guild: discord.Guild, channel: Any, payload: Dict[str, Any]) -> Optional[int]:
        """Create the Discord scheduled event for an event-kind payload."""
        starts_at = ensure_utc(payload['starts_at'])
        event_end_at = ensure_utc(payload.get('event_end_at') or (starts_at + timedelta(hours=1)))
        if event_end_at <= starts_at:
            event_end_at = starts_at + timedelta(hours=1)
        location = (payload.get('location') or '').strip() or f'#{getattr(channel, "name", "events")}'
        guild_locale = await i18n.resolve_guild_locale(getattr(guild, 'id', None) or payload.get('guild_id'))
        default_event_name = i18n.get_text('scheduler.defaults.event_name', guild_locale)
        event = await guild.create_scheduled_event(
            name=(payload.get('title') or default_event_name)[:100],
            description=payload.get('content', '')[:1000],
            start_time=starts_at,
            end_time=event_end_at,
            location=location[:100],
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
        )
        return int(event.id)

    async def delete_native_event(self, guild: discord.Guild, discord_event_id: Any) -> None:
        """Delete a previously created Discord scheduled event, if it still exists."""
        if not discord_event_id:
            return
        try:
            event = guild.get_scheduled_event(int(discord_event_id))
            if event is None:
                event = await guild.fetch_scheduled_event(int(discord_event_id))
            await event.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError, TypeError) as e:
            logger.debug(f'Could not delete native scheduled event {discord_event_id}: {e}')

    async def sync_native_event(self, guild: discord.Guild, item: Dict[str, Any]) -> None:
        """Align the native Discord event with a rescheduled item."""
        discord_event_id = item.get('discord_event_id')
        if item.get('kind') != 'event':
            if discord_event_id:
                await self.delete_native_event(guild, discord_event_id)
                await self.scheduler_model.collection.update_one({'_id': item['_id'], 'discord_event_id': discord_event_id}, {'$set': {'discord_event_id': None}})
            return
        try:
            if not discord_event_id:
                channel = guild.get_channel(int(item['channel_id']))
                discord_event_id = await self.create_native_event(guild, channel, item)
                try:
                    query = {'_id': item['_id'], 'kind': 'event', 'status': 'scheduled', 'discord_event_id': None}
                    if 'updated_at' in item:
                        query['updated_at'] = item['updated_at']
                    result = await self.scheduler_model.collection.update_one(query, {'$set': {'discord_event_id': discord_event_id}})
                    if not result.matched_count:
                        await self.delete_native_event(guild, discord_event_id)
                except BaseException:
                    await self.delete_native_event(guild, discord_event_id)
                    raise
                return
            event = guild.get_scheduled_event(int(discord_event_id))
            if event is None:
                event = await guild.fetch_scheduled_event(int(discord_event_id))
            starts_at = ensure_utc(item.get('next_run_at') or item.get('starts_at'))
            event_end_at = item.get('event_end_at')
            event_end_at = ensure_utc(event_end_at) if event_end_at else starts_at + timedelta(hours=1)
            if event_end_at <= starts_at:
                event_end_at = starts_at + timedelta(hours=1)
            channel = guild.get_channel(int(item.get('channel_id') or 0))
            guild_locale = await i18n.resolve_guild_locale(getattr(guild, 'id', None) or item.get('guild_id'))
            default_event_name = i18n.get_text('scheduler.defaults.event_name', guild_locale)
            await event.edit(
                name=(item.get('title') or default_event_name)[:100],
                description=item.get('content', '')[:1000],
                start_time=starts_at,
                end_time=event_end_at,
                location=(item.get('location') or f'#{getattr(channel, "name", "events")}')[:100],
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError, TypeError) as e:
            logger.debug(f'Could not sync native scheduled event {discord_event_id}: {e}')

    async def schedule_item(
        self,
        guild: discord.Guild,
        channel: Any,
        creator_id: int,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Persist an item, creating its native Discord event first for event kinds."""
        discord_event_id = None
        if payload.get('kind') == 'event':
            discord_event_id = await self.create_native_event(guild, channel, payload)
        try:
            return await self.scheduler_model.create_item(guild.id, channel.id, creator_id, payload, discord_event_id=discord_event_id)
        except BaseException:
            if discord_event_id:
                await self.delete_native_event(guild, discord_event_id)
            raise

    async def cancel_item(self, guild: discord.Guild, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Cancel an item and remove its native Discord event."""
        cancelled = await self.scheduler_model.cancel_item(item.get('_id'), item.get('guild_id'))
        if cancelled:
            await self.delete_native_event(guild, cancelled.get('discord_event_id'))
        return cancelled

    async def dispatch_item(self, item: Dict[str, Any], now: datetime) -> None:
        """Run one claimed item, then mark it done or advance its recurrence."""
        next_run_at = ensure_utc(item.get('next_run_at') or now)
        if now - next_run_at > STALE_AFTER and not item.get('delivery_attempt'):
            logger.info(f'Skipping stale scheduled item {item.get("_id")} from {next_run_at.isoformat()}')
            await self.scheduler_model.resolve_item(item['_id'], now, claim_token=item['claim_token'])
            return
        guild = self.bot.get_guild(int(item.get('guild_id') or 0))
        if guild is None:
            raise RuntimeError('Server not found.')
        channel = guild.get_channel(int(item.get('channel_id') or 0))
        if channel is None or not isinstance(channel, discord.TextChannel):
            raise RuntimeError('Announcement channel not found.')
        kind = item.get('kind', 'announcement')
        if item.get('delivery_attempt'):
            if kind in MESSAGE_KINDS:
                await reconcile_delivery(self.scheduler_model, item, channel, now)
            else:
                # Actions and giveaways cannot be confirmed from channel history: never rerun them blindly.
                await self.scheduler_model.mark_failed(item['_id'], 'Interrupted while running. Check the result in Discord before retrying.', claim_token=item['claim_token'])
            return
        if kind not in MESSAGE_KINDS:
            marker = delivery_marker(item)
            if not await self.scheduler_model.begin_delivery(item['_id'], datetime.now(UTC), claim_token=item['claim_token'], marker=marker, bot_id=self.bot.user.id):
                return
            try:
                entry = await self.run_item(guild, channel, item)
            except Exception as exc:
                await self.scheduler_model.record_history(item['_id'], {'ok': False, 'kind': kind, 'detail': str(exc)[:300]})
                await self.scheduler_model.mark_failed(item['_id'], str(exc), claim_token=item['claim_token'])
                return
            await self.scheduler_model.resolve_item(item['_id'], now, claim_token=item['claim_token'], history=entry)
            return

        values = self.template_values(guild, channel, item)
        content = self.with_pings(guild, item, render_scheduler_template(item.get('content', ''), values))
        guild_locale = await i18n.resolve_guild_locale(getattr(guild, 'id', None) or item.get('guild_id'))
        embed = build_scheduler_embed(item, getattr(guild, 'name', ''), getattr(channel, 'name', ''), locale=guild_locale)
        marker = delivery_marker(item)
        footer = str(embed.footer.text or '')
        embed.set_footer(text=f'{footer} · {marker}' if footer else marker, icon_url=embed.footer.icon_url)
        if not await self.scheduler_model.begin_delivery(item['_id'], datetime.now(UTC), claim_token=item['claim_token'], marker=marker, bot_id=self.bot.user.id):
            return
        try:
            message = await channel.send(content=content, embed=embed, allowed_mentions=self.mentions_for(guild, channel, item))
        except Exception as exc:
            raise DeliveryUncertain('Discord send outcome requires reconciliation') from exc
        detail = await self.after_post(guild, message, item)
        if item.get('kind') == 'event' and not item.get('discord_event_id'):
            try:
                discord_event_id = await self.create_native_event(
                    guild,
                    channel,
                    {
                        **item,
                        'starts_at': next_run_at,
                    },
                )
                await self.scheduler_model.collection.update_one({'_id': item.get('_id')}, {'$set': {'discord_event_id': discord_event_id}})
            except (discord.Forbidden, discord.HTTPException) as e:
                logger.warning(f'Scheduled event announcement posted but native event failed: {e}')
        entry = {'ok': True, 'kind': 'post', 'message_id': getattr(message, 'id', None), 'channel_id': channel.id}
        if detail:
            entry['detail'] = detail
        try:
            await self.scheduler_model.resolve_item(item['_id'], now, claim_token=item['claim_token'], history=entry)
        except Exception as exc:
            raise DeliveryUncertain('Discord accepted the message; completion requires reconciliation') from exc

    async def after_post(self, guild: discord.Guild, message: Any, item: Dict[str, Any]) -> str:
        """Pin and/or queue auto-deletion for a posted message. Returns a note when something failed."""
        problems = []
        if item.get('pin_message') and message is not None:
            try:
                await message.pin(reason='Scheduled post')
            except (discord.Forbidden, discord.HTTPException):
                problems.append('Could not pin the message (needs Pin Messages).')
        minutes = int(item.get('delete_after_minutes') or 0)
        if minutes and message is not None and getattr(message, 'id', None):
            try:
                await self.deletion_model.add(guild.id, message.channel.id, message.id, datetime.now(UTC) + timedelta(minutes=minutes))
            except Exception as e:
                logger.warning(f'Could not queue scheduled message deletion: {e}')
                problems.append('Could not schedule the auto-delete.')
        return ' '.join(problems)

    async def run_item(self, guild: discord.Guild, channel: Any, item: Dict[str, Any], *, manual: bool = False) -> Dict[str, Any]:
        """Do what an item does once and describe the outcome for its history.

        Message kinds are only run here for "send now"; scheduled message delivery goes
        through ``dispatch_item`` so it can be reconciled exactly once.
        """
        kind = item.get('kind', 'announcement')
        if kind == 'giveaway':
            config = item.get('giveaway') or {}
            cog = self.bot.get_cog('Giveaway')
            if cog is None:
                raise RuntimeError('The giveaway module is not loaded.')
            host_id = int(item.get('content_author_id') or item.get('creator_id') or self.bot.user.id)
            if item.get('content') or item.get('ping_role_ids'):
                text = self.with_pings(guild, item, render_scheduler_template(item.get('content', ''), self.template_values(guild, channel, item)))
                await channel.send(content=text, allowed_mentions=self.mentions_for(guild, channel, item))
            message = await cog.post_giveaway(
                channel,
                host_id,
                config['prize'],
                int(config.get('winners_count') or 1),
                timedelta(minutes=int(config['duration_minutes'])),
                config.get('title') or None,
            )
            detail = await self.after_post(guild, message, {**item, 'delete_after_minutes': 0})
            return {'ok': True, 'kind': 'giveaway', 'manual': manual, 'message_id': message.id, 'channel_id': channel.id, 'detail': detail}
        if kind == 'action':
            detail = await self.run_action(guild, channel, item)
            entry = {'ok': True, 'kind': 'action', 'manual': manual, 'detail': detail}
            if str(item.get('content') or '').strip():
                text = self.with_pings(guild, item, render_scheduler_template(item['content'], self.template_values(guild, channel, item)))
                message = await channel.send(content=text, allowed_mentions=self.mentions_for(guild, channel, item))
                entry.update({'message_id': message.id, 'channel_id': channel.id})
                note = await self.after_post(guild, message, item)
                if note:
                    entry['detail'] = f'{detail} {note}'.strip()
            return entry
        values = self.template_values(guild, channel, item)
        content = self.with_pings(guild, item, render_scheduler_template(item.get('content', ''), values))
        guild_locale = await i18n.resolve_guild_locale(guild.id)
        embed = build_scheduler_embed(item, guild.name, getattr(channel, 'name', ''), locale=guild_locale)
        message = await channel.send(content=content, embed=embed, allowed_mentions=self.mentions_for(guild, channel, item))
        detail = await self.after_post(guild, message, item)
        return {'ok': True, 'kind': 'post', 'manual': manual, 'message_id': message.id, 'channel_id': channel.id, 'detail': detail}

    async def run_action(self, guild: discord.Guild, channel: Any, item: Dict[str, Any]) -> str:
        """Lock/unlock a channel or add/remove a role for members; returns a summary."""
        action = item.get('action') or {}
        action_type = action.get('type')
        reason = f'Scheduled action {item.get("_id")}'
        if action_type in ('lock_channel', 'unlock_channel'):
            target = guild.get_channel(int(action.get('channel_id') or item.get('channel_id') or 0))
            if target is None or not hasattr(target, 'set_permissions'):
                raise RuntimeError('The channel to lock or unlock no longer exists.')
            overwrite = target.overwrites_for(guild.default_role)
            overwrite.send_messages = False if action_type == 'lock_channel' else None
            await target.set_permissions(guild.default_role, overwrite=overwrite, reason=reason)
            return f'{"Locked" if action_type == "lock_channel" else "Unlocked"} #{target.name}.'
        if action_type in ('add_role', 'remove_role'):
            role = guild.get_role(int(action.get('role_id') or 0))
            problem = assignable_role_problem(role, guild.me)
            if problem:
                raise RuntimeError(problem)
            if not guild.me.guild_permissions.manage_roles:
                raise RuntimeError('The bot needs the Manage Roles permission.')
            # Re-check at run time: whoever set this up must still be allowed to hand out the role.
            author = guild.get_member(int(item.get('content_author_id') or item.get('creator_id') or 0))
            problem = delegation_problem(role, author)
            if problem:
                raise RuntimeError(f'The member who scheduled this can no longer manage that role. {problem}')
            filter_role = guild.get_role(int(action['filter_role_id'])) if action.get('filter_role_id') else None
            if action.get('filter_role_id') and filter_role is None:
                raise RuntimeError('The "members with role" filter role no longer exists.')
            pool = filter_role.members if filter_role is not None else (role.members if action_type == 'remove_role' else guild.members)
            adding = action_type == 'add_role'
            pending = [member for member in pool if not member.bot and ((role not in member.roles) if adding else (role in member.roles))]
            changed = failed = 0
            for member in pending[:MAX_ROLE_ACTION_MEMBERS]:
                try:
                    await (member.add_roles if adding else member.remove_roles)(role, reason=reason)
                    changed += 1
                except discord.HTTPException:
                    failed += 1
            summary = f'{"Added" if adding else "Removed"} @{role.name} {"to" if adding else "from"} {changed} member(s).'
            if failed:
                summary += f' {failed} could not be updated.'
            if len(pending) > MAX_ROLE_ACTION_MEMBERS:
                summary += f' {len(pending) - MAX_ROLE_ACTION_MEMBERS} more were skipped (limit {MAX_ROLE_ACTION_MEMBERS} per run).'
            return summary
        raise RuntimeError('This scheduled action has nothing to do.')

    async def send_now(self, guild: discord.Guild, item: Dict[str, Any]) -> Dict[str, Any]:
        """Run an item immediately without changing its schedule; recorded in its history."""
        channel = guild.get_channel(int(item.get('channel_id') or 0))
        if channel is None or not isinstance(channel, discord.TextChannel):
            raise RuntimeError('Announcement channel not found.')
        try:
            entry = await self.run_item(guild, channel, item, manual=True)
        except Exception as exc:
            entry = {'ok': False, 'kind': item.get('kind', 'post'), 'manual': True, 'detail': str(exc)[:300]}
        await self.scheduler_model.record_history(item['_id'], entry)
        return entry

    async def send_due_reminders(self, guild_ids: list[int], channel_ids: list[int]) -> None:
        """Post "starting soon" reminders. At most once each: a failed reminder is not retried."""
        try:
            due = await self.scheduler_model.claim_due_reminders(datetime.now(UTC), guild_ids=guild_ids, channel_ids=channel_ids)
        except Exception as e:
            logger.error(f'Could not claim scheduled reminders: {e}')
            return
        for item, minutes in due:
            guild = self.bot.get_guild(int(item.get('guild_id') or 0))
            channel = guild.get_channel(int(item.get('channel_id') or 0)) if guild else None
            if channel is None:
                continue
            starts_at = ensure_utc(item['next_run_at'])
            locale = await i18n.resolve_guild_locale(guild.id)
            title = item.get('title') or (item.get('giveaway') or {}).get('prize') or i18n.get_text('scheduler.defaults.event_name', locale)
            text = i18n.get_text('scheduler.reminder', locale).format(title=title, timestamp=int(starts_at.timestamp()))
            entry = {'kind': 'reminder', 'detail': f'{minutes} min before'}
            try:
                message = await channel.send(content=self.with_pings(guild, item, text), allowed_mentions=self.mentions_for(guild, channel, item))
                entry.update({'ok': True, 'message_id': message.id, 'channel_id': channel.id})
            except discord.HTTPException as e:
                entry.update({'ok': False, 'detail': f'{minutes} min reminder failed: {e}'[:300]})
            await self.scheduler_model.record_history(item['_id'], entry)

    async def delete_due_messages(self, guild_ids: list[int]) -> None:
        """Remove posts whose "auto-delete after" time has come."""
        try:
            due = await self.deletion_model.claim_due(datetime.now(UTC), guild_ids=guild_ids)
        except Exception as e:
            logger.error(f'Could not claim scheduled message deletions: {e}')
            return
        for record in due:
            channel = self.bot.get_channel(int(record['channel_id']))
            if channel is None:
                continue
            try:
                await channel.get_partial_message(int(record['message_id'])).delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                logger.debug(f'Could not auto-delete scheduled message {record["message_id"]}: {e}')

    def _require_guild(self, ctx: commands.Context) -> Optional[discord.Guild]:
        return getattr(ctx, 'guild', None)

    @commands.hybrid_group(name='schedule', invoke_without_command=True)
    async def schedule_group(self, ctx: commands.Context):
        """Manage scheduled announcements and events."""
        if ctx.invoked_subcommand is None:
            await self.list_schedules(ctx)

    @schedule_group.command(name='create')
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        channel='Announcement channel',
        start='Start time in ISO-8601 format',
        message='Announcement message',
        kind='Announcement or event',
        title='Optional title',
        recurrence='Repeat schedule',
        location='Optional event location',
    )
    @app_commands.choices(
        kind=[app_commands.Choice(name=name, value=name) for name in SCHEDULER_KINDS],
        recurrence=[app_commands.Choice(name=name, value=name) for name in SCHEDULER_RECURRENCES],
    )
    async def schedule_create(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel,
        start: str,
        message: str,
        kind: str = 'announcement',
        title: str = '',
        recurrence: str = 'once',
        location: str = '',
    ):
        """Schedule an announcement or event."""
        guild = self._require_guild(ctx)
        if guild is None:
            await ctx.send(await i18n.t(ctx, 'scheduler.no_guild'))
            return
        try:
            payload = validate_scheduler_payload(
                {
                    'kind': kind,
                    'title': title,
                    'content': message,
                    'starts_at': start,
                    'recurrence': recurrence,
                    'location': location,
                }
            )
        except ValueError as exc:
            await ctx.send(await i18n.t(ctx, describe_scheduler_payload_error(exc), error=str(exc)))
            return
        try:
            await self.schedule_item(guild, channel, ctx.author.id, payload)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await ctx.send(await i18n.t(ctx, 'scheduler.error', error=str(exc)))
            return
        starts_at = ensure_utc(payload['starts_at'])
        await ctx.send(
            await i18n.t(
                ctx,
                'scheduler.created',
                kind=payload['kind'],
                timestamp=int(starts_at.timestamp()),
            )
        )

    @schedule_group.command(name='list')
    @commands.has_permissions(manage_guild=True)
    async def schedule_list(self, ctx: commands.Context):
        """List upcoming scheduled announcements and events."""
        await self.list_schedules(ctx)

    async def list_schedules(self, ctx: commands.Context):
        """List upcoming scheduled announcements and events."""
        guild = self._require_guild(ctx)
        if guild is None:
            await ctx.send(await i18n.t(ctx, 'scheduler.no_guild'))
            return
        items = await self.scheduler_model.list_guild_items(guild.id, include_cancelled=False)
        upcoming = [item for item in items if item.get('status') == 'scheduled'][:10]
        if not upcoming:
            await ctx.send(await i18n.t(ctx, 'scheduler.list_empty'))
            return
        lines = []
        for item in upcoming:
            serialized = serialize_scheduler_item(item)
            channel = guild.get_channel(int(item.get('channel_id') or 0))
            starts_at = ensure_utc(item.get('next_run_at') or item.get('starts_at') or datetime.now(UTC))
            lines.append(
                await i18n.t(
                    ctx,
                    'scheduler.list_item',
                    id=serialized.get('item_id', ''),
                    title=item.get('title') or item.get('kind', ''),
                    timestamp=int(starts_at.timestamp()),
                    channel=getattr(channel, 'mention', '#unknown'),
                )
            )
        header = await i18n.t(ctx, 'scheduler.list_title', server=guild.name)
        await ctx.send(f'{header}\n' + '\n'.join(lines))

    @schedule_group.command(name='cancel')
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(item_id='Scheduled item ID')
    async def schedule_cancel(self, ctx: commands.Context, item_id: str):
        """Cancel a scheduled announcement or event."""
        guild = self._require_guild(ctx)
        if guild is None:
            await ctx.send(await i18n.t(ctx, 'scheduler.no_guild'))
            return
        item = await self.scheduler_model.get_item(item_id)
        if not item or int(item.get('guild_id') or 0) != int(guild.id):
            await ctx.send(await i18n.t(ctx, 'scheduler.not_found'))
            return
        cancelled = await self.cancel_item(guild, item)
        if not cancelled:
            await ctx.send(await i18n.t(ctx, 'scheduler.not_found'))
            return
        await ctx.send(await i18n.t(ctx, 'scheduler.cancelled', id=str(item.get('_id'))))


async def setup(bot: commands.Bot):
    await bot.add_cog(Scheduler(bot))
