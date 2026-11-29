import asyncio
import html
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
ZAPIER_URL = os.environ.get("ZAPIER_MCP_URL", "")
FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "1-2OeCBWP7Vb9ahu1mH6MV0Rh5lVnyG5n")
PAGES = {
    "fx": os.environ.get("FX_PAGE_ID", "1249537901572162"),
    "deep": os.environ.get("DEEP_PAGE_ID", "1352400457967654"),
}
LABEL = {"fx": "FX Pulse Bangla", "deep": "Deep Realities", "yt": "YouTube"}
APPNAME = {"FacebookV2CLIAPI": "Facebook Pages", "YouTubeV4CLIAPI": "YouTube"}
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "5.5"))))

DATA = "/tmp/botdata"
MEDIA = DATA + "/media"
JOBS = DATA + "/jobs.json"
VIDEO_EXT = {".mp4", ".mov"}
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
for d in (DATA, MEDIA):
    os.makedirs(d, exist_ok=True)

HELP = (
    "\u09ab\u09be\u0987\u09b2\u09c7\u09b0 \u09a8\u09be\u09ae \u0986\u09b0 \u09b8\u09ae\u09af\u09bc \u09b2\u09bf\u0996\u09c1\u09a8, \u09af\u09c7\u09ae\u09a8:\n"
    "mishti 12:30\n"
    "mishti 6pm\n"
    "mishti now\n"
    "mishti 18:00 kal   (\u0995\u09be\u09b2\u0995\u09c7\u09b0 \u099c\u09a8\u09cd\u09af)\n\n"
    "\u0995\u09cd\u09af\u09be\u09aa\u09b6\u09a8 \u09b8\u09b9: \u09b8\u09ae\u09af\u09bc\u09c7\u09b0 \u09aa\u09b0\u09c7 | \u09a6\u09bf\u09af\u09bc\u09c7 \u09b2\u09bf\u0996\u09c1\u09a8\n"
    "mishti 6pm | \u098f\u0996\u09be\u09a8\u09c7 \u0995\u09cd\u09af\u09be\u09aa\u09b6\u09a8 #hashtag\n\n"
    "\u09a1\u09bf\u09ab\u09b2\u09cd\u099f: FX Pulse Bangla + YouTube\n"
    "\u09b6\u09c1\u09a7\u09c1 \u098f\u0995\u099f\u09be\u09b0 \u099c\u09a8\u09cd\u09af \u09b2\u09bf\u0996\u09c1\u09a8: fx, yt, deep (\u09af\u09c7\u09ae\u09a8 mishti 12:30 yt)\n\n"
    "/list  - Drive-\u098f\u09b0 \u09ab\u09be\u0987\u09b2\u0997\u09c1\u09b2\u09cb\n"
    "/jobs  - \u09b8\u09ae\u09af\u09bc \u09a0\u09bf\u0995 \u0995\u09b0\u09be \u09aa\u09cb\u09b8\u09cd\u099f\n"
    "/cancel mishti  - \u09ac\u09be\u09a4\u09bf\u09b2"
)

TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", re.I)


def load_jobs():
    try:
        with open(JOBS) as f:
            return json.load(f)
    except Exception:
        return []


def save_jobs(jobs):
    with open(JOBS, "w") as f:
        json.dump(jobs, f)


def parse_when(tok, tomorrow):
    t = tok.lower()
    if t == "now":
        return 0.0
    m = TIME_RE.match(t)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    now = datetime.now(TZ)
    dt = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if tomorrow:
        dt = dt + timedelta(days=1)
    elif dt <= now:
        dt = dt + timedelta(days=1)
    return dt.timestamp()


async def drive_list():
    url = f"https://drive.google.com/embeddedfolderview?id={FOLDER_ID}&hl=en"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
    items = []
    for fid, title in re.findall(r'id="entry-([\w-]+)".*?class="flip-entry-title">([^<]*)<', r.text, re.S):
        items.append((fid, html.unescape(title).strip()))
    return items


def stem(n):
    return os.path.splitext(n)[0].lower()


