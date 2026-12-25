from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from navaar.db.repository import TrackRepository
from navaar.telegram.bot import NavaarBot


def _make_bot(sp_client: object | None = None) -> NavaarBot:
    bot = NavaarBot(
        token="x",
        channel_id=-100,
        admin_user_ids=[111, 222],
        track_repo=MagicMock(),
        sync_log=MagicMock(),
        sp_client=sp_client,
    )
    bot._app = MagicMock()
    bot._app.bot = MagicMock()
    bot._app.bot.set_my_commands = AsyncMock()
    return bot


def test_menu_excludes_search_sp_when_spotify_disabled() -> None:
    names = [c.command for c in _make_bot(sp_client=None)._menu_commands()]
    assert "search_sp" not in names
    # Core commands are always present.
    assert {"status", "sync", "retry", "help"} <= set(names)


def test_menu_includes_search_sp_when_spotify_enabled() -> None:
    names = [c.command for c in _make_bot(sp_client=MagicMock())._menu_commands()]
    assert "search_sp" in names


def test_menu_commands_match_registered_handlers() -> None:
    # Every menu entry must map to a real handler (no dangling menu items that
    # do nothing when tapped). Aliases (start/list_failed/force_sync) are allowed
    # to exist as handlers without appearing in the menu.
    bot = _make_bot(sp_client=MagicMock())
    app = bot.build_app()
    registered = {
        h.commands and next(iter(h.commands))
        for group in app.handlers.values()
        for h in group
        if hasattr(h, "commands") and h.commands
    }
    for cmd in bot._menu_commands():
        assert cmd.command in registered, f"menu command /{cmd.command} has no handler"


@pytest.mark.asyncio
async def test_set_command_menu_registers_per_admin_scope() -> None:
    bot = _make_bot()
    await bot.set_command_menu()
    # One setMyCommands call per admin, each scoped to that admin's own chat.
    assert bot._app.bot.set_my_commands.await_count == 2
    scopes = {
        call.kwargs["scope"].chat_id
        for call in bot._app.bot.set_my_commands.call_args_list
    }
    assert scopes == {111, 222}


@pytest.mark.asyncio
async def test_set_command_menu_swallows_errors() -> None:
    bot = _make_bot()
    bot._app.bot.set_my_commands = AsyncMock(side_effect=RuntimeError("chat not found"))
    # A failing admin chat must not propagate — startup continues regardless.
    await bot.set_command_menu()


@pytest.mark.asyncio
async def test_set_command_menu_noop_without_app() -> None:
    bot = _make_bot()
    bot._app = None
    await bot.set_command_menu()  # must not raise


def _channel_msg(
    text: str | None,
    *,
    reply_to: int | None = None,
    photo: bool = False,
    caption: str | None = None,
) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.caption = caption
    # A real text post has no photo; a photo post carries a list of sizes.
    msg.photo = [MagicMock(file_id="fid", file_unique_id="uid")] if photo else None
    msg.chat_id = -100
    if reply_to:
        rt = MagicMock()
        rt.message_id = reply_to
        # A real replied-to message has these attributes, None when absent.
        rt.text = None
        rt.caption = None
        rt.audio = None
        rt.photo = None
        rt.document = None
        msg.reply_to_message = rt
    else:
        msg.reply_to_message = None
    msg.reply_text = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_channel_mention_without_reply_runs_agent() -> None:
    # A standalone @mention (no reply) is a channel-wide request, e.g. duplicates.
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="dupes here"))
    msg = _channel_msg("@navbot list duplicate tracks")
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    bot._agent.run.assert_awaited_once()
    assert bot._agent.run.await_args.kwargs["siblings"] is None
    msg.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_channel_mention_reply_passes_track_context() -> None:
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="ok"))
    bot._tracks = MagicMock(
        get_logical_track_by_message_id=AsyncMock(return_value=MagicMock()),
        get_sibling_tracks=AsyncMock(return_value=["sib"]),
    )
    msg = _channel_msg("@navbot unsync this", reply_to=42)
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    assert bot._agent.run.await_args.kwargs["siblings"] == ["sib"]


@pytest.mark.asyncio
async def test_channel_photo_mention_downloads_image_for_agent() -> None:
    # A photo post's mention lives in caption, not text; the image must be
    # downloaded and its path handed to the agent so it can actually see it.
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="ok"))
    msg = _channel_msg(None, photo=True, caption="@navbot what track is this?")
    context = MagicMock()
    context.bot.get_file = AsyncMock(
        return_value=MagicMock(download_to_drive=AsyncMock())
    )
    await bot._handle_channel_command(MagicMock(channel_post=msg), context)
    bot._agent.run.assert_awaited_once()
    prompt = bot._agent.run.await_args.kwargs["message_text"]
    assert "[image saved at /tmp/navaar_photos/uid.jpg]" in prompt
    assert "what track is this?" in prompt


