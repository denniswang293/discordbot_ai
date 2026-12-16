"""Read only the Discord messages directly linked to a reply."""

import asyncio

import aiohttp
import discord


async def reply_parent(message: discord.Message) -> discord.Message | None:
    """Return the same-channel parent of an actual reply, if it can be resolved."""
    if getattr(message, "type", None) != discord.MessageType.reply:
        return None

    reference = getattr(message, "reference", None)
    channel = getattr(message, "channel", None)
    channel_id = getattr(channel, "id", None)
    if reference is None or channel_id is None:
        return None

    reference_channel_id = getattr(reference, "channel_id", None)
    target_id = getattr(reference, "message_id", None)
    if reference_channel_id != channel_id or target_id is None:
        return None

    resolved = getattr(reference, "resolved", None)
    if isinstance(resolved, discord.DeletedReferencedMessage):
        return None

    candidate = resolved if resolved is not None else getattr(reference, "cached_message", None)
    if candidate is None:
        try:
            candidate = await channel.fetch_message(target_id)
        except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return None

    if (candidate is not None
            and getattr(getattr(candidate, "channel", None), "id", None) == channel_id
            and getattr(candidate, "id", None) == target_id):
        return candidate
    return None


async def reply_context(message: discord.Message, parent: discord.Message | None,
                        bot_id: int) -> list[dict[str, str]]:
    """Return at most two linked text messages, oldest first, without account details."""
    if parent is None or not parent.content.strip():
        return []

    def quote(item: discord.Message, limit: int) -> dict[str, str]:
        if item.author.id == bot_id:
            speaker = "你（Bot）"
        elif item.author.id == message.author.id:
            speaker = "目前提問者"
        else:
            speaker = "其他群友"
        text = item.content.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()
        return {"發言者": speaker, "原文": text[:limit]}

    quotes = [quote(parent, 1000)]
    # For a follow-up to a bot response, recover the question it answered too.
    if parent.author.id == bot_id:
        earlier = await reply_parent(parent)
        if earlier is not None and earlier.id not in (message.id, parent.id):
            quotes.insert(0, quote(earlier, 600))
    return [entry for entry in quotes if entry["原文"]]
