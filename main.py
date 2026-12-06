import sys
import os
import glob

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

# Ensure .local prefix site-packages is in sys.path for container runners
for _sp in [
    os.path.abspath(".local/lib/python3.11/site-packages"),
    os.path.expanduser("/home/container/.local/lib/python3.11/site-packages"),
] + glob.glob("/home/container/.local/lib/python*/site-packages") + glob.glob(".local/lib/python*/site-packages"):
    if os.path.exists(_sp) and _sp not in sys.path:
        sys.path.insert(0, _sp)

import dns_accelerator
from dotenv import load_dotenv
load_dotenv()

import threading
import time
import urllib.request
import logging
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import urllib.parse
import json
import re
import queue
import asyncio
import httpx
import pymongo
import certifi
import gc

_SHARED_MONGO_CLIENT = None
_SHARED_MONGO_DB = None

def get_shared_mongo_db():
    global _SHARED_MONGO_CLIENT, _SHARED_MONGO_DB
    if _SHARED_MONGO_DB is None:
        mongo_url = os.environ.get("MONGO_URL")
        db_name = os.environ.get("DB_NAME", "bot_7933086359")
        if mongo_url:
            _SHARED_MONGO_CLIENT = pymongo.MongoClient(
                mongo_url,
                tlsCAFile=certifi.where(),
                maxPoolSize=10,
                minPoolSize=1,
                maxIdleTimeMS=45000,
                serverSelectionTimeoutMS=3000,
            )
            _SHARED_MONGO_DB = _SHARED_MONGO_CLIENT[db_name]
    return _SHARED_MONGO_DB

LOG_BUFFER = deque(maxlen=1000)

class BufferHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            msg = re.sub(r'bot\d+:[A-Za-z0-9_-]+', 'bot[REDACTED]', msg)
            msg = re.sub(r'mongodb(?:\+srv)?://[^@]+@', 'mongodb://[REDACTED]@', msg)
            LOG_BUFFER.append(msg)
        except Exception:
            pass

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
buf_handler = BufferHandler()
fmt = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
buf_handler.setFormatter(fmt)
root_logger.addHandler(buf_handler)

from logging.handlers import RotatingFileHandler
file_handler = RotatingFileHandler("bot_run.log", maxBytes=2 * 1024 * 1024, backupCount=1, encoding="utf-8")
file_handler.setFormatter(fmt)
root_logger.addHandler(file_handler)

stream_handler = logging.StreamHandler(sys.stdout)
stream_handler.setFormatter(fmt)
root_logger.addHandler(stream_handler)

import bot
import tiktok_service as tk

# Load landing page HTML template
LANDING_HTML_PATH = os.path.join(os.path.dirname(__file__), "landing_page.html")
try:
    with open(LANDING_HTML_PATH, "r", encoding="utf-8") as f:
        LANDING_PAGE_HTML = f.read().encode("utf-8")
except Exception as e:
    root_logger.error("Failed to read landing_page.html: %s", e)
    LANDING_PAGE_HTML = b"<h1>TokSpy Telegram Bot</h1>"

VISIT_QUEUE = queue.Queue()

