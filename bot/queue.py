import asyncio
import dataclasses
import logging
import math
import random
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import ClassVar

import discord
from discord import AllowedMentions, TextChannel, app_commands
from discord.app_commands import default_permissions
from sqlalchemy.ext.asyncio import AsyncEngine

import mogidb
from bot import flavor_text
from bot.app import Module
from bot.config import Config
from bot.find_server import find_server
from bot.flavor_text import Formatter
from bot.notify import NotificationQueue
from bot.ui import FormatSelector, FormatVote, QueueStatus
from mogidb.model import (
    Event,
    EventFormat,
    EventStatus,
    FormatSelectionMode,
    Room,
    User,
)

logger = logging.getLogger(__name__)


async def upsert_user(member: discord.User | discord.Member, db: mogidb.Client) -> User:
    return await db.upsert_user(
        member.id,
        member.global_name or member.name,
    )



@dataclass
class PingResult:
    """
    The result of a ping.
    """

    content: str
    allowed_mentions: AllowedMentions = dataclasses.field(default_factory=AllowedMentions.none)


class ActivityTracker:
    """
    Tracks the activity of users in channels.

    Every SWEEP_INTERVAL seconds, the activity tracker will check all profiled
    users for inactivity and deliver responses accordingly.
    """

    db: mogidb.Client
    client: discord.Client

    SWEEP_INTERVAL: ClassVar[float] = 30.0

    # (channel_id, discord_user_id) -> last activity timestamp
    _last_active: dict[tuple[int, int], datetime]
    # (channel_id, discord_user_id) of players already sent an inactivity warning
    _warned: set[tuple[int, int]]

    _sweep_task: asyncio.Task[None] | None

    def __init__(self, db: mogidb.Client, client: discord.Client):
        self.db = db
        self.client = client
        self._last_active = {}
        self._warned = set()
        self._sweep_task = None

    def seed(self, channel_id: int, user_ids: set[int], *, at: datetime | None = None):
        """
        Seeds activity timestamps for users.

        This is primarily to restart activity tracking for users that are in an
        LFG event. Users already tracked keep their existing last interaction
        timestamp, and the warned set is left untouched.
        """
        if at is None:
            at = datetime.now(UTC)

        for user_id in user_ids:
            self._last_active.setdefault((channel_id, user_id), at)

        if self._sweep_task is None or self._sweep_task.done():
            self._sweep_task = asyncio.create_task(self._sweep_loop())

    def _touch(self, channel: discord.TextChannel, member: discord.Member):
        key = (channel.id, member.id)
        self._last_active[key] = datetime.now(UTC)
        self._warned.discard(key)

        if self._sweep_task is None or self._sweep_task.done():
            # Spin up sweep task lazily
            self._sweep_task = asyncio.create_task(self._sweep_loop())

    async def on_message(self, message: discord.Message):
        if not isinstance(message.channel, discord.TextChannel):
            return
        if not isinstance(message.author, discord.Member):
            return

        if message.author.bot:
            return

        self._touch(message.channel, message.author)

    async def on_interaction(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.TextChannel):
            return
        if not isinstance(interaction.user, discord.Member):
            return

        if interaction.user.bot:
            return

        self._touch(interaction.channel, interaction.user)

    async def _sweep_loop(self):
        while True:
            await asyncio.sleep(self.SWEEP_INTERVAL)
            try:
                await self._sweep()
            except Exception:
                logger.exception("Inactivity sweep failed")

    async def _sweep(self):
        if not self._last_active:
            return

        # Group tracked users by channel
        channels: dict[int, set[int]] = {}
        for channel_id, user_id in self._last_active:
            channels.setdefault(channel_id, set()).add(user_id)

        now = datetime.now(UTC)

        for channel_id, discord_ids in channels.items():
            channel = self.client.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue

            # Get room from db
            room = await self.db.get_room(channel.guild.id, channel_id)
            if room is None or not room.enabled:
                # The room might have been removed or disabled, clear the
                # tracked users.
                for uid in discord_ids:
                    self._remove_user(channel_id, uid)

                continue

            warn_after = room.inactivity_warning_after
            drop_after = room.inactivity_drop_after
            if drop_after <= 0:
                continue

            assert room.guild

            # Get the current event
            event = await self.db.get_current_event(room.guild.id, room.id)
            # Only events that are LFG track activity
            if event is None or event.status != EventStatus.LFG:
                for uid in discord_ids:
                    self._remove_user(channel_id, uid)
                continue

            queued = {
                p.user.discord_user_id: p.user
                for p in event.players
                if p.user.discord_user_id is not None
            }

            for uid in discord_ids:
                key = (channel_id, uid)

                if uid not in queued:
                    self._remove_user(channel_id, uid)
                    continue

                idle = (now - self._last_active[key]).total_seconds()

                if idle >= drop_after:
                    member = channel.guild.get_member(uid)
                    event = await self.db.leave_event(
                        room.guild.id, room.id, event.id, queued[uid].id
                    )
                    name = member.display_name if member else queued[uid].display_name

                    await channel.send(
                        f"{name} has dropped from the mogi"
                        f" due to inactivity -- {len(event.players)} players",
                    )

                    self._remove_user(channel_id, uid)

                    # Update stale cache for remaining users.
                    queued = {
                        p.user.discord_user_id: p.user
                        for p in event.players
                        if p.user.discord_user_id is not None
                    }
                elif (
                    warn_after > 0
                    and idle >= warn_after
                    and key not in self._warned
                ):
                    member = self.client.get_user(uid)
                    if member is None:
                        member = await self.client.fetch_user(uid)

                    mention = member.mention if member else f"@{queued[uid].display_name}"

                    minutes = ceil((drop_after - idle) / 60)
                    time_str = f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"

                    await channel.send(
                        f"{mention}, please type something within {time_str} to keep your spot in the mogi",
                    )
                    self._warned.add(key)

    def _remove_user(self, channel_id: int, user_id: int):
        self._last_active.pop((channel_id, user_id), None)
        self._warned.discard((channel_id, user_id))


