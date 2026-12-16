import logging
import os, time
from pathlib import Path
import aiohttp
import discord
from discord.ext import commands
import json, asyncio, random
from keep_alive import keep_alive
import datetime
import urllib.request as req
from dotenv import load_dotenv
from typing import Optional 
from ccpt.core.chat import ChatMemory, fallback_reply, local_reply, ollama_reply
from ccpt.core.chat_context import reply_context, reply_parent
from ccpt.core.chat_guard import PromptDisclosureBlocked
from ccpt.core.chat_log import format_chat_log

PROJECT_ROOT = Path(__file__).resolve().parent
JSON_DIR = PROJECT_ROOT / "data" / "json"
load_dotenv(PROJECT_ROOT / ".env")

CHAT_LOG_GUILD_ID = 822758670919663646
CHAT_LOG_CHANNEL_ID = 926014780962111509
CHAT_AI_ENABLED = os.getenv("CHAT_AI_ENABLED", "").strip().lower() == "true"
if CHAT_AI_ENABLED:
    OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct").strip()
    if not OLLAMA_MODEL or "cloud" in OLLAMA_MODEL.lower():
        print("請設定本機 OLLAMA_MODEL，暫時使用語錄回覆。")
        CHAT_AI_ENABLED = False

chat_memory = ChatMemory()
chat_cooldown = commands.CooldownMapping.from_cooldown(1, 5, commands.BucketType.user)
chat_pending: set[int] = set()


def chat_owner_id() -> int | None:
    """Identify the creator for conversation only. This grants no bot permissions."""
    configured = os.getenv("BOT_OWNER_ID", "").strip()
    if configured:
        return int(configured) if configured.isdecimal() and len(configured) <= 20 else None
    app = bot.application
    if app is None:
        return None
    return app.team.owner_id if app.team else app.owner.id


async def get(n):
  if n == 0:
    with open(JSON_DIR / "st.json", "r", encoding="utf-8") as f:
        users = json.load(f)
  if n == 1:
    with open(JSON_DIR / "log.json", "r", encoding="utf-8") as f:
        users = json.load(f)
  return users

intents = discord.Intents().all()
bot = commands.Bot(command_prefix="ai-", intents=intents)
#bot.remove_command('help')#内建的help去除程式

# 每個頻道各自保留上一則非機器人文字訊息。
last_message_by_channel: dict[int, str] = {}
repeat_cooldown_by_channel: dict[int, float] = {}
REPEAT_COOLDOWN_SECONDS = 10 * 60
RANDOM_CHAT_CHANCE = 0.02

with open(JSON_DIR / "data.json", "r", encoding="utf8") as file:
    dict_data = json.loads(file.read())

async def isEnd(str):
    if str != '' and str[-1] in "。？！?!":
        return True
    return False

async def generate(param_topic, param_min_length):
    min_length = 0
    param_min_length = int(param_min_length)

    list_famous = dict_data['famous'].copy()
    random.shuffle(list_famous)
    list_bullshit = dict_data['bullshit'].copy()
    random.shuffle(list_bullshit)     

    # 生成文字資料
    str_gen = ""
    while min_length < param_min_length:
        int_rand = random.randint(0, 99)

        if int_rand < 5 and await isEnd(str_gen):

            str_gen += "\n\n"

        elif int_rand < 27:
            if len(list_famous) == 0:
                break
            sentence_famous = list_famous.pop(0)
            str_before = dict_data['before'][ random.randint(0, len(dict_data['before']) - 1 ) ]

            str_after = dict_data['after'][ random.randint(0, len(dict_data['after']) - 1) ]

            sentence_famous = sentence_famous.replace("a", str_before)
            sentence_famous = sentence_famous.replace("b", str_after)

            str_gen += sentence_famous

        else:
            if len(list_bullshit) == 0:
                break

            sentence_bullshit = list_bullshit.pop(0)

            sentence_bullshit = sentence_bullshit.replace("x", param_topic)

            str_gen += sentence_bullshit

        min_length = len(str_gen)

    if param_topic not in str_gen:
        return f"說到{param_topic}，{str_gen}"
    
    # 回傳結果
    return str_gen