def find_video(items, q):
    q = q.lower()
    ok = VIDEO_EXT | {""}
    vids = [(i, n) for i, n in items if os.path.splitext(n)[1].lower() in ok and stem(n).startswith(q)]
    exact = [v for v in vids if stem(v[1]) == q]
    return exact or vids


def find_caption(items, video_name, q):
    txts = [(i, n) for i, n in items if n.lower().endswith(".txt")]
    for i, n in txts:
        if stem(n) == stem(video_name):
            return i
    for i, n in txts:
        if stem(n).startswith(q.lower()):
            return i
    return None


async def fetch_text(fid):
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        r = await c.get(f"https://drive.google.com/uc?export=download&id={fid}")
    return r.content.decode("utf-8", "ignore").strip()


def parse_rpc(r):
    ct = r.headers.get("content-type", "")
    if "text/event-stream" in ct:
        for line in r.text.splitlines():
            if line.startswith("data:"):
                try:
                    j = json.loads(line[5:].strip())
                except Exception:
                    continue
                if isinstance(j, dict) and ("result" in j or "error" in j):
                    return j
        return {}
    return r.json() if r.text.strip() else {}


def rtext(msg):
    res = (msg or {}).get("result") or {}
    return " ".join(x.get("text", "") for x in res.get("content", []) if isinstance(x, dict))


async def zapier_call(tool, args, pre=None):
    if not ZAPIER_URL:
        raise RuntimeError("ZAPIER_MCP_URL is not set")
    hdr = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    dbg = ""
    async with httpx.AsyncClient(timeout=900) as c:

        async def rpc(payload, notify=False):
            r = await c.post(ZAPIER_URL, json=payload, headers=hdr)
            sid = r.headers.get("mcp-session-id")
            if sid:
                hdr["Mcp-Session-Id"] = sid
            if r.status_code >= 400:
                raise RuntimeError(f"Zapier HTTP {r.status_code}: {r.text[:200]}")
            return None if notify else parse_rpc(r)

        await rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "social-bot", "version": "1.0"}}})
        await rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, notify=True)
        await rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        for n, (ptool, pargs) in enumerate(pre or []):
            try:
                pm = await rpc({"jsonrpc": "2.0", "id": 10 + n, "method": "tools/call", "params": {"name": ptool, "arguments": pargs}})
                dbg += f" | {ptool}={rtext(pm)[:200]}"
            except Exception as e:
                dbg += f" | {ptool} failed: {e}"
        msg = await rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    if not msg:
        raise RuntimeError("empty answer from Zapier" + dbg)
    if "error" in msg:
        raise RuntimeError(json.dumps(msg["error"])[:300] + dbg)
    res = msg.get("result", {})
    text = rtext(msg)
    if res.get("isError") or '"error"' in text[:40]:
        raise RuntimeError((text[:300] or "Zapier error") + dbg)
    return text


