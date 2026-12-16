"""Formatting helpers for Discord chat records."""

from __future__ import annotations

import io

import discord


_DISCORD_MESSAGE_LIMIT = 2000


def format_chat_log(message: discord.Message, question: str, answer: str) -> dict:
    """Return kwargs for one channel.send call containing a complete Q&A record."""
    author = message.author
    guild = message.guild
    if guild is None:
        source = "私訊（DM）"
        link = ""
    else:
        channel = message.channel
        source = (
            f"{guild.name}（ID：{guild.id}）\n"
            f"頻道：{getattr(channel, 'name', '未知')}（ID：{channel.id}）"
        )
        link = f"\n原始問題：{message.jump_url}"

    metadata = (
        f"提問者：{author.display_name}（帳號：{author.name}，ID：{author.id}）\n"
        f"來源：{source}{link}"
    )
    record = (
        f"{metadata}\n\n"
        f"問題：\n{question or '（僅提及機器人或沒有文字）'}\n\n"
        f"回答：\n{answer}"
    )

    # Count UTF-16 units conservatively so non-BMP characters stay within Discord's limit.
    if len(record.encode("utf-16-le")) // 2 <= _DISCORD_MESSAGE_LIMIT:
        kwargs = {"content": record}
    else:
        visible_metadata = f"聊天問答紀錄（內容已附檔）\n{metadata}"
        attachment = discord.File(
            io.BytesIO(record.encode("utf-8")),
            filename="chat-record.txt",
        )
        kwargs = {"content": visible_metadata, "file": attachment}

    kwargs.update(
        allowed_mentions=discord.AllowedMentions.none(),
        suppress_embeds=True,
    )
    return kwargs
