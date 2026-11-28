import asyncio
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import httpx
from aiohttp import web
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
OWNER = int(os.environ.get("ALLOWED_USER_ID", "0") or 0)
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
META_TOKEN = os.environ.get("META_ACCESS_TOKEN", "")
GV = os.environ.get("GRAPH_VERSION", "v23.0")
IG_ID = os.environ.get("IG_USER_ID", "17841475294934453")
PAGES = {
    "fx": os.environ.get("FX_PAGE_ID", "1249537901572162"),
    "deep": os.environ.get("DEEP_PAGE_ID", "1352400457967654"),
}
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "5.5"))))

DATA = "/tmp/botdata"
MEDIA = DATA + "/media"
JOBS = DATA + "/jobs.json"
VIDEO_EXT = {".mp4", ".mov"}
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
for d in (DATA, MEDIA, DATA + "/dl"):
    os.makedirs(d, exist_ok=True)

HELP = (
    "Send me a photo or video with a caption, e.g.\n"
    "post to instagram and fx at 6pm: Nice evening\n\n"
    "Or send a Google Drive link (file shared as Anyone with the link) with the time and caption.\n"
    "Targets: instagram, fx (FX Pulse Bangla), deep (Deep Realities).\n"
    "/jobs shows scheduled posts."
)


def new_name(ext):
    return secrets.token_urlsafe(10) + ext


def load_jobs():
    try:
        with open(JOBS) as f:
            return json.load(f)
    except Exception:
        return []


def save_jobs(jobs):
    with open(JOBS, "w") as f:
        json.dump(jobs, f)


async def graph(method, path, **params):
    url = f"https://graph.facebook.com/{GV}/{path}"
    async with httpx.AsyncClient(timeout=180) as c:
        if method == "POST":
            r = await c.post(url, data=params)
        else:
            r = await c.get(url, params=params)
    j = r.json()
    if r.status_code >= 400 or "error" in j:
        raise RuntimeError(j.get("error", {}).get("message", r.text))
    return j


async def post_instagram(url, kind, caption):
    if kind == "video":
        c = await graph("POST", f"{IG_ID}/media", media_type="REELS", video_url=url, caption=caption, access_token=META_TOKEN)
        for _ in range(72):
            s = await graph("GET", c["id"], fields="status_code", access_token=META_TOKEN)
            if s.get("status_code") == "FINISHED":
                break
            if s.get("status_code") == "ERROR":
                raise RuntimeError("Instagram could not process the video")
            await asyncio.sleep(5)
    else:
        c = await graph("POST", f"{IG_ID}/media", image_url=url, caption=caption, access_token=META_TOKEN)
    r = await graph("POST", f"{IG_ID}/media_publish", creation_id=c["id"], access_token=META_TOKEN)
    return r["id"]


async def page_token(page_id):
    try:
        j = await graph("GET", page_id, fields="access_token", access_token=META_TOKEN)
        return j.get("access_token", META_TOKEN)
    except Exception:
        return META_TOKEN


async def post_facebook(key, url, kind, caption):
    pid = PAGES[key]
    tok = await page_token(pid)
    if kind == "video":
        r = await graph("POST", f"{pid}/videos", file_url=url, description=caption, access_token=tok)
    else:
        r = await graph("POST", f"{pid}/photos", url=url, caption=caption, access_token=tok)
    return r.get("post_id") or r.get("id")


async def publish(kind, url, caption, targets):
    if not META_TOKEN:
        return [f"Not posted: META_ACCESS_TOKEN is not set yet. Public link of your file:\n{url}"]
    out = []
    for t in targets:
        label = {"instagram": "Instagram", "fx": "FX Pulse Bangla", "deep": "Deep Realities"}[t]
        try:
            if t == "instagram":
                pid = await post_instagram(url, kind, caption)
            else:
                pid = await post_facebook(t, url, kind, caption)
            out.append(f"{label}: done ({pid})")
        except Exception as e:
            out.append(f"{label}: failed - {e}")
    return out


async def parse_command(text):
    default = {"targets": ["instagram", "fx"], "caption": text, "when": None, "drive": None}
    if not ANTHROPIC_KEY or not text.strip():
        return default
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    system = (
        "You turn a user's message into JSON for a social media posting bot. Return ONLY a JSON object with keys: "
        "targets (array using instagram, fx, deep; fx is the Facebook Page FX Pulse Bangla, deep is the Facebook Page "
        "Deep Realities; use [\"instagram\",\"fx\"] if none is named), "
        "caption (the caption text to publish, empty string if none), "
        "when (local time as YYYY-MM-DD HH:MM if the user wants it scheduled for later, otherwise null), "
        "drive (a Google Drive link or file id if present, otherwise null). "
        f"The current local time is {now}."
    )
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"},
                json={"model": MODEL, "max_tokens": 500, "system": system, "messages": [{"role": "user", "content": text}]},
            )
        t = r.json()["content"][0]["text"]
        j = json.loads(re.search(r"\{.*\}", t, re.S).group(0))
        targets = [x for x in j.get("targets", []) if x in ("instagram", "fx", "deep")] or default["targets"]
        return {"targets": targets, "caption": j.get("caption") or "", "when": j.get("when"), "drive": j.get("drive")}
    except Exception:
        log.exception("parse_command failed")
        return default