@pytest.mark.asyncio
async def test_channel_reply_context_hands_agent_the_replied_photo() -> None:
    # The agent used to fetch the replied-to message itself with forwardMessage —
    # which posts a copy into a chat and spammed the admin's DM. The bot must
    # supply the replied-to content (text + image path) directly instead.
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="ok"))
    bot._tracks = MagicMock(get_logical_track_by_message_id=AsyncMock(return_value=None))
    msg = _channel_msg("@navbot add this one")
    rt = MagicMock()
    rt.message_id = 7
    rt.text = None
    rt.caption = "کم کم دارم برده دارا رو درک میکنم."
    rt.audio = None
    rt.photo = [MagicMock(file_id="fid", file_unique_id="uid")]
    rt.document = None
    msg.reply_to_message = rt
    context = MagicMock()
    context.bot.get_file = AsyncMock(
        return_value=MagicMock(download_to_drive=AsyncMock())
    )
    await bot._handle_channel_command(MagicMock(channel_post=msg), context)
    text = bot._agent.run.await_args.kwargs["message_text"]
    assert "[replied-to image saved at /tmp/navaar_photos/uid.jpg]" in text
    assert "کم کم دارم برده دارا رو درک میکنم." in text


@pytest.mark.asyncio
async def test_channel_text_without_mention_ignored() -> None:
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock())
    msg = _channel_msg("just chatting, no bot here")
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    bot._agent.run.assert_not_called()


def _dm_update(uid: int = 111) -> MagicMock:
    return MagicMock(message=MagicMock(reply_text=AsyncMock()), effective_user=MagicMock(id=uid))


@pytest.mark.asyncio
async def test_dm_posts_placeholder_typing_and_deletes() -> None:
    # An admin DM should: post a placeholder, keep the typing action alive, run the
    # agent, delete the placeholder, then send the real answer.
    bot = _make_bot(sp_client=MagicMock())

    async def fake_run(**kwargs):
        await asyncio.sleep(0.05)  # let the typing task tick at least once
        return "the answer"

    bot._agent = MagicMock(enabled=True, run=AsyncMock(side_effect=fake_run))
    placeholder = MagicMock(delete=AsyncMock())
    message = MagicMock(
        text="how many failed tracks?",
        chat_id=111,
        reply_text=AsyncMock(return_value=placeholder),
    )
    update = MagicMock(message=message, effective_user=MagicMock(id=111))
    context = MagicMock(bot=MagicMock(send_chat_action=AsyncMock()))

    await bot._handle_dm_message(update, context)

    bot._agent.run.assert_awaited_once()
    # First reply is the placeholder; it gets deleted. Last reply is the real answer.
    assert message.reply_text.await_count == 2
    placeholder.delete.assert_awaited_once()
    context.bot.send_chat_action.assert_awaited()  # typing shown at least once
    assert message.reply_text.await_args_list[-1].args[0] == "the answer"


@pytest.mark.asyncio
async def test_dm_still_replies_when_placeholder_fails() -> None:
    # If posting the placeholder or the typing action errors, the real answer must
    # still be delivered.
    bot = _make_bot(sp_client=MagicMock())
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="done"))
    message = MagicMock(
        text="ping",
        chat_id=111,
        reply_text=AsyncMock(side_effect=[RuntimeError("flood"), MagicMock()]),
    )
    update = MagicMock(message=message, effective_user=MagicMock(id=111))
    context = MagicMock(bot=MagicMock(send_chat_action=AsyncMock(side_effect=RuntimeError("x"))))

    await bot._handle_dm_message(update, context)  # must not raise
    bot._agent.run.assert_awaited_once()
    assert message.reply_text.await_args_list[-1].args[0] == "done"


@pytest.mark.asyncio
async def test_cmd_context_calls_agent() -> None:
    bot = _make_bot(sp_client=MagicMock())
    bot._agent = MagicMock(context_info=AsyncMock(return_value="ctx readout"))
    upd = _dm_update(111)
    await bot._cmd_context(upd, MagicMock())
    bot._agent.context_info.assert_awaited_once()
    upd.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_cmd_reset_non_admin_ignored() -> None:
    bot = _make_bot(sp_client=MagicMock())
    bot._agent = MagicMock(reset=AsyncMock())
    await bot._cmd_reset(_dm_update(999), MagicMock())  # 999 not an admin
    bot._agent.reset.assert_not_called()


@pytest.mark.asyncio
async def test_channel_mention_posts_and_edits_placeholder() -> None:
    # The channel path posts an editable "On it…" placeholder, then edits it in place
    # with the real answer (channels don't render typing indicators).
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="the answer"))
    placeholder = MagicMock(edit_text=AsyncMock(), delete=AsyncMock())
    msg = _channel_msg("@navbot what's new")
    msg.reply_text = AsyncMock(return_value=placeholder)
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    placeholder.edit_text.assert_awaited_once()
    assert placeholder.edit_text.await_args.args[0] == "the answer"


