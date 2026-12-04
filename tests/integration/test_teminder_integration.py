from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import byte_bot.cogs.reminder as reminder_module
from byte_bot.cogs.reminder import (
    ReminderCog,
    CustomEvent,
    CANCELED_EVENT,
)


@pytest.fixture
def reminder_setup(monkeypatch):
    db = Mock()

    bot = Mock()
    bot.database_service = Mock()
    bot.feature_forum_channel_id = 123

    bot.get_channel.return_value = SimpleNamespace(
        guild=SimpleNamespace(id=456)
    )

    bot.http.get_scheduled_events = AsyncMock(return_value=[])
    bot.http.get_scheduled_event = AsyncMock()

    # Avoid using the actual database service.
    monkeypatch.setattr(
        reminder_module,
        "ReminderService",
        lambda database: db,
    )

    cog = ReminderCog(bot)

    return SimpleNamespace(
        cog=cog,
        bot=bot,
        db=db,
    )


def make_reminder(
    *,
    id=1,
    event_id=100,
    event_start=2000,
    scheduled_at=1500,
    is_occurrence_override=False,
    event_name="Test event",
    url="https://discord.com/events/456/100",
):
    return SimpleNamespace(
        id=id,
        event_id=event_id,
        rule_id=10,
        channel_id=123,
        event_name=event_name,
        url=url,
        description="Test reminder",
        event_start=event_start,
        scheduled_at=scheduled_at,
        is_occurrence_override=is_occurrence_override,
    )


def make_event(
    *,
    id=100,
    start_time=2000,
    status=1,
    is_recurring=False,
    is_canceled=False,
    occurrence_id=None,
    is_occurrence_override=False,
):
    return CustomEvent(
        id=id,
        name="Test event",
        description="Test description",
        start_time=datetime.fromtimestamp(
            start_time, tz=timezone.utc
        ) if start_time is not None else None,
        status=status,
        url=f"https://discord.com/events/456/{id}",
        is_recurring=is_recurring,
        is_canceled=is_canceled,
        occurrence_id=occurrence_id,
        original_start_time=start_time,
        is_occurrence_override=is_occurrence_override,
    )


@pytest.mark.asyncio
async def test_sync_reminders_without_feature_channel(
    reminder_setup,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    bot.get_channel.return_value = None

    await cog.sync_reminders.coro(cog)

    bot.http.get_scheduled_events.assert_not_called()
    db.get_reminders_rules.assert_not_called()
    db.get_unsent_reminders.assert_not_called()


@pytest.mark.asyncio
async def test_sync_reminders_updates_regular_event(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)
    monkeypatch.setattr(
        reminder_module,
        "USE_DEFAULT_REMINDER_RULES",
        False,
    )

    event = make_event(start_time=2500)

    rule = SimpleNamespace(
        id=10,
        event_id=100,
    )

    reminder = make_reminder(
        event_start=2000,
        event_name="Test event",
    )

    bot.http.get_scheduled_events.return_value = [
        {"id": "100"}
    ]

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_events",
        lambda data: [event],
    )

    db.get_reminders_rules.return_value = [rule]
    db.get_unsent_reminders.return_value = [reminder]
    db.update_reminders_for_event.return_value = [reminder]

    await cog.sync_reminders.coro(cog)

    db.update_reminders_for_event.assert_called_once_with(
        event_id=100,
        name="Test event",
        url=event.url,
        start_time=2500,
    )

@pytest.mark.asyncio
async def test_sync_reminders_preserves_recurring_override(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)
    monkeypatch.setattr(
        reminder_module,
        "USE_DEFAULT_REMINDER_RULES",
        False,
    )

    event = make_event(
        start_time=3000,
        is_recurring=True,
        is_occurrence_override=False,
    )

    rule = SimpleNamespace(
        id=10,
        event_id=100,
    )

    reminder = make_reminder(
        event_start=3500,
        is_occurrence_override=True,
    )

    bot.http.get_scheduled_events.return_value = [
        {"id": "100"}
    ]

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_events",
        lambda data: [event],
    )

    db.get_reminders_rules.return_value = [rule]
    db.get_unsent_reminders.return_value = [reminder]

    await cog.sync_reminders.coro(cog)

    db.update_reminders_for_event_description.assert_called_once_with(
        event_id=100,
        name=event.name,
        url=event.url,
    )

    db.update_reminders_for_event.assert_not_called()

@pytest.mark.asyncio
async def test_sync_reminders_removes_rules_for_deleted_events(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)
    monkeypatch.setattr(
        reminder_module,
        "USE_DEFAULT_REMINDER_RULES",
        False,
    )

    rule = SimpleNamespace(
        id=10,
        event_id=100,
    )

    bot.http.get_scheduled_events.return_value = []

    db.get_reminders_rules.return_value = [rule]
    db.get_unsent_reminders.return_value = []

    await cog.sync_reminders.coro(cog)

    db.remove_rules_for_event.assert_called_once_with(
        100,
        1000,
    )

