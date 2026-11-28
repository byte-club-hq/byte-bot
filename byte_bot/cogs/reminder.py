import logging
import math
import time
import discord
from discord import app_commands
from discord.ext import commands, tasks
import os
from byte_bot.byte_bot import ByteBot
from byte_bot.services.reminder_service import ReminderService, Reminder
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def get_int_env(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def get_int_list_env(name: str, default: list[int]) -> list[int]:
    value = os.getenv(name, "").strip()

    if not value:
        return default

    try:
        values = [int(item.strip()) for item in value.split(",")]
    except ValueError as exc:
        raise ValueError(f"Invalid integer list in environment variable {name}") from exc

    if any(item <= 0 for item in values):
        raise ValueError(f"Values in {name} must be positive integers")

    return values


REMINDER_CHECK_LOOP_TIME = get_int_env("REMINDER_CHECK_LOOP_TIME", 60)  # in seconds
SYNC_REMINDER_LOOP_TIME = get_int_env("SYNC_REMINDER_LOOP_TIME", 30)  # in minutes
REMINDER_TIMES_BEFORE_EVENT = get_int_list_env("REMINDER_TIMES_BEFORE_EVENT", [10, 1440])

use_default_rules_env = os.getenv("USE_DEFAULT_REMINDER_RULES", "true").lower()
USE_DEFAULT_REMINDER_RULES = use_default_rules_env in ("true", "1")

default_channel = os.getenv("DEFAULT_REMINDER_CHANNEL", "").strip()
DEFAULT_REMINDER_CHANNEL = int(default_channel) if default_channel else None

DISCORD_EPOCH = 1420070400000  # Used to identify an event from recurrence event series

# Discord event status
CANCELED_EVENT = 4
SCHEDULED_EVENT = 1
COMPLETED_EVENT = 3
ACTIVE_EVENT = 2


def snowflake_to_timestamp(snowflake):
    return ((int(snowflake) >> 22) + DISCORD_EPOCH) // 1000


def format_reminder_time(minutes: int) -> str:
    """Format the time to show in discord message."""
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"

    hours = minutes // 60
    remaining_minutes = minutes % 60

    if remaining_minutes == 0:
        return f"{hours} hour{'s' if hours != 1 else ''}"

    return f"{hours} hour{'s' if hours != 1 else ''} {remaining_minutes} minute{'s' if remaining_minutes != 1 else ''}"


@dataclass
class CustomEvent:
    """
    This Class was created for storing the values of the next ocurrence of an series event or single event

    """
    id: str | int
    name: str
    description: str
    start_time: datetime  # timestamp int(event.start_time.timestamp()) belongs to the next ocurrence if the event is recurring
    status: int  # complete, cancelled, belongs to the next ocurrence if the event is recurring
    url: str
    is_recurring: bool # If the event is recurring this value is set to true otherwise is False
    is_canceled: bool # This value is set to true only when the whole event is canceled otherwise is False 
    occurrence_id: str | None = None #belongs to the next ocurrence if the event is recurring
    original_start_time: int | None = None # timestamp, #belongs to the next ocurrence if the event is recurring
    is_occurrence_override: bool = False # if there the event has an exception for the next ocurrence this will be True


def get_datetime(time_str: str) -> datetime:
    return datetime.fromisoformat(time_str.replace("Z", "+00:00"))


def timestamp_to_datetime(timestamp: int | float | None) -> datetime | None:
    if not timestamp:
        return None

    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


def get_timestamp(time_str: str):
    dt_object = datetime.fromisoformat(time_str)
    return int(dt_object.timestamp())


def get_formatted_event(raw_event):
    is_recurring = bool(raw_event.get("recurrence_rule"))
    start_time = raw_event.get("scheduled_start_time")
    timestamp_start_time = get_timestamp(start_time)  if start_time else None 
    
    exceptions = raw_event.get("guild_scheduled_event_exceptions")
    event_status = int(raw_event.get("status"))
    
    next_ocurrence_status = None
    event_id = int(raw_event.get("id"))
    guild_id = raw_event.get("guild_id")

    if not start_time:
        return CustomEvent(
            id=event_id,
            name=raw_event.get("name"),
            description=raw_event.get("description"),
            start_time=None,
            status=CANCELED_EVENT,  # Check status 1,2,3,4
            url=f"https://discord.com/events/{guild_id}/{event_id}",
            is_recurring=is_recurring,
            is_canceled=True,
        )

    if is_recurring and exceptions:
        for exception in exceptions:
            exception_id = exception["event_exception_id"]
            ocurrence_original_timestamp = snowflake_to_timestamp(exception_id)
            
            if ocurrence_original_timestamp == timestamp_start_time:
                is_canceled_ocurrence = exception.get("is_canceled")
                next_ocurrence_status = CANCELED_EVENT if is_canceled_ocurrence else event_status

                next_ocurrence_start_time = exception.get("scheduled_start_time")
                next_timestamp_start_time = get_timestamp(next_ocurrence_start_time) if next_ocurrence_start_time else None
                return CustomEvent(
                        id=event_id,
                        name=raw_event.get("name"),
                        description=raw_event.get("description"),
                        start_time=timestamp_to_datetime(next_timestamp_start_time),
                        status=next_ocurrence_status,  # Check status 1,2,3,4
                        url=f"https://discord.com/events/{guild_id}/{event_id}",
                        is_recurring=True,
                        is_canceled=event_status == CANCELED_EVENT,
                        occurrence_id=exception_id,
                        original_start_time=ocurrence_original_timestamp,
                        is_occurrence_override=not is_canceled_ocurrence,
                    )

    return CustomEvent(
        id=event_id,
        name=raw_event.get("name"),
        description=raw_event.get("description"),
        start_time=timestamp_to_datetime(timestamp_start_time),
        status=event_status,  # Check status 1,2,3,4
        url=f"https://discord.com/events/{guild_id}/{event_id}",
        is_recurring=is_recurring,
        is_canceled=event_status == CANCELED_EVENT,
        original_start_time=timestamp_start_time,
    )


def get_formatted_events(raw_events):

    if not raw_events:
        return []

    events_lst = []
    for raw_event in raw_events:
        new_event = get_formatted_event(raw_event)

        events_lst.append(new_event)

    return events_lst


class ReminderCog(commands.Cog):
    reminder = app_commands.Group(
        name="reminder",
        description="Manage reminder events.",
    )

    def __init__(self, bot: ByteBot):
        """
        Initialize the Reminder cog.

        Args:
            bot (ByteBot): The bot instance. Must have the attribute `feature_forum_channel_id` set.
        """
        self.bot = bot
        logger.debug("Reminder cog init")
        self.db_service = ReminderService(bot.database_service)

    async def cog_load(self):
        self.sync_reminders.start()
        self.check_reminders.start()

    def cog_unload(self):
        self.sync_reminders.cancel()
        self.check_reminders.cancel()

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ):
        if isinstance(error, discord.app_commands.MissingPermissions):
            await interaction.response.send_message(
                "❌ You need Administrator permissions to use this command.",
                ephemeral=True,
            )
            return

        raise error

    async def _get_scheduled_event(
        self,
        guild: discord.Guild,
        event_id: str,
    ) -> discord.ScheduledEvent | None:
        try:
            return await guild.fetch_scheduled_event(int(event_id))
        except ValueError as e:
            logger.warning(f"Invalid event id: {event_id}. {e}")
            return None

    @reminder.command(name="list_events", description="List upcoming events")
    @app_commands.guild_only()
    async def list_events(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild

        logger.debug("Fetching scheduled events ...")
        upcoming_events = await guild.fetch_scheduled_events(with_counts=False)
        valid_events = [
            event
            for event in upcoming_events
            if event.status
            not in (
                discord.EventStatus.completed,
                discord.EventStatus.cancelled,
            )
        ]
        if not valid_events:
            await interaction.followup.send(
                "There are no upcoming events",
                ephemeral=True,
            )
            return

        valid_events.sort(key=lambda x: x.start_time)

        embed = discord.Embed(
            title="📅 Upcoming Events",
            color=discord.Color.dark_blue(),
        )

        for event in valid_events:
            timestamp = int(event.start_time.timestamp())
            embed.add_field(
                name=event.name,
                value=(f"Event id: {event.id}\n⏱️ <t:{timestamp}:F>\n🔗 {event.url}\n\n"),
                inline=False,
            )

        await interaction.followup.send(embed=embed)

    @reminder.command(name="list_rules_by_event", description="List rule reminder for an event (Use event_id)")
    @app_commands.guild_only()
    async def list_rules_by_event(self, interaction: discord.Interaction, event_id: str):
        await interaction.response.defer()

        event = await self._get_scheduled_event(interaction.guild, event_id)

        if not event:
            await interaction.followup.send(f"Failed to get event with id: {event_id} does not exists.")
            return

        logger.debug("Fetching rules reminder ...")
        rules = self.db_service.get_reminders_rules_by_event(int(event_id))

        if not rules:
            await interaction.followup.send(
                f"There is no rule reminder for the event: {event_id}",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=f"📏 Rules for the event: {event_id}",
            color=discord.Color.dark_blue(),
        )

        for rule in rules:
            embed.add_field(
                name=f"Rule reminder id: {rule.id}",
                value=(
                    f"# channel: <#{rule.channel_id}>\n"
                    f"⏱️ minutes before: {rule.minutes_before}\n"
                    f"📄 text: {rule.text}\n\n"
                ),
                inline=False,
            )

        await interaction.followup.send(embed=embed)

    @reminder.command(name="create_rule", description="Create a new rule reminder for event.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def create_rule(
        self,
        interaction: discord.Interaction,
        event_id: str,
        channel: discord.TextChannel,
        minutes_before: int,
        text: str,
    ):
        await interaction.response.defer()

        event = await self._get_scheduled_event(interaction.guild, event_id)

        if not event:
            await interaction.followup.send(f"Failed to get event with id: {event_id} does not exists.")
            return

        if minutes_before <= 0:
            await interaction.followup.send("Minutes_befores must be an positive integer.")
            return

        new_rule = self.db_service.create_reminder_rule(int(event_id), int(channel.id), minutes_before, text)

        if not new_rule:
            await interaction.followup.send(f"Failed to create a rule for event id: {event_id}.")
            return

        # Create a reminder given the rule
        self.create_reminder(new_rule, event)

        embed = discord.Embed(
            title="📏 A new rule reminder was created",
            color=discord.Color.dark_blue(),
        )

        embed.add_field(
            name=f"Rule reminder id: {new_rule.id}",
            value=(
                f"Event id: {new_rule.event_id}\n"
                f"Event name: **{event.name}**\n"
                f"# channel: <#{new_rule.channel_id}>\n"
                f"⏱️ minutes before: {new_rule.minutes_before}\n"
                f"📄 text: {new_rule.text}\n"
            ),
            inline=False,
        )

        await interaction.followup.send(embed=embed)

    @reminder.command(name="remove_rule", description="Remove a rule reminder.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def remove_rule(self, interaction: discord.Interaction, rule_id: int):
        logger.debug(f"Removing rule: {rule_id}")
        await interaction.response.defer()
        now = int(time.time())
        removed_rule = self.db_service.remove_rule(int(rule_id), now)

        if not removed_rule:
            await interaction.followup.send(f"Failed to rule: {rule_id}. Check the rule_id")
            return

        await interaction.followup.send(f"Success removing rule: {rule_id}.")

    @reminder.command(name="list_reminders", description="List event reminders")
    @app_commands.guild_only()
    async def list_reminders(self, interaction: discord.Interaction):
        await interaction.response.defer()

        reminders = self.db_service.get_unsent_reminders()

        if len(reminders) == 0:
            await interaction.followup.send(
                embed=discord.Embed(title="No reminders are set", description="You can add a reminder using")
            )
            return

        embed = discord.Embed(
            title="Reminders are the following",
            color=discord.Color.dark_blue(),
        )

        for reminder in reminders:
            embed.add_field(
                name=f"Reminder for {reminder.event_name} event",
                value=(
                    f"Will be send at: **<t:{reminder.scheduled_at}:F>**\n"
                    f"Will be send on **<#{reminder.channel_id}>** channel\n"
                    f"Reminder rule id: {reminder.rule_id}\n"
                    f"Event Details:\n"
                    f"Event name: {reminder.event_name}\n"
                    f"Event time: <t:{reminder.event_start}:F>\n"
                    f"Event id: {reminder.event_id}\n"
                    f"Text: {reminder.description}\n"
                    f"url: {reminder.url}\n\n"
                ),
                inline=False,
            )

        await interaction.followup.send(embed=embed)

    def create_reminder(self, rule, event):
        event_start = int(event.start_time.timestamp())
        scheduled_at = event_start - (rule.minutes_before * 60)
        description = rule.text or event.description
        now = int(time.time())

        # Do not create reminder if event will start in less time than minutes before
        if rule.minutes_before * 60 > (event_start - now):
            logger.debug(
                f"Reminder was not created for rule: {rule.id}, because the event starts in less minutes than the minutes_before rule"
            )
            return

        new_reminder = self.db_service.create_reminder(
            event_id=event.id,
            rule_id=rule.id,
            channel_id=rule.channel_id,
            event_name=event.name,
            url=event.url,
            description=description,
            event_start=event_start,
            scheduled_at=scheduled_at,
        )

        if new_reminder is None:
            logger.error(f"Reminder for the rule {rule.id} was not created.")
            return

        logger.debug(
            f"New reminder (id: {new_reminder.id}) created for the event: {event.name} with the rule {rule.id}"
        )

    def create_default_rules_reminders(self, event):
        if not DEFAULT_REMINDER_CHANNEL:
            return []
        rules_to_create = []

        for time_before in REMINDER_TIMES_BEFORE_EVENT:
            rules_to_create.append((
                int(event.id),
                DEFAULT_REMINDER_CHANNEL,
                time_before,
                None,
            ))
        new_rules = self.db_service.create_reminders_rules(rules_to_create)

        logger.debug(f"{len(new_rules)} rules have been created")

        return new_rules


    def _sync_regular_event(self, event_id, reminders, event):
        actual_start_time = int(event.start_time.timestamp())

        event_changed = any(
            reminder.event_name != event.name
            or reminder.url != event.url
            or reminder.event_start != actual_start_time
            for reminder in reminders
        )

        if not event_changed:
            return

        updated_reminders = self.db_service.update_reminders_for_event(
            event_id=event_id,
            name=event.name,
            url=event.url,
            start_time=actual_start_time,
        )

        if updated_reminders:
            logger.debug(f"Updated reminders : {len(updated_reminders)} for {event.name}")
        else:
            logger.debug("No reminders were updated")


    def _sync_recurring_event(self, event_id, reminders, event):
        actual_start_time = int(event.start_time.timestamp())

        # Preserve a previously detected occurrence override when Discord
        # temporarily stops returning its exception.
        existing_override = next(
            (
                reminder
                for reminder in reminders
                if reminder.is_occurrence_override
            ),
            None,
        )

        if existing_override and not event.is_occurrence_override:
            # Update metadata without changing the persisted occurrence time.
            self.db_service.update_reminders_for_event_description(
                event_id=event_id,
                name=event.name,
                url=event.url,
            )
            return

        event_changed = any(
            reminder.event_name != event.name
            or reminder.url != event.url
            or reminder.event_start != actual_start_time
            for reminder in reminders
        )

        if not event_changed:
            return

        updated_reminders = self.db_service.update_reminders_for_event(
            event_id=event_id,
            name=event.name,
            url=event.url,
            start_time=actual_start_time,
            occurrence_id=event.occurrence_id,
            is_occurrence_override=event.is_occurrence_override,
        )

        if updated_reminders:
            logger.debug(f"Updated reminders : {len(updated_reminders)} for {event.name}")
        else:
            logger.debug("No reminders were updated")

    
    def sync_events_w_reminders(self, reminders_by_event, events_by_id):
        for event_id, reminders in reminders_by_event.items():
            event = events_by_id.get(event_id)

            if event is None:
                continue

            if event.start_time is None:
                logger.warning("Event %s has no start time. Skipping sync.", event_id)
                continue

            if event.is_recurring:
                self._sync_recurring_event(event_id, reminders, event)
            else:
                self._sync_regular_event(event_id, reminders, event)


    @tasks.loop(minutes=SYNC_REMINDER_LOOP_TIME)
    async def sync_reminders(self):
        # Getting events
        now = int(time.time())
        channel = self.bot.get_channel(self.bot.feature_forum_channel_id)

        if channel is None:
            logger.error(
                "Feature forum channel %s was not found",
                self.bot.feature_forum_channel_id,
            )
            return

        try:
            guild = channel.guild
            data = await self.bot.http.get_scheduled_events(guild_id=guild.id, with_user_count=False)
            events = get_formatted_events(data)
            # Used for debugging
            # logger.debug(data)
            # logger.debug(events)
        except discord.DiscordServerError as e:
            logger.warning(
                "Discord server error while fetching scheduled events: %s",
                e,
            )
            return

        except discord.HTTPException as e:
            logger.warning(
                "Discord HTTP error while fetching scheduled events: status=%s error=%s",
                e.status,
                e,
            )
            return

        events_by_id = {}

        for event in events:
            if event.is_canceled:
                continue
            if event.status == COMPLETED_EVENT:
                continue
                
            events_by_id[int(event.id)] = event
            
        # get reminder rules
        rules = self.db_service.get_reminders_rules()

        # rules_by_event stores {event_id: [rule1, rule2 ...]}
        rules_by_event = {}

        for rule in rules:
            if int(rule.event_id) not in rules_by_event:
                rules_by_event[int(rule.event_id)] = []
            rules_by_event[int(rule.event_id)].append(rule)

        # Cancel reminders and remove rules for deleted events
        for event_id in rules_by_event.keys():
            if event_id not in events_by_id:
                self.db_service.remove_rules_for_event(event_id, now)

        # Notes: I could be good to remove rules with deleted channels
        # But for now if the channel does not exists the send_reminder function
        # will throw a message indicating that channel does not exist
        # and mark that reminder as canceled
        # TODO: Remove all rules and reminder related with deleted channels

        # Cancel past reminders
        self.db_service.cancel_expired_reminders(now)

        # Cancel next single event reminder from a recurring event if the single event is canceled
        for event_id, event in events_by_id.copy().items():
            if not event.is_canceled and event.start_time is None: # It could works also (event.is_recurring and event.status==EVENT_CANCELED)
                self.db_service.cancel_reminders_for_event(event_id, now)
                # remove from the dictionary to avoid creating a new reminders
                del events_by_id[event.id]

        # get reminders
        reminders = self.db_service.get_unsent_reminders()

        # reminders_by_event stores {event_id: [reminder1, reminder2 ...]...}
        reminders_by_event = {}
        for reminder in reminders:
            if reminder.event_start <= now:
                continue

            if reminder.event_id not in reminders_by_event:
                reminders_by_event[int(reminder.event_id)] = []

            reminders_by_event[int(reminder.event_id)].append(reminder)

        # Create new rules ?
        if USE_DEFAULT_REMINDER_RULES:
            for event_id, event in events_by_id.items():
                # check if there are rules for event_id
                if event_id not in rules_by_event:
                    self.create_default_rules_reminders(event)

        self.sync_events_w_reminders(reminders_by_event, events_by_id)

        reminders = self.db_service.get_unsent_reminders()
        reminder_rule_ids = {reminder.rule_id for reminder in reminders}

        rules = self.db_service.get_reminders_rules()

        for rule in rules:
            if rule.id in reminder_rule_ids:
                continue
            event = events_by_id.get(rule.event_id)

            if event is None:
                continue

            self.create_reminder(rule, event)

    @sync_reminders.before_loop
    async def before_sync_reminders(self):
        await self.bot.wait_until_ready()

    async def send_reminder(self, reminder: Reminder) -> bool:
        try:
            channel = await self.bot.fetch_channel(reminder.channel_id)
            if not isinstance(channel, discord.TextChannel):
                logger.error(f"Reminder channel {reminder.channel_id} is not a TextChannel")
                self.db_service.cancel_reminder(reminder.id, int(time.time()))
                return False

            # Calculate the minutes before de event
            seconds_remaining = max(0, reminder.event_start - int(time.time()))

            left_minutes = math.ceil(seconds_remaining / 60)
            time_text = format_reminder_time(left_minutes)

            embed = discord.Embed(
                title="🔔 Event reminder",
                description=(
                    f"**{reminder.event_name}**\n\n"
                    f"{(reminder.description + '\n\n') if reminder.description else ''}"
                    f"⏰ Starts in **{time_text}**.\n\n"
                    f"<t:{reminder.event_start}:F>\n\n"
                ),
                color=discord.Color.blurple(),
            )

            embed.add_field(name="🔗 Event url", value=reminder.url)

            await channel.send(embed=embed)
            return True

        except discord.NotFound:
            logger.error(f"Reminder channel {reminder.channel_id} was not found")
            self.db_service.cancel_reminder(reminder.id, int(time.time()))
            return False
        except discord.HTTPException as e:
            logger.error(f"Failed to fetch reminder channel {reminder.channel_id}: {e}")
            return False

    @tasks.loop(seconds=REMINDER_CHECK_LOOP_TIME)
    async def check_reminders(self):
        logger.debug("Checking reminders")
        reminders = self.db_service.get_unsent_reminders()
        now = int(time.time())  # get the now timestamp in abs seconds

        
        # Get the guild
        channel = self.bot.get_channel(self.bot.feature_forum_channel_id)
        
        if channel is None:
            logger.error(
                "Feature forum channel %s was not found",
                self.bot.feature_forum_channel_id,
            )
            return
        
        guild = channel.guild

        for reminder in reminders:
            if reminder.event_start <= now:
                self.db_service.cancel_reminder(reminder.id, now)
                continue

            if reminder.scheduled_at <= now:
                # Check if the event is up
                
                try:
                    raw_event = await self.bot.http.get_scheduled_event(
                        guild_id=guild.id,
                        guild_scheduled_event_id=reminder.event_id,
                        with_user_count=False,
                    )
                except discord.DiscordServerError as e:
                    logger.warning(
                        "Discord server error while fetching scheduled event: %s",
                        e,
                    )
                    return
        
                except discord.HTTPException as e:
                    logger.warning(
                        "Discord HTTP error while fetching scheduled event: status=%s error=%s",
                        e.status,
                        e,
                    )
                    return
                
                event = get_formatted_event(raw_event)
                # If the even has different start time the event show canceled status do not send the reminder

                if event.status == CANCELED_EVENT:
                    continue

                if event.start_time is None:
                    continue
                
                if int(event.start_time.timestamp()) != reminder.event_start and not reminder.is_occurrence_override:
                    continue


                sent = await self.send_reminder(reminder)

                if sent:
                    self.db_service.mark_reminder_sent(
                        reminder.id,
                        now,
                    )
                    logger.debug(
                        f"Reminder has been sent: {reminder.id} | Event: {reminder.event_name} | Channel id {reminder.channel_id}"
                    )
                else:
                    logger.error(f"Failed to send reminder {reminder.id}")

    @check_reminders.before_loop
    async def before_check_reminders(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_scheduled_event_update(
        self,
        before: discord.ScheduledEvent,
        after: discord.ScheduledEvent,
    ):
        logger.debug(f"Scheduled event updated: {after.id} | {after.name}")

        now = int(time.time())

        if before.status != discord.EventStatus.cancelled and after.status == discord.EventStatus.cancelled:
            # The whole event/series was cancelled.
            # Remove its reminder rules; this also cancels the associated reminders.
            self.db_service.remove_rules_for_event(before.id, now)
            return

        name_changed = before.name != after.name
        url_changed = before.url != after.url
        start_time_changed = before.start_time != after.start_time

        if not (name_changed or url_changed or start_time_changed):
            logger.debug(f"No relevant changes for event {after.id}")
            return

        updated_reminders = self.db_service.update_reminders_for_event(
            event_id=after.id,
            name=after.name,
            url=after.url,
            start_time=int(after.start_time.timestamp()),
        )

        if updated_reminders:
            logger.debug(f"Updated reminders : {len(updated_reminders)} for {after.name}")
            return
        else:
            logger.debug(f"No pending reminders found for event {after.id}")

    @commands.Cog.listener()
    async def on_scheduled_event_delete(
        self,
        event: discord.ScheduledEvent,
    ):
        now = int(time.time())
        removed_event = self.db_service.remove_rules_for_event(event.id, now)

        if removed_event:
            logger.debug(f"Scheduled reminders deleted for event: {event.id}")
            return

        logger.debug(f"Failed to remove scheduled reminder for event: {event.id}")

    @commands.Cog.listener()
    async def on_scheduled_event_create(
        self,
        event: discord.ScheduledEvent,
    ):
        logger.debug(f"Scheduled event '{event.name}' created, event id: {event.id}")

        if USE_DEFAULT_REMINDER_RULES:
            new_rules = self.create_default_rules_reminders(event)

            for rule in new_rules:
                self.create_reminder(rule, event)

            logger.debug(f"Default reminders were created for '{event.name}' | event id: {event.id}")


async def setup(bot: ByteBot):
    await bot.add_cog(ReminderCog(bot))
