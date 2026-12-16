import datetime
import json
import re
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import discord
from discord.ext import commands


JSON_DIR = Path(__file__).resolve().parents[2] / "data" / "json"
SNIPE_FILE = JSON_DIR / "snipe.json"


STEAM_COMMAND_USAGE = (
  "用法：`ai-steam <Steam 網址>`\n"
  "若要直接啟動遊戲：`ai-steam run <商店網址或遊戲 ID>`"
)


def _steam_game_id(value):
  """Extract a numeric app ID from a Steam store URL or a bare ID."""
  value = value.strip().strip("<>")
  if value.isdigit():
    return value

  try:
    parsed = urlsplit(value)
  except ValueError:
    return None
  if parsed.scheme.lower() not in {"http", "https"}:
    return None
  if (parsed.hostname or "").lower().rstrip(".") not in {
    "store.steampowered.com",
    "www.store.steampowered.com",
  }:
    return None

  parts = [part for part in parsed.path.split("/") if part]
  if len(parts) >= 2 and parts[0].lower() == "app" and parts[1].isdigit():
    return parts[1]
  return None


def convert_steam_url(value):
  """Convert a supported Steam webpage URL to a Steam client URI."""
  value = (value or "").strip()
  if not value:
    return None

  run_match = re.fullmatch(r"run(?:game)?\s+(.+)", value, re.IGNORECASE)
  if run_match:
    game_id = _steam_game_id(run_match.group(1))
    return f"steam://rungameid/{game_id}" if game_id else None

  value = value.strip("<>")
  try:
    parsed = urlsplit(value)
  except ValueError:
    return None
  if parsed.scheme.lower() not in {"http", "https"}:
    return None

  host = (parsed.hostname or "").lower().rstrip(".")
  parts = [unquote(part) for part in parsed.path.split("/") if part]
  lowered_parts = [part.lower() for part in parts]

  if host in {"store.steampowered.com", "www.store.steampowered.com"}:
    game_id = _steam_game_id(value)
    return f"https://freestuffbot.xyz/ext/open-client/steam/{game_id}" if game_id else None

  if host not in {"steamcommunity.com", "www.steamcommunity.com"}:
    return None

  # These client pages refer to the signed-in user, so the profile prefix in
  # the webpage URL (for example /my/ or /id/name/) is intentionally ignored.
  if "tradeoffers" in lowered_parts:
    return "steam://url/OpenTradeOffers"
  if "inventory" in lowered_parts:
    return "steam://url/CommunityInventory"
  if "friends" in lowered_parts:
    return "steam://url/SteamIDFriends"

  if len(parts) >= 2 and lowered_parts[0] == "id" and parts[1]:
    custom_id = quote(parts[1], safe="-_.~")
    return f"steam://url/CommunityFilePage/{custom_id}"

  if (
    len(parts) >= 2
    and lowered_parts[0] == "profiles"
    and parts[1].isdigit()
  ):
    return f"steam://url/SteamIDPage/{parts[1]}"

  # A Steam Community game hub identifies an app and can be converted into a
  # direct-launch URI. Store pages remain store-opening links by default.
  if len(parts) >= 2 and lowered_parts[0] == "app" and parts[1].isdigit():
    return f"steam://rungameid/{parts[1]}"
  return None


def load_snipe_data():
  try:
    with open(SNIPE_FILE, "r", encoding="utf-8") as file:
      data = json.load(file)
  except (FileNotFoundError, json.JSONDecodeError):
    data = {}

  # 相容舊格式：舊格式直接把伺服器 ID 放在最外層。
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


class Snipe(commands.Cog):
  def __init__(self, bot):
    self.bot = bot

  async def delete_command_message(self, ctx):
    try:
      await ctx.message.delete()
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
      # 沒有管理訊息權限，或訊息已經被刪除時，不影響指令正常執行。
      pass

  async def send_snipe(self, ctx, category, number, is_edit=False):
    if ctx.guild is None:
      await ctx.send("這個指令不能在私訊使用")
      return
    if number > 15:
      await ctx.send("不能超過15 awa")
      return
    if number <= 0:
      await ctx.send("<:humm:899868504528937000>")
      return

    data = load_snipe_data()
    records = data[category].get(str(ctx.guild.id), [])
    if len(records) < number:
      await ctx.send("還沒有信息")
      return

    record = records[-number]
    embed = discord.Embed(
      title=f"UTC+0 {record[-1]}",
      color=0x00FFE1,
      timestamp=datetime.datetime.now(datetime.timezone.utc),
    )

    if is_edit:
      content = f"編輯前：{record[1]}\n編輯後：{record[2]}"
    else:
      content = record[1]

    # Discord Embed field value 最多 1024 個字元。
    embed.add_field(
      name=record[0],
      value=content[:1024],
      inline=False,
    )
    await ctx.send(embed=embed)

  @commands.command(name="steam")
  async def steam(self, ctx, *, url=None):
    """將 Steam 網頁網址轉成可由 Steam 用戶端開啟的 URI。"""
    converted = convert_steam_url(url)
    if converted is None:
      await ctx.send(f"無法辨識這個 Steam 網址。\n{STEAM_COMMAND_USAGE}")
      return
    await ctx.send(converted)

  @commands.command(aliases=["Snipe", "SNIPE"])
  async def snipe(self, ctx, number: int = 1):
    await self.delete_command_message(ctx)
    await self.send_snipe(ctx, "delete", number)

  @commands.command(
    name="snipe_edit",
    aliases=["SnipeEdit", "SNIPE_EDIT"],
  )
  async def snipe_edit(self, ctx, number: int = 1):
    await self.delete_command_message(ctx)
    await self.send_snipe(ctx, "edit", number, is_edit=True)


async def setup(bot):
  await bot.add_cog(Snipe(bot))