class QueueModule(Module):
    """
    The queue module.

    Contains commands for players to interact with queues.
    """

    config: Config
    sqldb: AsyncEngine
    db: mogidb.Client
    client: discord.Client

    activity: ActivityTracker

    command_can: app_commands.AppCommand | None
    command_drop: app_commands.AppCommand | None

    _queue: NotificationQueue

    _gathered_messages: list[flavor_text.FormatString]

    def __init__(
        self,
        config: Config,
        client: discord.Client,
        db: mogidb.Client,
        sqldb: AsyncEngine,
        *,
        queue: NotificationQueue | None,
    ):
        self.config = config
        self.db = db
        self.sqldb = sqldb
        self.client = client

        self.activity = ActivityTracker(db, client)

        # Setup queue, or use a no-op queue
        if queue is None:
            self._queue = NotificationQueue()
        else:
            self._queue = queue

        # Load messages
        self._gathered_messages = [flavor_text.parse(text) for text in config.messages.gathered]

        self.command_can = None
        self.commnd_drop = None

    async def mention(self, user: User) -> str:
        if user.discord_user_id is None:
            return f"@{user.display_name}"

        discord_user = self.client.get_user(user.discord_user_id)
        if discord_user is None:
            discord_user = await self.client.fetch_user(user.discord_user_id)

        return discord_user.mention

    async def on_setup(self, tree: app_commands.CommandTree):
        commands = await tree.fetch_commands()

        self.command_drop = next(c for c in commands if c.name == "d")
        self.command_can = next(c for c in commands if c.name == "c")

    async def on_ready(self):
        for guild in self.client.guilds:
            try:
                events = await self.db.list_events(guild.id, active=True)
            except mogidb.ApiError as e:
                if e.status_code == 404:
                    # Guild has not been initialized
                    continue
                raise

            for event in events:
                if event.status != EventStatus.LFG:
                    continue
                if not isinstance(event.room, Room):
                    continue

                queued = {
                    p.user.discord_user_id
                    for p in event.players
                    if p.user.discord_user_id is not None
                }
                if queued:
                    self.activity.seed(event.room.id, queued)

    async def on_message(self, message: discord.Message):
        await self.activity.on_message(message)

    async def on_interaction(self, interaction: discord.Interaction):
        await self.activity.on_interaction(interaction)

    async def notify_waiting(
        self,
        room: Room,
        *,
        client: discord.Client,
    ):
        """
        Notifies waiting users in a room.
        """

        channel = client.get_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            channel = await client.fetch_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Mogi can only take place in a guild channel")

        users = self._queue.drain(room)
        if len(users) > 0:
            pings = ' '.join(user.mention for user in users)
        
            await channel.send(
                content=pings,
                allowed_mentions=AllowedMentions(users=users),
            )

    async def ping_subjects(
        self,
        room: Room,
        event: Event | None,
        *,
        client: discord.Client,
    ) -> PingResult | None:
        """
        Pings the fools that dare enter the Mogi Zone.
        """

        assert room.guild

        channel = client.get_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            channel = await client.fetch_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Mogi can only take place in a guild channel")

        role_map = {role.id: role for role in channel.guild.roles}

        content = ""
        mention_roles: list[discord.Role] = []

        def do_roles(role_ids: list[int]):
            nonlocal role_map, content, mention_roles
            for i, role_id in enumerate(role_ids):
                role = role_map[role_id]
                mention_roles.append(role)

                if i > 0:
                    content += f" {role.mention}"
                else:
                    content += role.mention

        # Follow the rules:
        # 1. Is a role mentions list defined? System admins want us to
        # explicitly ping these guys, so lets do that.
        if len(room.role_mentions) > 0:
            do_roles(room.role_mentions)
        # 2. Is a whitelist defined? Ping those guys.
        elif len(room.role_whitelist) > 0:
            do_roles(room.role_whitelist)
        # 3. Fall through, don't ping ANYONE!!!
        else:
            return None

        # Append waiting player count
        if event is None:
            needed_players = room.players_required
        else:
            needed_players = room.players_required - len(event.players)
        content += f" +{needed_players}"

        return PingResult(
            content,
            allowed_mentions=AllowedMentions(roles=mention_roles),
        )

    async def start_vote(
        self,
        event: Event,
        *,
        client: discord.Client,
        flavor_text: str | None = None
    ):
        assert event.room
        assert event.room.guild

        channel = client.get_channel(event.room.id)
        if not isinstance(channel, discord.TextChannel):
            channel = await client.fetch_channel(event.room.id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Mogi can only take place in a guild channel")

        view = FormatVote(
            client,
            self.config,
            self.db,
            event,
            flavor=flavor_text,
            vote_time=120,
            votes_needed=event.room.votes_required,
        )

        view.start_deadline()
        await view.update()

        view.message = await channel.send(
            allowed_mentions=view.allowed_mentions(), view=view
        )

    async def start_random(
        self,
        event: Event,
        *,
        client: discord.Client,
        flavor_text: str | None = None
    ):
        assert event.room
        assert event.room.guild

        room = event.room
        guild = event.room.guild

        channel = client.get_channel(event.room.id)
        if not isinstance(channel, discord.TextChannel):
            channel = await client.fetch_channel(event.room.id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Mogi can only take place in a guild channel")

        # Randomly select format
        formats: list[EventFormat] = copy(event.room.formats or [])
        random.shuffle(formats)

        assert len(formats) > 0, "Room formats must not be empty"
        selected_format = formats.pop()

        selected_server = await find_server(event, format=selected_format, db=self.db)

        # Update event
        event = await self.db.update_event(
            event.room.guild.id,
            event.room.id,
            event.id,
            format=selected_format.id if selected_format is not None else None,
            server=selected_server.id if selected_server is not None else None,
        )

        # Create teams
        event = await self.db.assign_teams(guild.id, room.id, event.id)

        # Notify users
        view = FormatSelector(
            client,
            event,
            flavor_text=flavor_text,
            timeout=120,
        )
        await view.update()
        
        await channel.send(view=view, allowed_mentions=view.allowed_mentions())

        # Send new view
        view = QueueStatus(
            self.config,
            client,
            self.db,
            event,
            timeout=3000,
        )
        await view.update()

        if view.has_realtime:
            view.realtime()

        view.message = await channel.send(view=view, allowed_mentions=AllowedMentions.none())

    async def start_event(
        self,
        event: Event,
        *,
        client: discord.Client,
    ) -> None:
        """
        Starts an event, notifying all waiting players.
        """

        assert event.room
        assert event.room.guild

        room = event.room
        guild = event.room.guild

        # Set the started flag in the DB
        # No longer necessary as the API does this automagically
        # await event.set_status(EventStatus.STARTED, conn)

        # Notify players in the channel
        channel = client.get_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            channel = await client.fetch_channel(room.id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Mogi can only take place in a guild channel")

        # Preload all users
        users_by_id: dict[str, discord.User] = {}
        for participant in event.players:
            discord_user_id = participant.user.discord_user_id
            if discord_user_id is None:
                continue

            user = client.get_user(discord_user_id)
            if user is None:
                user = await client.fetch_user(discord_user_id)

            users_by_id[participant.user.id] = user

        # Add a special message to make this Mogi feel extra special <3
        flavor_text = None
        if len(self.config.messages.gathered) > 0:
            format_str = random.choice(self._gathered_messages)
            formatter = Formatter(users=[user for user in users_by_id.values()])

            flavor_text = format_str.format(formatter)

        if event.room.format_selection_mode == FormatSelectionMode.VOTE:
            await self.start_vote(event, client=client, flavor_text=flavor_text)
        elif event.room.format_selection_mode == FormatSelectionMode.RANDOM:
            await self.start_random(event, client=client, flavor_text=flavor_text)

        # Uncan all participants from other mogis
        uncanned: dict[int, list[User]] = {}
        for p in event.players:
            canned_events = await self.db.list_events(
                guild.id,
                active=True,
                user_id=p.user.id,
            )

            for canned in canned_events:
                assert canned.room

                # Don't uncan from our own event
                if canned.id == event.id:
                    continue
                # This probably shouldn't happen, but check if the event is
                # still LFG
                if canned.status != EventStatus.LFG:
                    continue

                # Unregister from event
                await self.db.leave_event(guild.id,
                                          canned.room.id,
                                          canned.id,
                                          p.user.id)

                if canned.room.id not in uncanned:
                    uncanned[canned.room.id] = []
                uncanned[canned.room.id].append(p.user)

        # Notify channels of mass uncanning
        for k, v in uncanned.items():
            other_channel = client.get_channel(k)
            if other_channel is None:
                # Silently avoid notifying non-existent channel
                continue
            if not isinstance(other_channel, discord.TextChannel):
                raise TypeError("mogi started in non-guild channel")

            content = ""
            for i, user in enumerate(v):
                # Get user
                mention = await self.mention(user)

                if i == 0:
                    content += mention
                elif i < len(v) - 1:
                    content += f", {mention}"
                else:
                    content += f" and {mention}"

            # Humanize
            if len(v) == 1:
                content += " has "
            else:
                content += " have "

            content += f"been removed from the mogi because another mogi in {channel.mention} has gathered."
            await other_channel.send(content, allowed_mentions=AllowedMentions.none())

    @app_commands.command(name="c", description="Queue into the mogi")
    async def can(self, interaction: discord.Interaction):
        """
        The /c command.

        Allows people to queue into the channel the command was sent in.
        """

        assert self.command_drop
        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        assert isinstance(interaction.user, discord.Member)

        name = interaction.user.display_name

        # Fetch the user from the database
        user = await upsert_user(interaction.user, self.db)

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!\nTry /c'ing somewhere else.",
                ephemeral=True,
            )
            return
        assert room.guild

        # We can't host a Mogi here if there are no formats!
        if not room.formats:
            await interaction.response.send_message(
                "This channel has no formats to run mogis on! (This may be a misconfiguraton, try asking)\nTry /c'ing somewhere else.",
                ephemeral=True,
            )
            return

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)
        if event is None:
            # Users can create mogis by simply canning in a channel.
            event = await self.db.create_event(room.guild.id, room.id)

        # If the player is already assigned a team in a started mogi, they
        # shouldn't be able to join another
        active_events = await self.db.list_events(room.guild.id, active=True, user_id=user.id)
        for active_event in active_events:
            assert active_event.room

            # Skip the current event
            if active_event.id == event.id:
                continue

            if active_event.is_playing(user):
                channel = interaction.client.get_channel(active_event.room.id)
                if channel is None:
                    channel = interaction.client.fetch_channel(active_event.room.id)

                assert isinstance(channel, discord.TextChannel), "Mogi in a non-guild context"

                await interaction.response.send_message(
                    f"{name}, you are already playing in another queue."
                    f"\nYou must wait until the mogi in {channel.mention} has ended to can here.",
                    ephemeral=True,
                )
                return

        # Check if user is in the blacklist... if so, they can't can here.
        blacklist = {id for id in room.role_blacklist}
        blacklisted_roles = [role for role in interaction.user.roles if role.id in blacklist]

        if len(blacklisted_roles) > 0:
            # Get the first role that blacklisted them
            role = blacklisted_roles.pop()

            await interaction.response.send_message(
                f"{name}, you are blacklisted from playing in this queue.\n"
                f"*Blame: {role.mention}*",
                allowed_mentions=AllowedMentions.none(),
            )
            return

        # Check if user is in the whitelist before allowing them to can.
        whitelist = {id for id in room.role_whitelist}
        whitelisted_roles = [role for role in interaction.user.roles if role.id in whitelist]

        if len(whitelist) > 0 and len(whitelisted_roles) == 0:
            await interaction.response.send_message(
                f"{name}, you are not whitelisted to play in this queue.",
                ephemeral=True,
            )
            return

        # Check if user is already canned
        if any(p.user.id == user.id for p in event.players):
            content = f"{name}, you're already in the queue.\n"
            if not active_event.is_playing(user):
                content += f"Use {self.command_drop.mention} to drop from the queue."

            await interaction.response.send_message(content, ephemeral=True)
            return
        else:
            join_res = await self.db.join_event(room.guild.id, room.id, event.id, user.id)
            event = join_res.event

            player_count = len(event.players)
            await interaction.response.send_message(
                f"{name} has joined the mogi -- {player_count} players\nUse </d:{self.command_drop.id}> to drop from the queue.",
            )

        # Check if the mogi has enough players to start
        if join_res.started:
            await self.start_event(event, client=interaction.client)


    @app_commands.command(name="d", description="Drop from the mogi")
    async def drop(self, interaction: discord.Interaction):
        """
        The /d command.

        Allows users to drop from the queue they have joined.
        """

        assert interaction.guild
        assert self.command_can

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        name = interaction.user.display_name

        # Fetch the user from the database
        user = await upsert_user(interaction.user, self.db)

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)
        if event is None or all(p.user.id != user.id for p in event.players):
            await interaction.response.send_message(
                f"{name}, you're not in the queue.\nUse </c:{self.command_can.id}> to enter the queue.",
                ephemeral=True,
            )
            return

        if event.is_playing(user):
            # The player has already been assigned a team. They
            # shouldn't be able to /d
            await interaction.response.send_message(
                f"{name}, you are playing in this queue.\n"
                "You must wait until the current mogi has ended.",
                ephemeral=True,
            )
            return

        event = await self.db.leave_event(room.guild.id, room.id, event.id, user.id)

        player_count = len(event.players)
        await interaction.response.send_message(
            f"{name} has dropped from the mogi -- {player_count} players\n"
            f"Use </c:{self.command_can.id}> to enter the queue.",
        )


    @app_commands.command(name="da", description="Drop from all joined mogis")
    async def drop_all(self, interaction: discord.Interaction):
        """
        The /da command.

        Allows users to drop from all queues they have joined.
        """

        assert self.command_can
        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        name = interaction.user.display_name

        # Get the guild
        guild = await self.db.get_guild(interaction.guild.id)
        if guild is None:
            # Weird jank ass fallthrough for when a server has no config.
            await interaction.response.send_message(
                "You have been dropped from 0 mogis.",
                ephemeral=True,
            )
            return

        # Fetch the user from the database
        user = await upsert_user(interaction.user, self.db)

        active_events = await self.db.list_events(guild.id, active=True, user_id=user.id)
        left_events_count = 0

        for event in active_events:
            assert event.room

            room = event.room

            if event.is_playing(user):
                # Skip any started mogis, as the user cannot leave them
                continue

            # Leave the event
            event = await self.db.leave_event(guild.id, room.id, event.id, user.id)

            channel = interaction.client.get_channel(room.id)
            if not isinstance(channel, discord.TextChannel):
                channel = interaction.client.fetch_channel(room.id)

            if channel is None or not isinstance(channel, discord.TextChannel):
                raise ValueError("Failed to get room channel")

            player_count = len(event.players)
            await channel.send(
                f"{name} has dropped from the mogi -- {player_count} players\nUse </c:{self.command_can.id}> to enter the queue.",
            )

            left_events_count += 1

        await interaction.response.send_message(
            f"You have been dropped from {left_events_count} mogis.",
            ephemeral=True,
        )


    @app_commands.command(name="l", description="Lists all players in the mogi")
    async def list_players(self, interaction: discord.Interaction):
        """
        The /l command.

        Lists all users in the current room.
        """

        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)

        # Build the mogi list
        message = "**Mogi List**"
        for i, participant in enumerate(event.players if event is not None else []):
            mention = await self.mention(participant.user)

            message += f"\n`{i + 1}.` {mention}"

        await interaction.response.send_message(
            message, allowed_mentions=AllowedMentions.none()
        )


    @app_commands.command(name="ml", description="Lists all gathering and started mogis in the server")
    async def list_events(self, interaction: discord.Interaction):
        """
        The /ml command.

        Lists all gathering and started mogis in the server.
        """

        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        # HACK: This command really shouldn't be takig this long?
        await interaction.response.defer(thinking=True)

        try:
            events = await self.db.list_events(interaction.guild.id, active=True)
        except mogidb.ApiError as e:
            if e.status_code == 404:
                # The guild does not exist (not been configured)
                # Show no events.
                events = []
            else:
                raise

        # Skip empty events
        events = [event for event in events if len(event.players) > 0]

        # Count mogi
        event_count = len(events)
        started_event_count = sum(1 for e in events if e.status == EventStatus.ONGOING)

        message = [f"There are {event_count} active mogi and {started_event_count} full mogi."]

        # Go into detail about each queue
        for event in events:
            assert event.room

            player_count = len(event.players)
            max_player_count = event.room.players_required

            channel = interaction.client.get_channel(event.room.id)
            if not isinstance(channel, discord.TextChannel):
                channel = await interaction.client.fetch_channel(event.room.id)

            assert isinstance(channel, discord.TextChannel), "Cannot hold mogis in non-text channels"

            match event.status:
                case EventStatus.ONGOING:
                    status_icon = "⚡"
                case _:
                    status_icon = ""

            # Create queue information
            message.append(
                f"\n\n{status_icon}{channel.mention} ({channel.name})"
                f" - {player_count}/{max_player_count}"
            )

            if event.gathered_at is not None:
                message.append(f" <t:{math.trunc(event.gathered_at.timestamp())}:R>")
            message.append("\n")

            for i, player in enumerate(event.players):
                mention = await self.mention(player.user)

                if i > 0:
                    message.append(f", {mention}")
                else:
                    message.append(f"{mention}")

        await interaction.followup.send(
            "".join(message),
            allowed_mentions=AllowedMentions.none(),
        )


    async def _command_end(self, interaction: discord.Interaction):
        """
        The /end command.

        Ends the current mogi. To end a mogi, either the queue must have rotted
        or the mogi has started.
        """

        assert interaction.guild
        assert self.command_can

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        member = interaction.user
        assert isinstance(member, discord.Member), "Command not run in a guild context"

        name = member.display_name

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)
        if event is None:
            await interaction.response.send_message(
                "A mogi hasn't started yet!",
                ephemeral=True,
            )
            return

        rot_time = event.created_at + timedelta(minutes=50)

        now = datetime.now(UTC)
        rotted = now >= rot_time

        # Check if the user is trying to end a queue in LFG phase
        if (
            event.status == EventStatus.LFG
            and not rotted
        ):
            await interaction.response.send_message(
                "The mogi queue may be cleared"
                f" <t:{math.trunc(rot_time.timestamp())}:R>.",
                ephemeral=True,
            )
            return

        # Check if the mogi has "started," but the format hasn't been
        # determined.
        if (
            event.status == EventStatus.ONGOING
            and event.format is None
        ):
            await interaction.response.send_message(
                "A vote is being held to determine the format."
                " Accept your 4v4 fate.",
                ephemeral=True,
            )
            return

        # Close the mogi
        await self.db.update_event(room.guild.id, room.id, event.id, status=EventStatus.CONCLUDED)

        await interaction.response.send_message(
            f"Mogi has been ended by {name}."
            f"\nJoin a new queue with </c:{self.command_can.id}>!",
        )

        # Notify waiting users
        await self.notify_waiting(room, client=interaction.client)


    @app_commands.command(name="end", description="Ends the current mogi")
    async def end(self, interaction: discord.Interaction):
        await self._command_end(interaction)


    @app_commands.command(name="esn", description="Ends the current mogi")
    async def esn(self, interaction: discord.Interaction):
        await self._command_end(interaction)

    @app_commands.command(name="ping", description="Notifies associated roles of a gathering mogi")
    async def command_ping(self, interaction: discord.Interaction):
        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)

        result = await self.ping_subjects(room, event, client=interaction.client)
        if result is None:
            # Tell user we did a good job :D
            await interaction.response.send_message(
                content="No roles setup for tagging...",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                content=result.content,
                allowed_mentions=result.allowed_mentions,
            )

    @app_commands.command(name="clear", description="Ends the current mogi forcefully")
    @default_permissions(None)
    async def clear(self, interaction: discord.Interaction):
        """
        The /clear command.

        Forcibly ends a mogi. Any player may start a new mogi in the channel by
        using /c.
        """

        assert interaction.guild

        if not isinstance(interaction.channel, TextChannel):
            # Ignore any user commands
            raise TypeError("Command not being called in a guild context?")

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)
        if event is None:
            await interaction.response.send_message(
                "A mogi hasn't started yet!",
                ephemeral=True,
            )
            return

        # Close the mogi
        await self.db.update_event(room.guild.id, room.id, event.id, status=EventStatus.CONCLUDED)

        await interaction.response.send_message("The mogi queue has been cleared.")

        # Notify waiting users
        await self.notify_waiting(room, client=interaction.client)

    @app_commands.command(name="remove", description="Removes a player from the queue")
    @default_permissions(None)
    async def remove(self, interaction: discord.Interaction, user: discord.Member):
        """
        The /remove command.

        Removes a player from the queue.
        """

        assert interaction.guild

        assert isinstance(interaction.channel, TextChannel), "command not being called in a guild context"

        # Get the room
        room = await self.db.get_room(interaction.guild.id, interaction.channel.id)
        if room is None or not room.enabled:
            await interaction.response.send_message(
                "This channel isn't set up for mogis!",
                ephemeral=True,
            )
            return
        assert room.guild

        # Get the currently active event
        event = await self.db.get_current_event(room.guild.id, room.id)
        players = event.players if event is not None else []

        # Find the given player
        try:
            player = next(p for p in players if p.user.discord_user_id == user.id)
        except StopIteration:
            await interaction.response.send_message(
                f"Player {user.display_name} is not in the queue.",
                ephemeral=True,
            )
            return


        assert event

        # Remove the player
        await self.db.leave_event(room.guild.id, room.id, event.id, player.user.id)

        await interaction.response.send_message(
            f"{user.mention} has been removed from the queue.",
            allowed_mentions=AllowedMentions(users=[user]),
        )