def visitor_flush_worker():
    """Worker thread that flushes visitor analytics to MongoDB periodically without blocking HTTP requests."""
    last_gc = time.time()
    while True:
        try:
            db_shared = get_shared_mongo_db()
            if db_shared is None:
                time.sleep(2)
                continue
            col = db_shared["web_stats"]

            items = []
            try:
                item = VISIT_QUEUE.get(timeout=2)
                items.append(item)
                while not VISIT_QUEUE.empty() and len(items) < 1000:
                    items.append(VISIT_QUEUE.get_nowait())
            except queue.Empty:
                pass

            if items:
                total_inc = 0
                clicks_inc = 0
                sources = {}
                for it in items:
                    if it.get("click"):
                        clicks_inc += 1
                    else:
                        total_inc += 1
                        ref = it.get("ref", "direct")
                        sources[ref] = sources.get(ref, 0) + 1

                update_dict = {}
                if total_inc > 0:
                    update_dict["total_visits"] = total_inc
                if clicks_inc > 0:
                    update_dict["bot_clicks"] = clicks_inc
                for s, cnt in sources.items():
                    safe_key = re.sub(r'[\.\$]', '_', s)[:50]
                    update_dict[f"sources.{safe_key}"] = cnt

                if update_dict:
                    col.update_one(
                        {"_id": "global"},
                        {
                            "$inc": update_dict,
                            "$set": {"last_visit": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
                        },
                        upsert=True
                    )
            # Periodic garbage collection every 5 minutes to keep RAM usage minimal
            if time.time() - last_gc > 300:
                gc.collect()
                last_gc = time.time()
        except Exception as e:
            root_logger.warning("visitor_flush_worker error: %s", e)
            time.sleep(2)


class HealthHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, obj: dict):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()
        self.close_connection = True

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/click":
            qs = urllib.parse.parse_qs(parsed.query)
            ref = qs.get("ref", ["direct"])[0]
            VISIT_QUEUE.put({"ref": ref, "click": True})
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path.startswith("/tg/webhook/"):
            bot_id = parsed.path[len("/tg/webhook/"):].strip("/")
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            expected_secret = bot.get_webhook_secret()
            provided_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not expected_secret or not hmac.compare_digest(provided_secret, expected_secret):
                if 0 < content_len <= 65536:
                    try:
                        self.rfile.read(content_len)
                    except Exception:
                        pass
                return self._send_json(403, {"ok": False, "error": "forbidden"})
            if content_len <= 0 or content_len > 2 * 1024 * 1024:
                return self._send_json(413 if content_len > 2 * 1024 * 1024 else 400, {"ok": False, "error": "invalid_body_size"})
            raw_body = self.rfile.read(content_len)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except Exception:
                return self._send_json(400, {"ok": False, "error": "invalid_json"})
            if not isinstance(payload, dict):
                return self._send_json(400, {"ok": False, "error": "invalid_payload"})
            status = bot.dispatch_webhook_update(bot_id, payload)
            if status == "not_found":
                return self._send_json(404, {"ok": False, "error": "unknown_bot"})
            return self._send_json(200, {"ok": True, "status": status})
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        try:
            self._handle_get()
        except Exception as e:
            root_logger.exception("HealthHandler do_GET error: %s", e)
            try:
                err_payload = json.dumps({"ok": False, "error": str(e)}, default=str).encode("utf-8")
                self.send_response(500)
                self.send_header('Content-type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(err_payload)))
                self.end_headers()
                self.wfile.write(err_payload)
            except Exception:
                pass

    def _handle_get(self):
        parsed = urllib.parse.urlparse(self.path)

        qs = urllib.parse.parse_qs(parsed.query)
        admin_key = os.environ.get("ADMIN_KEY") or os.environ.get("ADMIN_PASSWORD", "")
        provided_key = qs.get("key", [None])[0] or self.headers.get("X-Admin-Key")
        is_auth = bool(admin_key and provided_key == admin_key)

        if parsed.path in (
            "/logs",
            "/wisp_renew",
            "/factory/stats",
            "/debug_universal",
            "/debug_profile",
            "/debug_stories",
            "/debug_dl",
            "/stats",
            "/api/stats",
        ):
            if not is_auth:
                self.send_response(403)
                self.send_header('Content-type', 'text/plain; charset=utf-8')
                self.end_headers()
                self.wfile.write(b"403 Forbidden: Access Denied.")
                return

        if parsed.path == "/click":
            ref = qs.get("ref", ["direct"])[0]
            VISIT_QUEUE.put({"ref": ref, "click": True})
            self.send_response(204)
            self.end_headers()
            return

        if parsed.path == "/logs":
            logs_text = "\n".join(LOG_BUFFER)
            payload = logs_text.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/wisp_renew":
            cookie = os.environ.get("WISP_COOKIE", "")
            if not cookie:
                self.send_response(400)
                self.send_header('Content-type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'{"error": "WISP_COOKIE not configured"}')
                return
            out = {}
            try:
                req = urllib.request.Request(
                    "https://wispbyte.com/client/api/server/start-captcha/rewarded",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"connect.sid={cookie}",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                        "Referer": "https://wispbyte.com/client/dashboard",
                        "Origin": "https://wispbyte.com",
                    },
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    out = {"status": resp.status, "body": json.loads(resp.read().decode('utf-8', errors='ignore'))}
            except Exception as e:
                out = {"error": str(e)}
            payload = json.dumps(out).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path in ("/api/stats", "/stats"):
            try:
                db_shared = get_shared_mongo_db()
                doc = (db_shared["web_stats"].find_one({"_id": "global"}) if db_shared is not None else {}) or {}
                doc["_id"] = str(doc.get("_id"))
                res = {"ok": True, "stats": doc}
            except Exception as e:
                res = {"ok": False, "error": str(e)}
            payload = json.dumps(res, ensure_ascii=False, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/debug_universal":
            qs = urllib.parse.parse_qs(parsed.query)
            t_url = qs.get("url", ["https://www.tiktok.com/@achievrich_/photo/7576393049769528598"])[0]
            from curl_cffi.requests import AsyncSession
            async def run_uni():
                try:
                    headers = {
                        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    }
                    async with AsyncSession(impersonate="safari15_5") as s:
                        r = await s.get(t_url, headers=headers, timeout=10)
                        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
                        if not m:
                            return {"found": False, "len": len(r.text)}
                        raw = json.loads(m.group(1))
                        scope = raw.get("__DEFAULT_SCOPE__", {})
                        # find all video-detail or post objects in scope
                        v_detail = scope.get("webapp.video-detail") or scope.get("webapp.user-detail") or {}
                        item_info = v_detail.get("itemInfo", {})
                        item_struct = item_info.get("itemStruct", {})
                        # recursively search for playCount or diggCount
                        def find_counts(d, depth=0):
                            res = {}
                            if depth > 5 or not isinstance(d, dict):
                                return res
                            for k, v in d.items():
                                if k in ("playCount", "diggCount", "commentCount", "shareCount", "collectCount", "stats", "statsV2"):
                                    res[k] = v
                                elif isinstance(v, dict):
                                    sub = find_counts(v, depth+1)
                                    if sub:
                                        res[k] = sub
                            return res
                        return {
                            "found": True,
                            "scope_keys": list(scope.keys()),
                            "stats": item_struct.get("stats"),
                            "recursive_counts": find_counts(scope)
                        }
                except Exception as e:
                    return {"err": str(e)}
            res = asyncio.run(run_uni())
            payload = json.dumps(res, ensure_ascii=False, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/debug_profile":
            qs = urllib.parse.parse_qs(parsed.query)
            u = qs.get("u", ["wirtschaftsfakten"])[0]
            async def run_prof():
                try:
                    p = await tk.fetch_profile(u)
                    return {"ok": bool(p), "profile": p}
                except Exception as e:
                    import traceback
                    return {"ok": False, "error": str(e), "trace": traceback.format_exc()}
            res = asyncio.run(run_prof())
            payload = json.dumps(res, ensure_ascii=True, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/debug_stories":
            qs = urllib.parse.parse_qs(parsed.query)
            u = qs.get("u", ["tiktok"])[0]
            async def run_sto():
                try:
                    s = await tk.fetch_stories(u)
                    return {"ok": True, "count": len(s), "stories": s}
                except Exception as e:
                    import traceback
                    return {"ok": False, "error": str(e), "trace": traceback.format_exc()}
            res = asyncio.run(run_sto())
            payload = json.dumps(res, ensure_ascii=True, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/debug_dl":
            qs = urllib.parse.parse_qs(parsed.query)
            url = qs.get("url", ["https://vm.tiktok.com/ZN86HLRrs/"])[0]
            
            async def run_dbg():
                dbg_res = {}
                try:
                    data = await tk.download_video(url)
                    dbg_res["tk_download"] = bool(data)
                    if data:
                        return {
                            "ok": True,
                            "id": data.get("id"),
                            "views": data.get("play_count"),
                            "likes": data.get("digg_count"),
                            "comments": data.get("comment_count"),
                            "saves": data.get("collect_count"),
                            "shares": data.get("share_count"),
                            "create_time": data.get("create_time"),
                            "author": data.get("author"),
                            "images_count": len(data.get("images") or []),
                            "has_video_path": bool(data.get("video_path")),
                            "has_play": bool(data.get("play")),
                        }
                except Exception as e:
                    dbg_res["tk_download_err"] = str(e)

                # Test httpx to tikwm
                try:
                    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
                        r = await cx.post("https://www.tikwm.com/api/", data={"url": url, "hd": "1"}, headers={"User-Agent": "Mozilla/5.0"})
                        dbg_res["tikwm_httpx_status"] = r.status_code
                        dbg_res["tikwm_httpx_code"] = r.json().get("code") if r.status_code == 200 else r.text[:150]
                except Exception as e:
                    dbg_res["tikwm_httpx_err"] = str(e)

                # Test tikvideo.app
                try:
                    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
                        r = await cx.post("https://tikvideo.app/api/ajaxSearch", data={"q": url, "lang": "en"}, headers={"User-Agent": "Mozilla/5.0"})
                        dbg_res["tikvideo_status"] = r.status_code
                        dbg_res["tikvideo_has_dl"] = "tik-button-dl" in r.text or "snapcdn.app" in r.text
                except Exception as e:
                    dbg_res["tikvideo_err"] = str(e)

                # Test non-www tikwm
                try:
                    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
                        r = await cx.post("https://tikwm.com/api/", data={"url": url, "hd": "1"}, headers={"User-Agent": "Mozilla/5.0"})
                        dbg_res["tikwm_nowww_status"] = r.status_code
                except Exception as e:
                    dbg_res["tikwm_nowww_err"] = str(e)

                return {"ok": False, "diagnostics": dbg_res}

            try:
                res = asyncio.run(run_dbg())
                payload = json.dumps(res, ensure_ascii=True, default=str).encode('utf-8')
            except Exception as e:
                import traceback
                payload = json.dumps({"ok": False, "err": str(e), "trace": traceback.format_exc()}).encode('utf-8')

            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path == "/factory/stats":
            try:
                from factory.database_manager import sync_get_all_bots
                from factory.monitoring import get_server_metrics
                bots = sync_get_all_bots()
                for b in bots:
                    b["_id"] = str(b.get("_id"))
                    b.pop("encrypted_token", None)
                metrics = get_server_metrics()
                payload = json.dumps({"ok": True, "bots_count": len(bots), "metrics": metrics, "bots": bots}, default=str).encode("utf-8")
            except Exception as e:
                payload = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path in ("/favicon.ico", "/robots.txt", "/apple-touch-icon.png", "/healthz", "/health"):
            self.send_response(204)
            self.end_headers()
            return

        # Track visitor unless internal monitor/keepalive/crawler
        ua = self.headers.get("User-Agent", "")
        if "TokSpyKeepAlive" not in ua and "Render" not in ua and "bot" not in ua.lower() and "crawler" not in ua.lower():
            qs = urllib.parse.parse_qs(parsed.query)
            ref = qs.get("ref", ["direct"])[0]
            VISIT_QUEUE.put({"ref": ref, "click": False})

        # Serve landing page for / and any other route
        self.send_response(200)
        self.send_header('Content-type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(LANDING_PAGE_HTML)))
        self.end_headers()
        self.wfile.write(LANDING_PAGE_HTML)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header('Content-type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(LANDING_PAGE_HTML)))
        self.end_headers()

    def log_message(self, format, *args):
        root_logger.info("HTTP %s - " + format, self.address_string(), *args)

def run_http_server():
    port = int(os.environ.get("PORT", "11648"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

def keep_alive():
    """Ping both public Render URL and local HTTP health check every 180s to prevent spin-down."""
    port = int(os.environ.get("PORT", "11648"))
    local_url = f"http://127.0.0.1:{port}/health"
    ext_url = os.environ.get("RENDER_EXTERNAL_URL") or "https://tokspy-bot-server-bi29.onrender.com"
    health_url = ext_url.rstrip("/") + "/health"

    time.sleep(15)
    root_logger.info("KeepAlive active. Targeting public URL %s every 180s to prevent spin-down.", health_url)
    import ssl
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    while True:
        # 1. External HTTPS Ping -> Hits Render load balancer, resetting the 15-minute idle counter
        try:
            req_ext = urllib.request.Request(
                health_url,
                headers={"User-Agent": "TokSpyExternalKeepAlive/2.0"}
            )
            with urllib.request.urlopen(req_ext, timeout=20, context=ssl_ctx) as resp:
                pass
        except Exception as e:
            root_logger.warning("External KeepAlive ping notice: %s", e)

        # 2. Local loopback ping -> Keeps internal event loop alive
        try:
            req_loc = urllib.request.Request(
                local_url,
                headers={"User-Agent": "TokSpyInternalKeepAlive/1.0"}
            )
            with urllib.request.urlopen(req_loc, timeout=10) as resp:
                pass
        except Exception as e:
            root_logger.warning("Local KeepAlive ping notice: %s", e)

        time.sleep(180)  # Ping every 3 minutes (well below Render's 15m limit)

def wisp_auto_renew():
    """Keep free WispByte server renewed continuously every 60 minutes."""
    wisp_cookie = os.environ.get("WISP_COOKIE")
    if not wisp_cookie:
        root_logger.warning("wisp_auto_renew: WISP_COOKIE not set, auto-renew disabled.")
        return
    root_logger.info("wisp_auto_renew worker active. First renewal now...")
    while True:
        try:
            req = urllib.request.Request(
                "https://wispbyte.com/client/api/server/start-captcha/rewarded",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"connect.sid={wisp_cookie}",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": "https://wispbyte.com/client/dashboard",
                    "Origin": "https://wispbyte.com",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read().decode('utf-8', errors='ignore')
                root_logger.info("WispByte auto-renew heartbeat: %s - %s", resp.status, data[:100])
        except Exception as e:
            root_logger.warning("WispByte auto-renew notice: %s", e)
        time.sleep(3600)

def watchdog_worker():
    """Background thread running periodic watchdog health checks for child bots."""
    time.sleep(15)
    root_logger.info("Watchdog worker active (interval 30s)...")
    while True:
        try:
            from factory.runtime_manager import watchdog_cycle
            recovered = watchdog_cycle()
            if recovered:
                root_logger.info("Watchdog auto-recovered child bot(s): %s", recovered)
        except Exception as e:
            root_logger.warning("Watchdog worker cycle notice: %s", e)
        time.sleep(30)


def run_factory_supervised():
    """Supervisor thread to auto-restore child bots and run the Factory Bot."""
    from factory.runtime_manager import restore_active_instances
    from factory.config import FACTORY_BOT_TOKEN
    import factory.factory_bot as fb

    # 1. Auto-restore any registered active bot instances on server boot
    try:
        restored = restore_active_instances()
        root_logger.info("Server startup: Auto-restored %s child bot instance(s).", restored)
    except Exception as e:
        root_logger.error("Error during restore_active_instances: %s", e)

    # 2. Run the Factory Bot loop
    if not FACTORY_BOT_TOKEN:
        root_logger.critical("No FACTORY_BOT_TOKEN or BOT_TOKEN configured! Falling back to master bot.")
        run_bot_supervised()
        return

    # Clear webhook if needed
    try:
        from factory.token_manager import clear_bot_webhook
        asyncio.run(clear_bot_webhook(FACTORY_BOT_TOKEN))
    except Exception as e:
        root_logger.warning("Could not clear factory webhook: %s", e)

    while True:
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            root_logger.info("Starting Telegram Bot Factory (PID %s)...", os.getpid())
            from telegram import Update
            app = fb.create_factory_application(FACTORY_BOT_TOKEN)
            app.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                timeout=20,
                poll_interval=1.0,
                bootstrap_retries=-1,
                stop_signals=None,
                close_loop=False
            )
        except KeyboardInterrupt:
            root_logger.info("Factory bot stopped by user.")
            break
        except SystemExit as e:
            root_logger.warning("Factory bot received SystemExit (%s). Auto-restarting in 10s...", e)
            time.sleep(10)
        except Exception as e:
            root_logger.critical("Factory bot crashed: %s. Auto-recovering in 10s...", e, exc_info=True)
            time.sleep(10)
        except BaseException as e:
            root_logger.critical("Factory bot unhandled base exception: %s. Auto-recovering in 10s...", e, exc_info=True)
            time.sleep(10)


def cleanup_on_exit():
    try:
        from factory.runtime_manager import stop_all_instances
        root_logger.info("Shutdown signal received: terminating all child instances...")
        stop_all_instances()
    except Exception:
        pass


import atexit


def run_bot_supervised():
    """Supervisor thread to auto-restart the bot immediately if it ever crashes, while managing child instances."""
    try:
        from factory.runtime_manager import restore_active_instances
        restored = restore_active_instances()
        root_logger.info("Server startup: Auto-restored %s child bot instance(s).", restored)
    except Exception as e:
        root_logger.error("Error during restore_active_instances: %s", e)

    while True:
        try:
            root_logger.info("Starting bot application (supervised)...")
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            bot.main()
        except KeyboardInterrupt:
            root_logger.info("Bot stopped intentionally by user.")
            break
        except SystemExit as e:
            root_logger.warning("Bot received SystemExit (%s). Auto-restarting in 3 seconds...", e)
            time.sleep(3)
        except Exception as e:
            root_logger.critical("Bot process crashed: %s. Auto-recovering in 3 seconds...", e, exc_info=True)
            time.sleep(3)
        except BaseException as e:
            root_logger.critical("Bot unhandled base exception: %s. Auto-recovering in 3 seconds...", e, exc_info=True)
            time.sleep(3)


if __name__ == "__main__":
    atexit.register(cleanup_on_exit)
    t_flush = threading.Thread(target=visitor_flush_worker, daemon=True)
    t_flush.start()

    t_http = threading.Thread(target=run_http_server, daemon=True)
    t_http.start()

    t_ping = threading.Thread(target=keep_alive, daemon=True)
    t_ping.start()

    t_renew = threading.Thread(target=wisp_auto_renew, daemon=True)
    t_renew.start()

    t_watchdog = threading.Thread(target=watchdog_worker, daemon=True)
    t_watchdog.start()

    if os.environ.get("FACTORY_MODE", "false").lower() == "standalone":
        run_factory_supervised()
    else:
        run_bot_supervised()
