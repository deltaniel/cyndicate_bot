import os
import io
import json
import datetime as dt
from zoneinfo import ZoneInfo
from typing import Optional, Tuple, List, Dict

import aiohttp
from dotenv import load_dotenv

import discord
from discord.ext import commands, tasks

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))

# Schedule configuration
TZ = ZoneInfo(os.getenv("POST_TZ", "America/New_York"))
POST_HOUR = int(os.getenv("POST_HOUR", "8"))      # 0-23
POST_MINUTE = int(os.getenv("POST_MINUTE", "0"))  # 0-59

# If enabled, downloads images and uploads them to Discord (most reliable).
FORCE_ATTACH = os.getenv("FORCE_ATTACH", "0").strip().lower() in ("1", "true", "yes", "y")

# Optional: send both comics in a single message (two embeds). Default: yes.
SINGLE_MESSAGE = os.getenv("SINGLE_MESSAGE", "1").strip().lower() in ("1", "true", "yes", "y")

# Comics to post. Add more entries here if desired.
COMICS: List[Dict[str, str]] = [
    {"title": "Garfield", "slug": "garfield"},
    {"title": "Calvin and Hobbes", "slug": "calvinandhobbes"},
]

BASE_URL = "https://www.gocomics.com"

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def _comic_page_url(slug: str, when: dt.datetime) -> str:
    # GoComics uses /<slug>/YYYY/MM/DD
    return f"{BASE_URL}/{slug}/{when.strftime('%Y/%m/%d')}"


def _extract_main_comic_asset_from_ld_json(html: str, expected_title_prefix: Optional[str] = None) -> str:
    """
    Parses all <script type="application/ld+json"> blocks and picks the ImageObject that best matches
    the main comic, using:
      - representativeOfPage == true (strong signal)
      - name starts with "<Title> -" if provided (medium signal)
      - contentUrl/url points at featureassets.gocomics.com/assets/ (weak signal)

    Returns a direct image URL (adds optimizer params if ld+json provides a bare asset URL).
    """
    needle = '<script type="application/ld+json">'
    scored: List[Tuple[int, str]] = []

    start = 0
    while True:
        i = html.find(needle, start)
        if i == -1:
            break
        j = html.find("</script>", i)
        if j == -1:
            break

        raw_json = html[i + len(needle): j].strip()
        start = j + len("</script>")

        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError:
            continue

        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            if obj.get("@type") != "ImageObject":
                continue

            name = (obj.get("name") or "").strip()
            rep = bool(obj.get("representativeOfPage"))
            content_url = obj.get("contentUrl") or obj.get("url")
            if not content_url:
                continue

            score = 0
            if rep:
                score += 10
            if expected_title_prefix:
                if name.lower().startswith((expected_title_prefix.lower() + " -").lower()):
                    score += 5
            if "featureassets.gocomics.com/assets/" in content_url:
                score += 2

            scored.append((score, content_url))

    if not scored:
        raise RuntimeError("No ld+json ImageObject with contentUrl/url found.")

    scored.sort(key=lambda t: t[0], reverse=True)
    best = scored[0][1]

    # If it's the bare asset URL, add optimizer params for a high-resolution image.
    if "featureassets.gocomics.com/assets/" in best and "optimizer=" not in best:
        best = f"{best}?optimizer=image&width=2800&quality=85"

    return best


async def fetch_comic(session: aiohttp.ClientSession, title: str, slug: str, when: dt.datetime) -> Tuple[str, str]:
    """
    Returns (comic_page_url, direct_image_url) for the given comic slug on the given date.
    """
    page_url = _comic_page_url(slug, when)
    async with session.get(page_url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        html = await resp.text()

    img_url = _extract_main_comic_asset_from_ld_json(html, expected_title_prefix=title)
    return page_url, img_url


async def _download_image_bytes(session: aiohttp.ClientSession, image_url: str) -> bytes:
    async with session.get(image_url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        return await resp.read()


def _safe_filename(title: str) -> str:
    base = "".join(ch.lower() if ch.isalnum() else "_" for ch in title).strip("_")
    return f"{base}.jpg"


async def build_embed_and_file(
    session: aiohttp.ClientSession,
    title: str,
    comic_page_url: str,
    image_url: str,
    date_label: str,
) -> Tuple[discord.Embed, Optional[discord.File]]:
    """
    Creates an embed. If FORCE_ATTACH=True, downloads the image and returns a File attachment.
    """
    embed = discord.Embed(title=f"{title} ({date_label})", url=comic_page_url)

    if not FORCE_ATTACH:
        embed.set_image(url=image_url)
        return embed, None

    img_bytes = await _download_image_bytes(session, image_url)
    filename = _safe_filename(title)
    file = discord.File(io.BytesIO(img_bytes), filename=filename)
    embed.set_image(url=f"attachment://{filename}")
    return embed, file


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id={bot.user.id})")
    if not post_comics.is_running():
        post_comics.start()


@tasks.loop(time=dt.time(hour=0, minute=0, tzinfo=TZ))  # placeholder; overridden in before_loop
async def post_comics():
    channel = bot.get_channel(CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(CHANNEL_ID)

    now = dt.datetime.now(TZ)
    date_label = now.strftime("%Y-%m-%d")

    headers = {"User-Agent": "Mozilla/5.0"}

    async with aiohttp.ClientSession(headers=headers) as session:
        embeds: List[discord.Embed] = []
        files: List[discord.File] = []

        # Fetch comics sequentially (simple + reliable). You can parallelize if you want.
        for c in COMICS:
            title, slug = c["title"], c["slug"]
            comic_page_url, image_url = await fetch_comic(session, title, slug, now)
            embed, file = await build_embed_and_file(session, title, comic_page_url, image_url, date_label)
            embeds.append(embed)
            if file is not None:
                files.append(file)

        if SINGLE_MESSAGE:
            # One post containing both embeds (and attachments if enabled)
            await channel.send(embeds=embeds, files=files if files else None)
        else:
            # Two separate posts
            for i, e in enumerate(embeds):
                if FORCE_ATTACH:
                    await channel.send(embed=e, file=files[i])
                else:
                    await channel.send(embed=e)


@post_comics.before_loop
async def before_post_comics():
    await bot.wait_until_ready()
    post_time = dt.time(hour=POST_HOUR, minute=POST_MINUTE, tzinfo=TZ)
    post_comics.change_interval(time=post_time)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("Missing DISCORD_TOKEN in environment.")
    if CHANNEL_ID == 0:
        raise SystemExit("Missing/invalid CHANNEL_ID in environment.")
    bot.run(DISCORD_TOKEN)
