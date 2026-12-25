from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from navaar.db.models import ChatMessage, SyncLog, SyncState, Track


class TrackRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def create_track(self, **kwargs: object) -> Track:
        async with self._sf() as session:
            track = Track(**kwargs)
            session.add(track)
            await session.commit()
            await session.refresh(track)
            return track

    async def get_track(self, track_id: int) -> Track | None:
        async with self._sf() as session:
            return await session.get(Track, track_id)

    async def get_track_by_tg_file_unique_id(self, file_unique_id: str) -> Track | None:
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(Track.tg_file_unique_id == file_unique_id)
            )
            return result.scalar_one_or_none()

    async def get_track_by_tg_message_id(self, message_id: int) -> Track | None:
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(Track.tg_message_id == message_id)
            )
            return result.scalar_one_or_none()

    async def get_track_by_yt_video_id(self, video_id: str) -> Track | None:
        async with self._sf() as session:
            # .limit(1): fan-out creates multiple rows sharing a yt_video_id
            # (e.g. yt_to_tg + yt_to_sp), so a plain scalar_one_or_none would
            # raise MultipleResultsFound if the snapshot is ever re-diffed.
            result = await session.execute(
                select(Track).where(Track.yt_video_id == video_id).limit(1)
            )
            return result.scalar_one_or_none()

    async def has_track_for_direction(
        self,
        direction: str,
        *,
        yt_video_id: str | None = None,
        sp_track_id: str | None = None,
        tg_file_id: str | None = None,
    ) -> bool:
        """Cross-service fan-out dedup: is there already a track for `direction`
        keyed by the given external id? Used to avoid creating duplicate fan-out
        rows (and sync loops)."""
        conds = [Track.direction == direction]
        if yt_video_id is not None:
            conds.append(Track.yt_video_id == yt_video_id)
        if sp_track_id is not None:
            conds.append(Track.sp_track_id == sp_track_id)
        if tg_file_id is not None:
            conds.append(Track.tg_file_id == tg_file_id)
        async with self._sf() as session:
            result = await session.execute(select(Track.id).where(*conds).limit(1))
            return result.first() is not None

    async def get_track_by_sp_track_id(self, sp_track_id: str) -> Track | None:
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(Track.sp_track_id == sp_track_id).limit(1)
            )
            return result.scalar_one_or_none()

    async def get_track_by_tg_file_id_and_direction(
        self, file_id: str, direction: str
    ) -> Track | None:
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(
                    Track.tg_file_id == file_id, Track.direction == direction
                )
            )
            return result.scalar_one_or_none()

    async def get_logical_track_by_message_id(self, message_id: int) -> Track | None:
        """Resolve a Telegram message id to a track, matching either the track's
        audio message (``tg_message_id``) or its status-card reply
        (``card_message_id``). Used to find the track a user replied to."""
        async with self._sf() as session:
            result = await session.execute(
                select(Track)
                .where(
                    or_(
                        Track.tg_message_id == message_id,
                        Track.card_message_id == message_id,
                    )
                )
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def get_sibling_tracks(self, track: Track) -> list[Track]:
        """Return every row belonging to the same *logical* track as ``track``.

        All rows for one logical track share the origin's external id (the rows
        all carry the same source prefix, e.g. tg→yt + tg→sp both keyed by
        ``tg_file_id``). The correlating field is chosen from the direction's
        source prefix. Returns ``[track]`` when that id isn't populated yet."""
        prefix = track.direction.split("_to_")[0]
        field = {"tg": "tg_file_id", "yt": "yt_video_id", "sp": "sp_track_id"}.get(prefix)
        value = getattr(track, field) if field else None
        if not value:
            return [track]
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(getattr(Track, field) == value).order_by(Track.id)
            )
            return list(result.scalars().all())

    async def set_card_message_id(self, ids: list[int], message_id: int) -> None:
        """Stamp the status-card message id onto every given row (the siblings of
        one logical track), so any direction can later find and edit the card."""
        if not ids:
            return
        async with self._sf() as session:
            await session.execute(
                update(Track).where(Track.id.in_(ids)).values(card_message_id=message_id)
            )
            await session.commit()

    async def get_pending_tracks(self, direction: str) -> list[Track]:
        async with self._sf() as session:
            result = await session.execute(
                select(Track).where(
                    Track.direction == direction,
                    Track.status.in_(["pending", "retry_scheduled"]),
                )
            )
            return list(result.scalars().all())

    async def get_failed_tracks(self, direction: str | None = None) -> list[Track]:
        async with self._sf() as session:
            stmt = select(Track).where(Track.status == "failed")
            if direction:
                stmt = stmt.where(Track.direction == direction)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def update_track(self, track_id: int, **kwargs: object) -> Track | None:
        async with self._sf() as session:
            await session.execute(
                update(Track).where(Track.id == track_id).values(**kwargs)
            )
            await session.commit()
            return await session.get(Track, track_id)

    async def mark_synced(self, track_id: int, **extra: object) -> Track | None:
        return await self.update_track(
            track_id,
            status="synced",
            synced_at=datetime.now(UTC),
            **extra,
        )

    async def mark_failed(self, track_id: int, reason: str) -> Track | None:
        track = await self.get_track(track_id)
        if not track:
            return None
        return await self.update_track(
            track_id,
            status="failed",
            failure_reason=reason,
            retry_count=track.retry_count + 1,
        )

    async def mark_duplicate(self, track_id: int) -> Track | None:
        return await self.update_track(track_id, status="duplicate")

    async def reset_for_retry(self, track_id: int) -> Track | None:
        return await self.update_track(
            track_id,
            status="retry_scheduled",
            failure_reason=None,
        )

    async def reset_all_failed(self, direction: str | None = None) -> int:
        async with self._sf() as session:
            stmt = (
                update(Track)
                .where(Track.status == "failed")
                .values(status="retry_scheduled", failure_reason=None)
            )
            if direction:
                stmt = stmt.where(Track.direction == direction)
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount  # type: ignore[return-value]

    async def reset_stranded(self) -> int:
        """Return tracks left in a mid-cycle status by a dead process to ``pending``.

        ``identifying``/``searching``/``syncing`` are transient: something is
        actively working the track. Nothing queries for them, so if the process
        dies mid-cycle (deploy, OOM, node drain) the row is stranded forever —
        one sat in ``identifying`` for six months while its sibling synced.

        Safe at startup specifically: the deployment is Recreate with a single
        writer, so no cycle can be in flight when this runs.
        """
        async with self._sf() as session:
            result = await session.execute(
                update(Track)
                .where(Track.status.in_(["identifying", "searching", "syncing"]))
                .values(status="pending")
            )
            await session.commit()
            return result.rowcount  # type: ignore[return-value]

    async def get_counts(self) -> dict[str, dict[str, int]]:
        async with self._sf() as session:
            result = await session.execute(
                select(Track.direction, Track.status, func.count(Track.id)).group_by(
                    Track.direction, Track.status
                )
            )
            counts: dict[str, dict[str, int]] = {}
            for direction, status, count in result:
                counts.setdefault(direction, {})[status] = count
            return counts

    async def get_stats(self) -> dict[str, object]:
        async with self._sf() as session:
            total = (await session.execute(select(func.count(Track.id)))).scalar() or 0
            synced = (
                await session.execute(
                    select(func.count(Track.id)).where(Track.status == "synced")
                )
            ).scalar() or 0
            failed = (
                await session.execute(
                    select(func.count(Track.id)).where(Track.status == "failed")
                )
            ).scalar() or 0
            duplicates = (
                await session.execute(
                    select(func.count(Track.id)).where(Track.status == "duplicate")
                )
            ).scalar() or 0
            pending = (
                await session.execute(
                    select(func.count(Track.id)).where(
                        Track.status.in_(["pending", "retry_scheduled"])
                    )
                )
            ).scalar() or 0
            # Per-direction synced counts
            dir_synced = {}
            for d in (
                "tg_to_yt", "yt_to_tg", "tg_to_sp", "sp_to_tg", "yt_to_sp", "sp_to_yt"
            ):
                count = (
                    await session.execute(
                        select(func.count(Track.id)).where(
                            Track.direction == d, Track.status == "synced"
                        )
                    )
                ).scalar() or 0
                dir_synced[f"{d}_synced"] = count
            return {
                "total": total,
                "synced": synced,
                "failed": failed,
                "duplicates": duplicates,
                "pending": pending,
                **dir_synced,
                "success_rate": round(synced / total * 100, 1) if total > 0 else 0.0,
            }

    async def get_recent_tracks(self, limit: int = 10, direction: str | None = None) -> list[Track]:
        async with self._sf() as session:
            stmt = select(Track).order_by(Track.id.desc()).limit(limit)
            if direction:
                stmt = stmt.where(Track.direction == direction)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def delete_track(self, track_id: int) -> bool:
        async with self._sf() as session:
            track = await session.get(Track, track_id)
            if not track:
                return False
            await session.delete(track)
            await session.commit()
            return True

    async def delete_tracks(self, ids: list[int]) -> int:
        """Delete several rows at once (the sibling rows of a logical track).
        Returns the number of rows deleted."""
        if not ids:
            return 0
        async with self._sf() as session:
            result = await session.execute(delete(Track).where(Track.id.in_(ids)))
            await session.commit()
            return result.rowcount  # type: ignore[return-value]

    async def get_tracks_since(self, since: datetime, direction: str | None = None) -> list[Track]:
        """All tracks created at/after ``since`` (for time-windowed views like
        /digest), newest first."""
        async with self._sf() as session:
            stmt = (
                select(Track)
                .where(Track.created_at >= since)
                .order_by(Track.id.desc())
            )
            if direction:
                stmt = stmt.where(Track.direction == direction)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_channel_tracks(self) -> list[Track]:
        """Rows whose audio lives in the Telegram channel, oldest first.

        Exactly one row per logical track carries ``tg_message_id`` (the channel
        audio message: tg_to_yt for channel posts, yt_to_tg / sp_to_tg for bot
        uploads), so this is "every song in the channel". ``duplicate`` and
        ``unsynced`` rows are excluded — the song is either elsewhere in the
        channel already or was deliberately taken out."""
        async with self._sf() as session:
            result = await session.execute(
                select(Track)
                .where(Track.tg_message_id.is_not(None))
                .where(Track.status.not_in(("duplicate", "unsynced")))
                .order_by(Track.created_at, Track.id)
            )
            return list(result.scalars().all())

    async def get_all_tracks(self, limit: int = 5000) -> list[Track]:
        """Every track row (bounded), oldest first — for whole-DB groupings such as
        the /health partial-sync report on a small deployment."""
        async with self._sf() as session:
            result = await session.execute(
                select(Track).order_by(Track.id).limit(limit)
            )
            return list(result.scalars().all())


class SyncStateRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def get(self, key: str) -> str | None:
        async with self._sf() as session:
            state = await session.get(SyncState, key)
            return state.value if state else None

    async def set(self, key: str, value: str) -> None:
        async with self._sf() as session:
            state = await session.get(SyncState, key)
            if state:
                state.value = value
            else:
                session.add(SyncState(key=key, value=value))
            await session.commit()

    async def get_json(self, key: str) -> object:
        raw = await self.get(key)
        if raw is None:
            return None
        return json.loads(raw)

    async def set_json(self, key: str, value: object) -> None:
        await self.set(key, json.dumps(value))


class SyncLogRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def log(
        self,
        event: str,
        track_id: int | None = None,
        direction: str | None = None,
        details: dict | None = None,
    ) -> SyncLog:
        async with self._sf() as session:
            entry = SyncLog(
                track_id=track_id,
                event=event,
                direction=direction,
                details=json.dumps(details) if details else None,
            )
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry

    async def get_logs_for_track(self, track_id: int, limit: int = 10) -> list[SyncLog]:
        async with self._sf() as session:
            result = await session.execute(
                select(SyncLog)
                .where(SyncLog.track_id == track_id)
                .order_by(SyncLog.id.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_recent_logs(self, limit: int = 20) -> list[SyncLog]:
        async with self._sf() as session:
            result = await session.execute(
                select(SyncLog).order_by(SyncLog.id.desc()).limit(limit)
            )
            return list(result.scalars().all())


class ChatMessageRepository:
    """Read/write recent Telegram messages per chat (bot chat-context memory)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def remember(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        sender: str | None = None,
        reply_to_id: int | None = None,
        created_at: datetime | None = None,
    ) -> None:
        """Insert or update one message. Upsert so an edited placeholder (or a
        message seen by both the recorder and a command handler) keeps one row."""
        when = created_at
        if when is not None and when.tzinfo is not None:
            when = when.astimezone(UTC).replace(tzinfo=None)
        async with self._sf() as session:
            result = await session.execute(
                select(ChatMessage)
                .where(
                    ChatMessage.chat_id == chat_id,
                    ChatMessage.message_id == message_id,
                )
                .limit(1)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.text = text
                row.sender = sender
                row.reply_to_id = reply_to_id
                if when is not None:
                    row.created_at = when
            else:
                session.add(
                    ChatMessage(
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_to_id=reply_to_id,
                        sender=sender,
                        text=text,
                        created_at=when or datetime.now(UTC).replace(tzinfo=None),
                    )
                )
            await session.commit()

    async def get(self, chat_id: int, message_id: int) -> ChatMessage | None:
        async with self._sf() as session:
            result = await session.execute(
                select(ChatMessage)
                .where(
                    ChatMessage.chat_id == chat_id,
                    ChatMessage.message_id == message_id,
                )
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def recent(
        self,
        chat_id: int,
        *,
        limit: int = 20,
        before_message_id: int | None = None,
    ) -> list[ChatMessage]:
        """The last ``limit`` stored messages in a chat, oldest first."""
        async with self._sf() as session:
            stmt = select(ChatMessage).where(ChatMessage.chat_id == chat_id)
            if before_message_id is not None:
                stmt = stmt.where(ChatMessage.message_id < before_message_id)
            stmt = stmt.order_by(ChatMessage.message_id.desc()).limit(limit)
            result = await session.execute(stmt)
            return list(reversed(result.scalars().all()))
