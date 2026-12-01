"""Логика: собрать посты канала, решить, что оставить, и удалить остальное."""
import asyncio
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from zoneinfo import ZoneInfo

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel


@dataclass
class Plan:
    channel_id: int
    keep_per_day: int
    title: str = ""
    token: str = ""           # чтобы кнопка «Удалить» запускала именно этот план
    total_posts: int = 0      # постов (альбом = 1 пост)
    days: int = 0
    keep_posts: int = 0
    delete_posts: int = 0
    delete_ids: list[int] = field(default_factory=list)  # id сообщений на удаление


async def admin_channels(client: TelegramClient) -> list[Channel]:
    """Каналы, где аккаунт может удалять посты."""
    result = []
    async for dialog in client.iter_dialogs():
        ent = dialog.entity
        if not isinstance(ent, Channel) or not ent.broadcast:
            continue
        if ent.creator or (ent.admin_rights and ent.admin_rights.delete_messages):
            result.append(ent)
    return result


def build_plan(messages, keep_per_day: int, tz: ZoneInfo, channel_id: int = 0,
               rng: random.Random | None = None) -> Plan:
    """messages: итерируемое из (id, datetime, grouped_id | None).

    Альбом (сообщения с одним grouped_id) считается одним постом.
    В каждом дне случайно оставляем keep_per_day постов, остальные — в удаление.
    """
    rng = rng or random.SystemRandom()
    # день -> пост-ключ -> [id сообщений]
    days: dict[date, dict[object, list[int]]] = defaultdict(lambda: defaultdict(list))
    for msg_id, dt, grouped_id in messages:
        day = dt.astimezone(tz).date()
        key = ("album", grouped_id) if grouped_id else ("msg", msg_id)
        days[day][key].append(msg_id)

    plan = Plan(channel_id=channel_id, keep_per_day=keep_per_day, days=len(days))
    for posts in days.values():
        keys = list(posts)
        plan.total_posts += len(keys)
        if len(keys) <= keep_per_day:
            plan.keep_posts += len(keys)
            continue
        keep = set(rng.sample(keys, keep_per_day))
        plan.keep_posts += keep_per_day
        for k in keys:
            if k not in keep:
                plan.delete_posts += 1
                plan.delete_ids.extend(posts[k])
    plan.delete_ids.sort()
    return plan


async def make_plan(client: TelegramClient, channel_id: int, keep_per_day: int,
                    tz: ZoneInfo) -> Plan:
    entity = await client.get_entity(channel_id)
    msgs = []
    async for m in client.iter_messages(entity):
        if m.action is not None:  # служебные сообщения (смена названия и т.п.) не трогаем
            continue
        msgs.append((m.id, m.date, m.grouped_id))
    plan = build_plan(msgs, keep_per_day, tz, channel_id)
    plan.title = getattr(entity, "title", "")
    return plan


async def execute_plan(client: TelegramClient, plan: Plan, on_progress=None) -> int:
    """Удаляет пачками по 100. Возвращает число удалённых сообщений."""
    entity = await client.get_entity(plan.channel_id)
    done = 0
    ids = plan.delete_ids
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        while True:
            try:
                await client.delete_messages(entity, chunk)
                break
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
        done += len(chunk)
        if on_progress:
            await on_progress(done, len(ids))
        await asyncio.sleep(0.5)
    return done
