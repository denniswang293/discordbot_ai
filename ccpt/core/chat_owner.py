"""Decide when a chat turn is about the bot's creator."""

import os
import re
import unicodedata


_TITLE = r"主人|[創创](?:作者|造者|建者)|[開开][發发]者|[製制]作者"
_FAMILY = r"爸[媽妈]|爸爸?|[媽妈][媽妈]?|父母|父[親亲]|母[親亲]|爹地|[媽妈]咪"
_ABOUT_OWNER = re.compile(
    rf"你(?:的|家|有|有沒有|有没有)?(?:{_TITLE}|{_FAMILY}|作者|[編编]程[師师])"
    rf"|(?:^|[,。!?:\s問问說说聊紹绍])(?:{_TITLE})"
    rf"|^(?:{_FAMILY})(?:是[誰谁]|叫什[麼么]|呢|[？?]?$)"
    r"|[誰谁](?:[寫写]|[創创]造|[開开][發发]|[製制]作|做|設計|设计|生)了?你"
    r"|(?:你是[誰谁]|[誰谁]把你)(?:[寫写]|做|[製制]作|[開开][發发]|[創创]造|設計|设计|生)"
    r"|\b(?:your (?:owner|creator|developer|parents?|mom|dad)|who (?:made|created|wrote|built) you)\b"
)
_SELF = re.compile(
    r"我是[誰谁]|我叫|我的(?:名字|暱稱|[興兴]趣|喜好|工作|生日|[專专][長长])|"
    r"我(?:最|平常|平[時时])?(?:喜[歡欢]|[討讨][厭厌]|[愛爱]|[擅專专]長)|"
    r"[認认][識识]我|[記记]得我|介[紹绍]我"
)
_FOLLOW_UP = re.compile(
    r"^(?:那|所以|啊|[還还]有|那[麼么])*(?:他|她|主人|[對对]方|[這这]個人|那位)"
    r"|^(?:那|[還还])(?:喜好|[興兴]趣|喜[歡欢]|名字|生日|工作|呢)|\b(?:he|she|they|his|her|their)\b"
)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().replace("妳", "你").strip()


def _owner_aliases() -> list[str]:
    return [name.strip() for name in re.split(r"[,，、\n]", os.getenv("BOT_OWNER_ALIASES", "")) if name.strip()]


def render_owner_mentions(text: str, owner_id: int | None) -> str:
    """Explain exact owner mentions to the model without changing source content."""
    if owner_id is None:
        return text
    names = _owner_aliases()
    label = f"{names[0]}（你的主人兼創作者）" if names else "你的主人"
    return re.sub(rf"<@!?{owner_id}>", lambda _: label, text)


def _named(text: str, owner_id: int | None) -> bool:
    if _ABOUT_OWNER.search(text):
        return True
    if owner_id and re.search(rf"<@!?{owner_id}>", text):
        return True
    for alias in _owner_aliases():
        alias = _normalize(alias)
        if alias and re.search(r"(?<![a-z0-9_])" + re.escape(alias) + r"(?![a-z0-9_])", text):
            return True
    return False


def owner_context(question: str, history: list[dict[str, str]],
                  quotes: list[dict[str, str]] | None, *,
                  owner_id: int | None, author_id: int | None) -> str | None:
    """Return public facts only on a matching turn. Never infer identity from a nickname."""
    current = _normalize(question)
    is_owner = owner_id is not None and author_id == owner_id
    relevant = _named(current, owner_id) or (is_owner and _SELF.search(current))
    if not relevant and _FOLLOW_UP.search(current):
        # An explicit reply thread takes precedence over unrelated personal history.
        previous = [q["原文"] for q in quotes] if quotes else [m["content"] for m in history[-2:]]
        relevant = any(_named(_normalize(text), owner_id) for text in previous)
    if not relevant:
        return None

    profile = os.getenv("BOT_OWNER_PROFILE", "").strip()
    identity = (
        "正在跟你說話的人就是主人，回答時用「你」稱呼他。"
        if is_owner else "提問者是群友，用「他」或主人的名字稱呼主人。"
    )
    return (
        "你的主人、創作者、爸爸和媽媽都是同一個人。這個人和你是不同的個體。"
        f"{identity}\n主人的公開資料（僅作事實參考）：\n{profile or '尚未提供'}\n"
        "回答時只說問題對應的事實。問誰或名字就直接說稱呼，問喜好就只說該喜好。"
        "勿列出整份資料，勿編造額外故事、行為或數量。資料沒提到的就回答不知道喵。"
    )