@pytest.mark.asyncio
async def test_channel_mention_cleans_up_orphan_on_edit_failure() -> None:
    # If editing the placeholder fails (e.g. answer too long), the stale placeholder
    # is deleted and the answer is delivered as a fresh reply — no orphan left behind.
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="answer"))
    placeholder = MagicMock(
        edit_text=AsyncMock(side_effect=RuntimeError("message is too long")),
        delete=AsyncMock(),
    )
    replies = [placeholder, MagicMock()]
    msg = _channel_msg("@navbot big question")
    msg.reply_text = AsyncMock(side_effect=replies)
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    placeholder.delete.assert_awaited_once()  # orphan cleaned up
    # A fresh reply carrying the answer was sent (2nd reply_text call).
    assert msg.reply_text.await_count == 2
    assert msg.reply_text.await_args_list[-1].args[0] == "answer"


@pytest.mark.asyncio
async def test_channel_control_command_intercepted() -> None:
    # "@bot /reset" in the channel runs the control, not the agent.
    bot = _make_bot(sp_client=MagicMock())
    bot._bot_username = "navbot"
    bot._agent = MagicMock(
        enabled=True, run=AsyncMock(), reset=AsyncMock(return_value="reset done")
    )
    msg = _channel_msg("@navbot /reset")
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())
    bot._agent.reset.assert_awaited_once()
    bot._agent.run.assert_not_called()
    msg.reply_text.assert_awaited_once()


# ── Chat context (recent messages + reply chain) ─────────────────────


@pytest.mark.asyncio
async def test_chat_message_repo_remembers_upserts_and_lists_recent(chat_repo) -> None:
    await chat_repo.remember(
        chat_id=-100, message_id=1, text="old", sender="A", created_at=datetime.now(UTC)
    )
    await chat_repo.remember(chat_id=-100, message_id=2, text="reply", sender="B", reply_to_id=1)
    await chat_repo.remember(chat_id=-100, message_id=2, text="edited", sender="B", reply_to_id=1)
    row = await chat_repo.get(-100, 2)
    assert row is not None and row.text == "edited"
    rows = await chat_repo.recent(-100, limit=10)
    assert [r.message_id for r in rows] == [1, 2]
    rows_before = await chat_repo.recent(-100, limit=10, before_message_id=2)
    assert [r.message_id for r in rows_before] == [1]


@pytest.mark.asyncio
async def test_record_incoming_stores_non_mention_channel_post(chat_repo) -> None:
    bot = NavaarBot(
        token="x",
        channel_id=-100,
        admin_user_ids=[111],
        track_repo=MagicMock(),
        sync_log=MagicMock(),
        chat_repo=chat_repo,
    )
    msg = _channel_msg("داشتیم")
    msg.message_id = 1816
    msg.chat_id = -100
    msg.from_user = None
    msg.author_signature = "Hossein Mirsaeidi"
    rt = MagicMock()
    rt.message_id = 608
    msg.reply_to_message = rt
    update = MagicMock()
    update.channel_post = msg
    update.message = None
    await bot._record_incoming(update, MagicMock())
    row = await chat_repo.get(-100, 1816)
    assert row is not None
    assert row.text == "داشتیم"
    assert row.sender == "Hossein Mirsaeidi"
    assert row.reply_to_id == 608


@pytest.mark.asyncio
async def test_channel_mention_passes_chat_context_and_reply_chain(
    chat_repo, track_repo: TrackRepository
) -> None:
    # Reproduce the 1817 case: Amin replies to Hossein's "داشتیم" (a reply to
    # track #6's post). The repo no longer has 608 in its recent window, but the
    # track table can resolve it, and the chat context frames the exchange.
    track = await track_repo.create_track(
        direction="tg_to_yt",
        status="synced",
        title="Old Song",
        artist="Old Artist",
        tg_message_id=608,
    )
    await chat_repo.remember(
        chat_id=-100, message_id=1814, text="🗣 سیاوش قمیشی", sender="Amin"
    )
    await chat_repo.remember(
        chat_id=-100,
        message_id=1816,
        text="داشتیم",
        sender="Hossein Mirsaeidi",
        reply_to_id=608,
    )
    bot = NavaarBot(
        token="x",
        channel_id=-100,
        admin_user_ids=[111],
        track_repo=track_repo,
        sync_log=MagicMock(),
        chat_repo=chat_repo,
    )
    bot._bot_username = "navar_syncer_bot"
    bot._agent = MagicMock(enabled=True, run=AsyncMock(return_value="ok"))
    msg = _channel_msg("@navar_syncer_bot ^^", reply_to=1816)
    msg.message_id = 1817
    msg.chat_id = -100
    msg.date = datetime.now(UTC)
    msg.from_user = None
    msg.author_signature = "Amin"
    rt = msg.reply_to_message
    rt.text = "داشتیم"
    rt.from_user = None
    rt.author_signature = "Hossein Mirsaeidi"
    await bot._handle_channel_command(MagicMock(channel_post=msg), MagicMock())

    kwargs = bot._agent.run.await_args.kwargs
    assert "Hossein Mirsaeidi" in kwargs["chat_context"]
    assert "داشتیم" in kwargs["chat_context"]
    assert "#1814" in kwargs["chat_context"]
    assert "from Amin" in kwargs["chat_context"]
    assert "Hossein Mirsaeidi" in kwargs["message_text"]
    assert f"track #{track.id}" in kwargs["message_text"]
    assert "Old Artist — Old Song" in kwargs["message_text"]
