"""Regression tests for selectively adding public owner facts to chat context."""

import os
import unittest
from unittest.mock import patch

from ccpt.core.chat import ollama_reply
from ccpt.core.test_chat_privacy import mocked_session


OWNER_PROFILE = """主人叫阿木，也有人叫他 Wood。
興趣：模型火車。
他住在台灣，喜歡散步。"""


class ChatOwnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "BOT_OWNER_PROFILE": OWNER_PROFILE,
            "BOT_OWNER_ALIASES": "阿木,Wood",
            "OLLAMA_SYSTEM_PROMPT": "測試用貓咪角色",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    async def assert_owner_fact(self, question, history=None, quotes=None,
                                owner_id=12345, author_id=67890, present=True):
        session = mocked_session("收到喵")
        with patch("ccpt.core.chat.aiohttp.ClientSession", return_value=session):
            await ollama_reply("test", history or [], question, quotes=quotes,
                               owner_id=owner_id, author_id=author_id)
        messages = session.post.call_args.kwargs["json"]["messages"]
        system = messages[0]["content"]
        if present:
            self.assertIn("模型火車", system)
        else:
            self.assertNotIn("模型火車", system)

    async def test_direct_owner_questions(self):
        for question in (
            "你主人是誰", "妳的創作者喜歡什麼", "你爸媽是誰", "誰寫了你",
            "阿木平時喜歡什麼", "<@12345> 喜歡什麼",
        ):
            with self.subTest(question=question):
                await self.assert_owner_fact(question)

    async def test_ollama_payload_renders_only_exact_owner_mentions(self):
        original = "你喜歡 <@12345> 嗎？也看看 <@!12345>，但 <@99999> 不要改。"
        original_history = [{"role": "user", "content": "之前提到 <@12345> 和 <@99999>"}]
        history = [dict(original_history[0])]
        session = mocked_session("收到喵")
        with patch("ccpt.core.chat.aiohttp.ClientSession", return_value=session):
            await ollama_reply("test", history, original, owner_id=12345, author_id=67890)
        messages = session.post.call_args.kwargs["json"]["messages"]
        self.assertEqual("你喜歡 阿木（你的主人兼創作者） 嗎？也看看 阿木（你的主人兼創作者），但 <@99999> 不要改。", messages[-1]["content"])
        self.assertIn("<@99999>", messages[-1]["content"])
        self.assertNotIn("<@12345>", messages[-1]["content"])
        self.assertIn("阿木（你的主人兼創作者）", messages[-2]["content"])
        self.assertIn("<@99999>", messages[-2]["content"])
        self.assertEqual(original_history, history)

    async def test_ollama_payload_renders_mentions_in_quotes(self):
        quotes = [{"發言者": "友人", "原文": "你喜歡 <@!12345> 嗎？ <@99999>"}]
        session = mocked_session("收到喵")
        with patch("ccpt.core.chat.aiohttp.ClientSession", return_value=session):
            await ollama_reply("test", [], "那他呢？", quotes=quotes,
                               owner_id=12345, author_id=67890)
        content = session.post.call_args.kwargs["json"]["messages"][-1]["content"]
        self.assertIn("阿木（你的主人兼創作者）", content)
        self.assertIn("<@99999>", content)
        self.assertIn("<@!12345>", quotes[0]["原文"])

    async def test_mention_fallback_without_alias(self):
        with patch.dict(os.environ, {"BOT_OWNER_ALIASES": " ,、 "}):
            session = mocked_session("收到喵")
            with patch("ccpt.core.chat.aiohttp.ClientSession", return_value=session):
                await ollama_reply("test", [], "<@12345> 嗎", owner_id=12345, author_id=67890)
            self.assertIn("你的主人", session.post.call_args.kwargs["json"]["messages"][-1]["content"])

    async def test_verified_owner_can_ask_about_self(self):
        await self.assert_owner_fact("我喜歡什麼", author_id=12345)

    async def test_owner_follow_up_uses_recent_history(self):
        history = [
            {"role": "user", "content": "阿木平時喜歡什麼"},
            {"role": "assistant", "content": "他喜歡模型火車。"},
        ]
        await self.assert_owner_fact("那他喜歡什麼？", history=history)

    async def test_owner_follow_up_uses_quoted_context(self):
        quotes = [
            {"發言者": "其他群友", "原文": "阿木平時喜歡什麼"},
            {"發言者": "你（Bot）", "原文": "他喜歡模型火車。"},
        ]
        await self.assert_owner_fact("那他喜歡什麼？", quotes=quotes)

    async def test_unrelated_and_ambiguous_questions_do_not_add_owner_fact(self):
        cases = (
            ("今天天氣如何？", [], None, 67890),
            ("我的爸媽是誰", [], None, 67890),
            ("我的主人是誰", [], None, 67890),
            ("我喜歡什麼", [], None, 99999),
            ("wooden 的家具怎麼保養？", [], None, 67890),
            ("你喜歡 <@123456> 嗎？", [], None, 67890),
            ("今天吃什麼", [{"role": "user", "content": "阿木平時喜歡什麼"},
                            {"role": "assistant", "content": "他喜歡模型火車。"}], None, 67890),
        )
        for question, history, quotes, author_id in cases:
            with self.subTest(question=question):
                await self.assert_owner_fact(question, history, quotes,
                                             author_id=author_id, present=False)

    async def test_empty_profile_does_not_add_owner_fact(self):
        with patch.dict(os.environ, {"BOT_OWNER_PROFILE": ""}):
            await self.assert_owner_fact("你主人是誰", present=False)


if __name__ == "__main__":
    unittest.main()
