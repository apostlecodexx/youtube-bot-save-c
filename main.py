import os
import re
import time
import shutil
import asyncio
import sqlite3
import tempfile
from pathlib import Path

from telethon import TelegramClient, events, Button, types
from yt_dlp import YoutubeDL
import imageio_ffmpeg

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]

LIMIT = 2_000_000_000

bot = TelegramClient(None, API_ID, API_HASH)
busy = asyncio.Lock()

db = sqlite3.connect("users.db")
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    downloads INTEGER DEFAULT 0,
    lang TEXT DEFAULT 'ru'
)
""")
db.commit()


def button(text, data, color="success"):
    b = Button.inline(text, data.encode())
    b.style = types.KeyboardButtonStyle(
        **{"bg_" + color: True}
    )
    return b


def register(uid):
    db.execute(
        "INSERT OR IGNORE INTO users(id) VALUES (?)",
        (uid,)
    )
    db.commit()


def language(uid):
    register(uid)
    return db.execute(
        "SELECT lang FROM users WHERE id=?",
        (uid,)
    ).fetchone()[0]


def menu(lang):
    ru = lang == "ru"
    return [
        [button(
            "📥 Скачать видео" if ru else "📥 Download",
            "download", "primary"
        )],
        [
            button(
                "👤 Мой профиль" if ru else "👤 Profile",
                "profile"
            ),
            button(
                "ℹ️ Помощь" if ru else "ℹ️ Help",
                "help"
            )
        ],
        [button(
            "⚙️ Сменить язык" if ru else "⚙️ Language",
            "language"
        )]
    ]


def back(lang):
    return [[button(
        "⬅️ Назад" if lang == "ru" else "⬅️ Back",
        "home", "danger"
    )]]


def welcome(name, lang):
    if lang == "ru":
        return (
            f"🤖 Привет, {name}!\n\n"
            "🎬 Я помогу тебе скачать видео, "
            "Shorts и аудио с YouTube.\n\n"
            "📌 Как пользоваться?\n"
            "Просто отправь мне ссылку на видео!\n\n"
            "📁 Максимальный размер — 2 ГБ.\n\n"
            "Выбери действие ниже 👇"
        )
    return (
        f"🤖 Hello, {name}!\n\n"
        "Send a YouTube video or Shorts link.\n\n"
        "Maximum file size — 2 GB."
    )


def extract_id(text):
    match = re.fullmatch(
        r"https?://(?:(?:www\.|m\.)?youtube\.com/"
        r"(?:watch\?v=|shorts/)|youtu\.be/)"
        r"([a-zA-Z0-9_-]{11})(?:[?&#].*)?",
        text.strip()
    )
    return match.group(1) if match else None


@bot.on(events.NewMessage(incoming=True))
async def messages(event):
    if not event.is_private:
        return

    user = await event.get_sender()
    uid = event.sender_id
    lang = language(uid)
    text = event.raw_text.strip()

    if text == "/start":
        await event.respond(
            welcome(user.first_name, lang),
            buttons=menu(lang),
            parse_mode=None
        )
        return

    video_id = extract_id(text)

    if not video_id:
        await event.respond(
            "🔗 Отправь ссылку на YouTube."
            if lang == "ru"
            else "🔗 Send a YouTube link.",
            buttons=back(lang)
        )
        return

    await event.respond(
        "🎬 Выбери качество видео:"
        if lang == "ru"
        else "🎬 Choose video quality:",
        buttons=[
            [
                button("1080p", f"1080:{video_id}", "primary"),
                button("720p", f"720:{video_id}", "primary")
            ],
            [
                button("480p", f"480:{video_id}", "primary"),
                button("360p", f"360:{video_id}", "primary")
            ],
            [button("🎧 MP3", f"mp3:{video_id}")],
            *back(lang)
        ]
    )


def download_file(folder, video_id, quality, progress):
    audio = quality == "mp3"
    height = 720 if audio else int(quality)

    options = {
        "outtmpl": folder + "/video.%(ext)s",
        "noplaylist": True,
        "max_filesize": LIMIT,
        "quiet": True,
        "retries": 3,
        "socket_timeout": 30,
        "progress_hooks": [progress],
        "merge_output_format": "mp4",
        "match_filter": lambda info, **kw:
            "Live stream" if info.get("is_live") else None
    }

    if not shutil.which("ffmpeg"):
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        (Path(folder) / "ffmpeg").symlink_to(exe)
        options["ffmpeg_location"] = folder

    if audio:
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192"
        }]
    else:
        options["format"] = (
            f"bestvideo[ext=mp4][vcodec^=avc]"
            f"[height<={height}]+bestaudio[ext=m4a]"
            f"/best[ext=mp4][height<={height}]"
        )

    url = "https://www.youtube.com/watch?v=" + video_id

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)

    filename = "video.mp3" if audio else "video.mp4"
    path = Path(folder) / filename

    if not info or not path.is_file():
        raise ValueError("File unavailable")

    if path.stat().st_size > LIMIT:
        raise OverflowError()

    return path, info.get("title", "YouTube")[:200]


async def download(event, video_id, quality, lang):
    ru = lang == "ru"

    if busy.locked():
        await event.respond(
            "⏳ Бот занят. Попробуй немного позже."
            if ru else "⏳ Busy. Try again later."
        )
        return

    async with busy:
        status = await event.respond(
            "⏱ Скачиваю..." if ru else "⏱ Downloading..."
        )

        loop = asyncio.get_running_loop()
        last = 0

        async def edit(text):
            try:
                await status.edit(text)
            except Exception:
                pass

        def progress(data):
            nonlocal last

            size = data.get("downloaded_bytes") or 0
            total = (
                data.get("total_bytes")
                or data.get("total_bytes_estimate")
            )

            if size > LIMIT:
                raise OverflowError()

            if time.monotonic() - last < 5:
                return

            last = time.monotonic()

            text = "⏱ Скачиваю..." if ru else "Downloading..."

            if total:
                percent = min(100, int(size * 100 / total))
                n = percent // 10
                bar = "▰" * n + "▱" * (10 - n)
                text += f"\n{bar} {percent}%"
                text += f"\n{size/1e6:.1f} / {total/1e6:.1f} MB"
            else:
                text += f"\n{size/1e6:.1f} MB"

            asyncio.run_coroutine_threadsafe(
                edit(text), loop
            )

        async def upload(sent, total):
            nonlocal last

            if time.monotonic() - last < 5:
                return

            last = time.monotonic()
            percent = int(sent * 100 / total)
            n = percent // 10
            bar = "▰" * n + "▱" * (10 - n)

            title = (
                "✈️ Загружаю в Telegram..."
                if ru else "✈️ Uploading..."
            )

            await edit(f"{title}\n{bar} {percent}%")

        try:
            with tempfile.TemporaryDirectory() as folder:
                path, title = await asyncio.to_thread(
                    download_file,
                    folder,
                    video_id,
                    quality,
                    progress
                )

                await edit(
                    "✈️ Почти готово! Отправляю файл..."
                    if ru else "✈️ Uploading file..."
                )

                await bot.send_file(
                    await event.get_input_chat(),
                    str(path),
                    caption=title,
                    supports_streaming=quality != "mp3",
                    progress_callback=upload,
                    parse_mode=None
                )

                db.execute(
                    "UPDATE users SET downloads=downloads+1 "
                    "WHERE id=?",
                    (event.sender_id,)
                )
                db.commit()

                await edit("✅ Готово!" if ru else "✅ Done!")

        except OverflowError:
            await edit(
                "❌ Файл больше 2 ГБ. Выбери качество ниже."
                if ru else "❌ File exceeds 2 GB."
            )

        except Exception as error:
            print(type(error).__name__, flush=True)
            await edit(
                "❌ Не удалось скачать или отправить файл. "
                "Попробуй другую ссылку или качество ниже."
                if ru else "❌ Download or upload failed."
            )


@bot.on(events.CallbackQuery())
async def callbacks(event):
    if not event.is_private:
        return

    await event.answer()

    uid = event.sender_id
    user = await event.get_sender()
    data = event.data.decode()
    lang = language(uid)
    ru = lang == "ru"

    if data in ("ru", "en"):
        db.execute(
            "UPDATE users SET lang=? WHERE id=?",
            (data, uid)
        )
        db.commit()
        lang = data
        data = "home"

    if data == "home":
        await event.edit(
            welcome(user.first_name, lang),
            buttons=menu(lang),
            parse_mode=None
        )

    elif data == "download":
        await event.edit(
            "📥 Скачивание с YouTube\n\n"
            "Отправь мне ссылку на:\n"
            "• Видео\n"
            "• Shorts\n\n"
            "📁 Лимит — 2 ГБ."
            if ru else "📥 Send a YouTube link.",
            buttons=back(lang)
        )

    elif data == "profile":
        count = db.execute(
            "SELECT downloads FROM users WHERE id=?",
            (uid,)
        ).fetchone()[0]

        name = user.first_name

        await event.edit(
            (
                f"👤 Твой профиль\n\n"
                f"📝 Имя: {name}\n"
                f"🆔 ID: {uid}\n"
                f"📥 Скачиваний: {count}"
            ) if ru else (
                f"👤 Profile\n\n"
                f"Name: {name}\n"
                f"ID: {uid}\n"
                f"Downloads: {count}"
            ),
            buttons=back(lang),
            parse_mode=None
        )

    elif data == "help":
        await event.edit(
            "ℹ️ Помощь\n\n"
            "1. Скопируй ссылку YouTube.\n"
            "2. Отправь её боту.\n"
            "3. Выбери качество.\n"
            "4. Дождись отправки файла.\n\n"
            "Скачивай только разрешённые материалы."
            if ru else
            "Send a YouTube link and select quality.",
            buttons=back(lang)
        )

    elif data == "language":
        await event.edit(
            "🌐 Выбери язык / Choose language",
            buttons=[
                [
                    button("🇷🇺 Русский", "ru"),
                    button("🇬🇧 English", "en")
                ],
                *back(lang)
            ]
        )

    elif re.fullmatch(
        r"(1080|720|480|360|mp3):[a-zA-Z0-9_-]{11}",
        data
    ):
        quality, video_id = data.split(":")
        await download(event, video_id, quality, lang)


async def main():
    await bot.start(bot_token=BOT_TOKEN)
    print("Бот запущен!", flush=True)
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