async def load_snipe_data():
  try:
    with open(JSON_DIR / "snipe.json", "r", encoding="utf-8") as file:
      data = json.load(file)
  except (FileNotFoundError, json.JSONDecodeError):
    data = {}

  # 相容舊格式：舊格式直接用伺服器 ID 當作最外層 key。
  if "delete" not in data:
    data["delete"] = {
      key: value for key, value in data.items()
      if key not in {"delete", "edit"}
    }
  if not isinstance(data.get("delete"), dict):
    data["delete"] = {}
  if not isinstance(data.get("edit"), dict):
    data["edit"] = {}
  return data


async def save_snipe_data(data):
  with open(JSON_DIR / "snipe.json", "w", encoding="utf-8") as file:
    json.dump(data, file, ensure_ascii=False, indent=2)


async def awa(message, mysg):
  data = await load_snipe_data()
  guild_id = str(message.guild.id)
  records = data["delete"].setdefault(guild_id, [])
  records.append([
    f"{message.author.name}#{message.author.discriminator}",
    mysg,
    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
  ])
  data["delete"][guild_id] = records[-15:]
  await save_snipe_data(data)


async def awa_edit(message_before, message_after):
  data = await load_snipe_data()
  guild_id = str(message_before.guild.id)
  records = data["edit"].setdefault(guild_id, [])
  records.append([
    f"{message_before.author.name}#{message_before.author.discriminator}",
    message_before.content,
    message_after.content,
    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
  ])
  data["edit"][guild_id] = records[-15:]
  await save_snipe_data(data)


def is_snipe_blacklisted(message):
  return (
    message.author.id == 760492945022779432
    or message.content.startswith("ai-")
  )

@bot.event
async def on_message_delete(message):
  if (
    message.guild is None
    or message.author.bot
    or not message.content
    or is_snipe_blacklisted(message)
  ):
    return
  await awa(message, message.content)


@bot.event
async def on_message_edit(message_before, message_after):
  if (
    message_before.guild is None
    or message_before.author.bot
    or not message_before.content
    or message_before.content == message_after.content
    or is_snipe_blacklisted(message_before)
    or is_snipe_blacklisted(message_after)
  ):
    return
  await awa_edit(message_before, message_after)


@bot.event
async def on_ready():            
    print('《{0.user}》出倉'.format(bot))
    # while True:
    #  await bot.change_presence(activity=discord.Game(name="3!help"))
    #  await asyncio.sleep(5)
    #  await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=f"{len(bot.guilds)} 個伺服器"))
    #  await asyncio.sleep(5)
    #  await bot.change_presence(activity=discord.Game(name="ヾ(≧▽≦*)o"))
    #  await asyncio.sleep(5)
  
# for Filename in os.listdir('./commands'):
#     if Filename.endswith('.py'):
#         bot.load_extension(F'commands.{Filename[:-3]}')

# @bot.command()
# async def test(ctx,*, ext):
#   await ctx.send(ext)

@bot.command()
async def test(ctx, channel: Optional[discord.TextChannel], *, msg: commands.clean_content):
    channel = channel or ctx.channel
    await ctx.message.delete()
    await channel.send(msg, allowed_mentions = discord.AllowedMentions.none())
    channelog = bot.get_channel(926014780962111509)
    await channelog.send(f"say:{ctx.message.author.name}-{msg}")


async def sync_chat_log(message: discord.Message, question: str, answer: str) -> None:
    """Mirror only completed bot conversations to the configured guild and channel."""
    try:
        channel = bot.get_channel(CHAT_LOG_CHANNEL_ID)
        if channel is None:
            channel = await bot.fetch_channel(CHAT_LOG_CHANNEL_ID)
        if (getattr(getattr(channel, "guild", None), "id", None) != CHAT_LOG_GUILD_ID
                or channel.id != CHAT_LOG_CHANNEL_ID or not hasattr(channel, "send")):
            logging.warning("聊天紀錄目的地不符，已略過訊息 %s", message.id)
            return
        await channel.send(**format_chat_log(message, question, answer))
    except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        logging.warning("無法同步訊息 %s 至頻道 %s (%s)",
                        message.id, CHAT_LOG_CHANNEL_ID, type(exc).__name__)


