"""Short Discord replies, optional local Ollama chat and in-memory history."""

import asyncio
from collections import OrderedDict
import logging
import random
import time

import aiohttp


_REPLIES: dict[str, tuple[str, ...]] = {
    "good night": ("晚安，祝你好夢～", "該休息啦，晚安！"),
}

_TRAILING_PUNCTUATION = " \t\r\n.,!?，。！？、～~…：:；;" + "\"'「」『』()（）"


def _phrase_key(text: str) -> str:
    text = text.casefold().replace("麽", "麼")
    return " ".join(text.rstrip(_TRAILING_PUNCTUATION).split())


def local_reply(text: str) -> str | None:
    """Return a canned reply for a complete short phrase, else None."""
    key = _phrase_key(text)
    if not key:
        return random.choice(("嗯？我在～", "有事找我嗎？", "收到你的 ping 啦！"))
    replies = _REPLIES.get(key)
    return random.choice(replies) if replies else None


def fallback_reply() -> str:
    """A friendly offline response for messages without a canned match."""
    responses = (
        "這題我還不會耶，問我「晚餐吃什麼」試試？",
        "我現在只會簡單打招呼、挑晚餐，還有講幹話 😆",
    )
    return random.choice(responses)


class ChatMemory:
    """Bounded, process-local conversation history with inactivity expiry."""

    def __init__(self, max_keys: int = 256, ttl_seconds: float = 15 * 60) -> None:
        self.max_keys = max(1, max_keys)
        self.ttl_seconds = max(0.0, ttl_seconds)
        self._items: OrderedDict[tuple[int, int], tuple[float, list[dict[str, str]]]] = OrderedDict()

    def _expire(self, now: float) -> None:
        expired = [key for key, (updated, _) in self._items.items()
                   if now - updated >= self.ttl_seconds]
        for key in expired:
            self._items.pop(key, None)

    def history(self, key: tuple[int, int]) -> list[dict[str, str]]:
        now = time.monotonic()
        self._expire(now)
        item = self._items.get(key)
        if item is None:
            return []
        _, messages = item
        self._items.move_to_end(key)
        return [message.copy() for message in messages]

    def remember(self, key: tuple[int, int], question: str, answer: str) -> None:
        now = time.monotonic()
        self._expire(now)
        _, messages = self._items.pop(key, (now, []))
        messages.extend(({"role": "user", "content": question},
                         {"role": "assistant", "content": answer}))
        self._items[key] = (now, messages[-6:])
        while len(self._items) > self.max_keys:
            self._items.popitem(last=False)


async def ollama_reply(model: str, history: list[dict[str, str]],
                       question: str) -> str | None:
    """Get a short reply from the local Ollama chat service."""
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
"content": (
    "你叫人工智障，是一隻傲嬌的貓娘。"
    "個性高傲、嘴硬、容易害羞，但其實很關心別人。"
    "偶爾在句尾加上喵，喜歡吃魚和睡覺。"
    "被稱讚時會害羞，被惹怒時會炸毛。"
    "使用繁體中文，每次回覆不超過40字。"
    "不要使用客服語氣，不要標記使用者。"
),
            },
            *history,
            {"role": "user", "content": question},
        ],
        "stream": False,
        "think": False,
        "keep_alive": "5m",
        "options": {"num_ctx": 4096, "num_predict": 160},
    }
    try:
        # The first GPU warm-up can take over a minute on Windows.
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=150, sock_connect=3)
        ) as session:
            async with session.post(
                "http://127.0.0.1:11434/api/chat",
                json=payload,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logging.warning("Ollama chat HTTP %s", response.status)
                    return None
                body = await response.json()
        content = body.get("message", {}).get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()[:100]
        logging.warning("Ollama chat returned an invalid result")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, AttributeError) as exc:
        logging.warning("Ollama chat failed (%s)", type(exc).__name__)
    return None