@pytest.mark.asyncio
async def test_check_reminders_without_feature_channel(
    reminder_setup,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    bot.get_channel.return_value = None

    db.get_unsent_reminders.return_value = [
        make_reminder()
    ]

    await cog.check_reminders.coro(cog)

    bot.http.get_scheduled_event.assert_not_called()
    db.mark_reminder_sent.assert_not_called()

@pytest.mark.asyncio
async def test_check_reminders_cancels_expired_reminders(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 2000)

    reminder = make_reminder(
        id=5,
        event_start=1900,
        scheduled_at=1500,
    )

    db.get_unsent_reminders.return_value = [reminder]

    await cog.check_reminders.coro(cog)

    db.cancel_reminder.assert_called_once_with(5, 2000)

    bot.http.get_scheduled_event.assert_not_called()

@pytest.mark.asyncio
async def test_check_reminders_ignores_reminders_not_due(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        event_start=3000,
        scheduled_at=1500,
    )

    db.get_unsent_reminders.return_value = [reminder]

    cog.send_reminder = AsyncMock()

    await cog.check_reminders.coro(cog)

    bot.http.get_scheduled_event.assert_not_called()
    cog.send_reminder.assert_not_called()
    db.mark_reminder_sent.assert_not_called()


@pytest.mark.asyncio
async def test_check_reminders_sends_valid_reminder(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        id=5,
        event_id=100,
        event_start=2000,
        scheduled_at=900,
    )

    event = make_event(
        id=100,
        start_time=2000,
    )

    raw_event = {"id": "100"}

    db.get_unsent_reminders.return_value = [reminder]

    bot.http.get_scheduled_event.return_value = raw_event

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_event",
        lambda raw: event,
    )

    cog.send_reminder = AsyncMock(return_value=True)

    await cog.check_reminders.coro(cog)

    bot.http.get_scheduled_event.assert_awaited_once_with(
        guild_id=456,
        guild_scheduled_event_id=100,
        with_user_count=False,
    )

    cog.send_reminder.assert_awaited_once_with(reminder)

    db.mark_reminder_sent.assert_called_once_with(
        reminder.id,
        1000,
    )

@pytest.mark.asyncio
async def test_check_reminders_skips_canceled_event(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        event_start=2000,
        scheduled_at=900,
    )

    event = make_event(
        start_time=2000,
        status=CANCELED_EVENT,
    )

    db.get_unsent_reminders.return_value = [reminder]

    bot.http.get_scheduled_event.return_value = {"id": "100"}

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_event",
        lambda raw: event,
    )

    cog.send_reminder = AsyncMock()

    await cog.check_reminders.coro(cog)

    cog.send_reminder.assert_not_called()
    db.mark_reminder_sent.assert_not_called()


@pytest.mark.asyncio
async def test_check_reminders_skips_changed_event_start_time(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        event_start=2000,
        scheduled_at=900,
        is_occurrence_override=False,
    )

    # Discord now reports a different occurrence time.
    event = make_event(start_time=3000)

    db.get_unsent_reminders.return_value = [reminder]
    bot.http.get_scheduled_event.return_value = {"id": "100"}

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_event",
        lambda raw: event,
    )

    cog.send_reminder = AsyncMock()

    await cog.check_reminders.coro(cog)

    cog.send_reminder.assert_not_called()
    db.mark_reminder_sent.assert_not_called()


@pytest.mark.asyncio
async def test_check_reminders_sends_occurrence_override(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        id=5,
        event_start=2000,
        scheduled_at=900,
        is_occurrence_override=True,
    )

    # Discord returns a different start time.
    event = make_event(start_time=3000)

    db.get_unsent_reminders.return_value = [reminder]
    bot.http.get_scheduled_event.return_value = {"id": "100"}

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_event",
        lambda raw: event,
    )

    cog.send_reminder = AsyncMock(return_value=True)

    await cog.check_reminders.coro(cog)

    cog.send_reminder.assert_awaited_once_with(reminder)

    db.mark_reminder_sent.assert_called_once_with(
        reminder.id,
        1000,
    )

@pytest.mark.asyncio
async def test_check_reminders_does_not_mark_failed_delivery(
    reminder_setup,
    monkeypatch,
):
    cog = reminder_setup.cog
    bot = reminder_setup.bot
    db = reminder_setup.db

    monkeypatch.setattr(reminder_module.time, "time", lambda: 1000)

    reminder = make_reminder(
        event_start=2000,
        scheduled_at=900,
    )

    event = make_event(start_time=2000)

    db.get_unsent_reminders.return_value = [reminder]
    bot.http.get_scheduled_event.return_value = {"id": "100"}

    monkeypatch.setattr(
        reminder_module,
        "get_formatted_event",
        lambda raw: event,
    )

    cog.send_reminder = AsyncMock(return_value=False)

    await cog.check_reminders.coro(cog)

    cog.send_reminder.assert_awaited_once_with(reminder)

    db.mark_reminder_sent.assert_not_called()