async def handle_chat(message: discord.Message) -> bool:
    if message.content.startswith("ai-"):
        return False

    me = bot.user
    if me is None:
        return False
    tags = (f"<@{me.id}>", f"<@!{me.id}>")
    mentioned = me in message.mentions and any(tag in message.content for tag in tags)
    referenced = await reply_parent(message)
    is_reply = referenced is not None and referenced.author.id == me.id
    if not (mentioned or is_reply):
        return await maybe_random_chat(message, referenced)

    # Consume repeated pings here so they cannot also trigger the channel echo.
    user_id = message.author.id
    if user_id in chat_pending or chat_cooldown.update_rate_limit(message, time.monotonic()):
        return True

    text = message.content.replace(tags[0], "").replace(tags[1], "").strip()
    key = (message.channel.id, user_id)
    chat_pending.add(user_id)
    try:
        remember = False
        if text == "幹話":
            topics = (await get(0))["topic"]
            answer = await generate(random.choice(topics), random.randint(10, 100))
        elif len(text) > 1000:
            answer = "訊息有點長，幫我縮到 1000 字以內好嗎？"
        else:
            answer = local_reply(text)
            if answer is None and CHAT_AI_ENABLED:
                quotes = await reply_context(message, referenced, me.id)
                history = chat_memory.history(key)
                try:
                    answer = await ollama_reply(
                        OLLAMA_MODEL, history, text, quotes=quotes,
                        owner_id=chat_owner_id(), author_id=user_id,
                    )
                except PromptDisclosureBlocked:
                    answer = "這是本喵的秘密，才不告訴你喵！"
                else:
                    remember = bool(answer)
                    if not answer:
                        answer = "我暫時連不上 AI，晚點再問我一次好嗎？"
            elif answer is None:
                answer = fallback_reply()
            else:
                remember = bool(CHAT_AI_ENABLED and text)

        await message.reply(answer, allowed_mentions=discord.AllowedMentions.none())
        if remember:
            chat_memory.remember(key, text, answer)
    finally:
        chat_pending.discard(user_id)
    await sync_chat_log(message, text, answer)
    return True


async def maybe_random_chat(message: discord.Message, referenced: discord.Message | None = None) -> bool:
    if (
        not CHAT_AI_ENABLED
        or message.guild is None
        or message.webhook_id is not None
        or message.type not in (discord.MessageType.default, discord.MessageType.reply)
        or not message.content.strip()
        or len(message.content) > 1000
        or message.content.startswith("ai-")
    ):
        return False
    if random.random() >= RANDOM_CHAT_CHANCE:
        return False

    user_id = message.author.id
    if user_id in chat_pending or chat_cooldown.update_rate_limit(message, time.monotonic()):
        return False

    text = message.content.strip()
    key = (message.channel.id, user_id)
    chat_pending.add(user_id)
    try:
        answer = local_reply(text)
        if answer is None:
            quotes = await reply_context(message, referenced, bot.user.id)
            history = chat_memory.history(key)
            try:
                answer = await ollama_reply(
                    OLLAMA_MODEL, history, text, quotes=quotes, spontaneous=True,
                    owner_id=chat_owner_id(), author_id=user_id,
                )
            except PromptDisclosureBlocked:
                # Skip unsolicited replies, including the duplicate-message echo.
                return True
        if not answer:
            return False

        await message.reply(answer, allowed_mentions=discord.AllowedMentions.none())
        chat_memory.remember(key, text, answer)
    finally:
        chat_pending.discard(user_id)
    await sync_chat_log(message, text, answer)
    return True


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if await handle_chat(message):
        return

    if message.content:
        channel_id = message.channel.id
        now = time.monotonic()
        cooldown_until = repeat_cooldown_by_channel.get(channel_id, 0)

        if now >= cooldown_until:
            repeat_cooldown_by_channel.pop(channel_id, None)
            previous_content = last_message_by_channel.get(channel_id)
            last_message_by_channel[channel_id] = message.content

            if previous_content == message.content:
                repeat_cooldown_by_channel[channel_id] = now + REPEAT_COOLDOWN_SECONDS
                last_message_by_channel.pop(channel_id, None)
                await message.channel.send(
                    message.content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

    await bot.process_commands(message)

async def load_extensions():
    for file in os.listdir('./ccpt/cmd'):
        if file.endswith('.py') and file != '__init__.py' and not file.startswith('test_'):
            await bot.load_extension(f'ccpt.cmd.{file[:-3]}')

async def main():
    async with bot:
        await load_extensions() 
        token = os.getenv('DISCORD_TOKEN')
        if not token or token.strip() in {'your_token_here', 'YOUR_DISCORD_BOT_TOKEN'}:
            raise RuntimeError(
                f"找不到 DISCORD_TOKEN，請在 {PROJECT_ROOT / '.env'} 設定 Discord Bot Token"
            )
        await bot.start(token.strip())

if __name__ == '__main__':
    keep_alive() 
    asyncio.run(main())