def drive_download(ref):
    import gdown

    m = re.search(r"/d/([\w-]+)|[?&]id=([\w-]+)", ref)
    fid = (m.group(1) or m.group(2)) if m else ref.strip()
    tmp = gdown.download(id=fid, output=DATA + "/dl/", quiet=True)
    if not tmp:
        raise RuntimeError("Could not download. Is the file shared as Anyone with the link?")
    ext = os.path.splitext(tmp)[1].lower()
    kind = "video" if ext in VIDEO_EXT else "image" if ext in IMAGE_EXT else None
    if not kind:
        raise RuntimeError(f"Unsupported file type {ext or '?'}. Use mp4, mov, jpg or png.")
    name = new_name(ext)
    os.replace(tmp, os.path.join(MEDIA, name))
    return name, kind


async def process(update, name, kind, plan):
    msg = update.message
    if not BASE_URL:
        await msg.reply_text("BASE_URL is not set, so I cannot make a public link.")
        return
    targets = plan["targets"]
    if plan["when"] and META_TOKEN:
        try:
            ts = datetime.strptime(plan["when"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp()
        except ValueError:
            ts = None
        if ts and ts > time.time():
            jobs = load_jobs()
            jobs.append({"ts": ts, "name": name, "kind": kind, "caption": plan["caption"], "targets": targets, "when": plan["when"]})
            save_jobs(jobs)
            await msg.reply_text(f"Scheduled for {plan['when']} -> {', '.join(targets)}")
            return
    await msg.reply_text("Working...")
    res = await publish(kind, f"{BASE_URL}/m/{name}", plan["caption"], targets)
    await msg.reply_text("\n".join(res))


async def on_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    try:
        if msg.photo:
            tgf, kind, ext = msg.photo[-1], "image", ".jpg"
        elif msg.video:
            tgf, kind, ext = msg.video, "video", ".mp4"
        else:
            d = msg.document
            ext = os.path.splitext(d.file_name or "")[1].lower()
            kind = "video" if ext in VIDEO_EXT else "image" if ext in IMAGE_EXT else None
            if not kind:
                await msg.reply_text("Send a photo, or an mp4/mov video.")
                return
            tgf = d
        name = new_name(ext)
        f = await tgf.get_file()
        await f.download_to_drive(os.path.join(MEDIA, name))
    except Exception as e:
        await msg.reply_text(f"Could not download the file ({e}). Telegram lets bots download up to 20 MB. For bigger videos send a Google Drive link.")
        return
    plan = await parse_command(msg.caption or "")
    await process(update, name, kind, plan)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    text = msg.text or ""
    plan = await parse_command(text)
    m = re.search(r"https://drive\.google\.com/\S+", text)
    ref = plan.get("drive") or (m.group(0) if m else None)
    if not ref:
        await msg.reply_text(HELP)
        return
    await msg.reply_text("Downloading from Drive...")
    try:
        name, kind = await asyncio.get_running_loop().run_in_executor(None, drive_download, ref)
    except Exception as e:
        await msg.reply_text(f"Drive download failed: {e}")
        return
    await process(update, name, kind, plan)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram user ID: {update.effective_user.id}")


async def cmd_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    jobs = load_jobs()
    if not jobs:
        await update.message.reply_text("No scheduled posts.")
        return
    await update.message.reply_text("\n".join(f"{j['when']} -> {', '.join(j['targets'])} ({j['kind']})" for j in jobs))


async def scheduler(application):
    while True:
        await asyncio.sleep(20)
        try:
            jobs = load_jobs()
            due = [j for j in jobs if j["ts"] <= time.time()]
            if not due:
                continue
            save_jobs([j for j in jobs if j not in due])
            for j in due:
                res = await publish(j["kind"], f"{BASE_URL}/m/{j['name']}", j["caption"], j["targets"])
                if OWNER:
                    await application.bot.send_message(OWNER, "Scheduled post:\n" + "\n".join(res))
        except Exception:
            log.exception("scheduler failed")


async def web_index(request):
    return web.Response(text="ok")


async def web_media(request):
    name = request.match_info["name"]
    path = os.path.join(MEDIA, name)
    if "/" in name or ".." in name or not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def main():
    site_app = web.Application()
    site_app.add_routes([web.get("/", web_index), web.get("/m/{name}", web_media)])
    runner = web.AppRunner(site_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", "10000"))).start()
    log.info("web server started")

    if not TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN is not set. Waiting for configuration.")
        await asyncio.Event().wait()

    application = Application.builder().token(TOKEN).build()
    owner_filter = filters.User(user_id=OWNER) if OWNER else filters.User(user_id=1)
    application.add_handler(CommandHandler("myid", cmd_myid))
    application.add_handler(CommandHandler(["start", "help"], cmd_help, filters=owner_filter))
    application.add_handler(CommandHandler("jobs", cmd_jobs, filters=owner_filter))
    application.add_handler(MessageHandler(owner_filter & (filters.PHOTO | filters.VIDEO | filters.Document.ALL), on_media))
    application.add_handler(MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, on_text))
    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    asyncio.create_task(scheduler(application))
    log.info("bot started (owner id %s)", OWNER)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