async def post_job(job):
    url = f"https://drive.google.com/uc?export=download&id={job['file_id']}"
    caption = (job.get("caption") or "").strip()
    if not caption and job.get("caption_id"):
        try:
            caption = await fetch_text(job["caption_id"])
        except Exception:
            log.exception("caption fetch failed")
    title = (caption.splitlines()[0] if caption else "")[:95] or stem(job["name"])
    desc = caption or title
    out = []
    for t in job["targets"]:
        try:
            if t in ("fx", "deep"):
                args = {"selected_api": "FacebookV2CLIAPI", "action": "page_video", "tool_name": "facebook_pages_create_page_video", "params": {"page": PAGES[t], "source": url, "description": desc, "title": title}}
            else:
                args = {"selected_api": "YouTubeV4CLIAPI", "action": "upload_video", "tool_name": "youtube_upload_video", "params": {"video": url, "title": title, "description": desc, "privacy_status": "public", "made_for_kids": False, "notify_subscribers": False}}
            sel = args["selected_api"]
            pre = [
                ("enable_zapier_action", {"selected_api": sel, "app_display_name": APPNAME[sel]}),
                ("inspect_zapier_actions", {"selected_api": sel}),
            ]
            txt = await zapier_call("execute_zapier_write_action", args, pre)
            out.append(f"{LABEL[t]}: OK {txt[:150]}")
        except Exception as e:
            out.append(f"{LABEL[t]}: FAILED {e}")
    return out


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    head, _, cap = (msg.text or "").partition("|")
    cap = cap.strip()
    parts = head.split()
    if len(parts) < 2:
        await msg.reply_text(HELP)
        return
    q = parts[0]
    tomorrow = any(p.lower() in ("kal", "tomorrow") for p in parts[1:])
    targets = [p.lower() for p in parts[1:] if p.lower() in ("fx", "yt", "deep")] or ["fx", "yt"]
    ts = None
    for p in parts[1:]:
        ts = parse_when(p, tomorrow)
        if ts is not None:
            break
    if ts is None:
        await msg.reply_text(HELP)
        return
    try:
        items = await drive_list()
    except Exception as e:
        await msg.reply_text(f"Drive \u09a5\u09c7\u0995\u09c7 \u09a4\u09be\u09b2\u09bf\u0995\u09be \u0986\u09a8\u09a4\u09c7 \u09aa\u09be\u09b0\u09bf\u09a8\u09bf: {e}")
        return
    if not items:
        await msg.reply_text("Drive \u09ab\u09cb\u09b2\u09cd\u09a1\u09be\u09b0\u09c7 \u0995\u09bf\u099b\u09c1 \u09aa\u09be\u0987\u09a8\u09bf\u0964 \u09ab\u09cb\u09b2\u09cd\u09a1\u09be\u09b0 Anyone with the link \u0995\u09b0\u09be \u0986\u099b\u09c7 \u0995\u09bf?")
        return
    vids = find_video(items, q)
    if not vids:
        names = ", ".join(n for _, n in items)
        await msg.reply_text(f"'{q}' \u09a8\u09be\u09ae\u09c7\u09b0 \u09ad\u09bf\u09a1\u09bf\u0993 \u09aa\u09be\u0987\u09a8\u09bf\u0964 \u09ab\u09cb\u09b2\u09cd\u09a1\u09be\u09b0\u09c7 \u0986\u099b\u09c7: {names}")
        return
    if len(vids) > 1:
        await msg.reply_text("\u098f\u0995\u09be\u09a7\u09bf\u0995 \u09ae\u09bf\u09b2\u09c7\u099b\u09c7, \u09aa\u09c1\u09b0\u09cb \u09a8\u09be\u09ae \u09b2\u09bf\u0996\u09c1\u09a8: " + ", ".join(n for _, n in vids))
        return
    fid, fname = vids[0]
    job = {"ts": ts, "file_id": fid, "name": fname, "caption": cap, "caption_id": find_caption(items, fname, q), "targets": targets, "when": "now" if ts == 0.0 else datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")}
    if cap:
        cap_note = "\u0995\u09cd\u09af\u09be\u09aa\u09b6\u09a8 \u09a6\u09c7\u0993\u09af\u09bc\u09be \u09b9\u09af\u09bc\u09c7\u099b\u09c7"
    elif job["caption_id"]:
        cap_note = "\u0995\u09cd\u09af\u09be\u09aa\u09b6\u09a8 \u09ab\u09be\u0987\u09b2 \u0986\u099b\u09c7"
    else:
        cap_note = "\u0995\u09cd\u09af\u09be\u09aa\u09b6\u09a8 \u09a8\u09c7\u0987, \u09ab\u09be\u0987\u09b2\u09c7\u09b0 \u09a8\u09be\u09ae \u09ac\u09b8\u09ac\u09c7"
    where = ", ".join(LABEL[t] for t in targets)
    if ts == 0.0:
        await msg.reply_text(f"\u098f\u0996\u09a8\u0987 \u09aa\u09cb\u09b8\u09cd\u099f \u0995\u09b0\u099b\u09bf: {fname} -> {where} ({cap_note})")
        res = await post_job(job)
        await msg.reply_text("\n".join(res)[:3900])
        return
    jobs = load_jobs()
    jobs.append(job)
    save_jobs(jobs)
    await msg.reply_text(f"\u09a0\u09bf\u0995 \u0986\u099b\u09c7 \u2705 {fname} -> {where}\n\u09b8\u09ae\u09af\u09bc: {job['when']}\n({cap_note})")


async def on_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    try:
        if msg.photo:
            tgf, ext = msg.photo[-1], ".jpg"
        elif msg.video:
            tgf, ext = msg.video, ".mp4"
        else:
            tgf = msg.document
            ext = os.path.splitext(tgf.file_name or "")[1].lower()
            if ext not in VIDEO_EXT | IMAGE_EXT:
                await msg.reply_text("Send a photo, or an mp4/mov video.")
                return
        name = secrets.token_urlsafe(10) + ext
        f = await tgf.get_file()
        await f.download_to_drive(os.path.join(MEDIA, name))
    except Exception as e:
        await msg.reply_text(f"Could not download the file ({e}). Telegram allows up to 20 MB.")
        return
    await msg.reply_text(f"Public link:\n{BASE_URL}/m/{name}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram user ID: {update.effective_user.id}")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        items = await drive_list()
    except Exception as e:
        await update.message.reply_text(f"Drive error: {e}")
        return
    await update.message.reply_text("\n".join(n for _, n in items) if items else "Drive \u09ab\u09cb\u09b2\u09cd\u09a1\u09be\u09b0 \u09ab\u09be\u0981\u0995\u09be")


async def cmd_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    jobs = load_jobs()
    if not jobs:
        await update.message.reply_text("\u0995\u09cb\u09a8\u09cb \u09b8\u09ae\u09af\u09bc \u09a0\u09bf\u0995 \u0995\u09b0\u09be \u09aa\u09cb\u09b8\u09cd\u099f \u09a8\u09c7\u0987\u0964")
        return
    await update.message.reply_text("\n".join(f"{j['when']}  {j['name']} -> {', '.join(LABEL[t] for t in j['targets'])}" for j in jobs))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = (context.args[0] if context.args else "").lower()
    jobs = load_jobs()
    keep = [j for j in jobs if not (q and stem(j["name"]).startswith(q))]
    save_jobs(keep)
    await update.message.reply_text(f"\u09ac\u09be\u09a4\u09bf\u09b2 \u0995\u09b0\u09be \u09b9\u09b2\u09cb: {len(jobs) - len(keep)}\u099f\u09be")


async def cmd_zapier(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        pre = [
            ("enable_zapier_action", {"selected_api": "FacebookV2CLIAPI", "app_display_name": "Facebook Pages"}),
            ("inspect_zapier_actions", {"selected_api": "FacebookV2CLIAPI"}),
        ]
        await zapier_call("list_zapier_connections", {"selected_api": "FacebookV2CLIAPI"}, pre)
        await update.message.reply_text("zapier ok")
    except Exception as e:
        await update.message.reply_text(f"zapier check: {e}"[:3500])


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
                res = await post_job(j)
                if OWNER:
                    await application.bot.send_message(OWNER, (f"{j['name']} ({j['when']}):\n" + "\n".join(res))[:3900])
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
    of = filters.User(user_id=OWNER) if OWNER else filters.User(user_id=1)
    application.add_handler(CommandHandler("myid", cmd_myid))
    application.add_handler(CommandHandler(["start", "help"], cmd_help, filters=of))
    application.add_handler(CommandHandler("list", cmd_list, filters=of))
    application.add_handler(CommandHandler("jobs", cmd_jobs, filters=of))
    application.add_handler(CommandHandler("cancel", cmd_cancel, filters=of))
    application.add_handler(CommandHandler("zapier", cmd_zapier, filters=of))
    application.add_handler(MessageHandler(of & (filters.PHOTO | filters.VIDEO | filters.Document.ALL), on_media))
    application.add_handler(MessageHandler(of & filters.TEXT & ~filters.COMMAND, on_text))
    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    asyncio.create_task(scheduler(application))
    log.info("bot started (owner id %s)", OWNER)
    if OWNER:
        try:
            await application.bot.send_message(OWNER, "\u09ac\u099f \u099a\u09be\u09b2\u09c1 \u09b9\u09af\u09bc\u09c7\u099b\u09c7 \u2705 /start \u09b2\u09bf\u0996\u09b2\u09c7 \u09a8\u09bf\u09af\u09bc\u09ae \u09a6\u09c7\u0996\u09be\u09ac\u09c7\u0964")
        except Exception:
            log.exception("startup message failed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
