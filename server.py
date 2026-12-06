from fastapi import FastAPI, APIRouter, HTTPException, Depends, Header, Query
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict
from typing import List, Optional
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Safe MongoDB connection (do not crash on import if missing)
mongo_url = os.environ.get('MONGO_URL', '')
db_name = os.environ.get('DB_NAME', 'tokspy_db')
if mongo_url:
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]
else:
    client = None
    db = None

# Create the main app without a prefix
app = FastAPI(title="TokSpy Bot API")

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")


# Define Models
class StatusCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")  # Ignore MongoDB's _id field
    
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    client_name: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class StatusCheckCreate(BaseModel):
    client_name: str


@api_router.get("/")
async def root():
    return {"message": "TokSpy API Service Online"}


@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    if db is None:
        raise HTTPException(status_code=503, detail="Database connection not configured")
    status_dict = input.model_dump()
    status_obj = StatusCheck(**status_dict)
    
    doc = status_obj.model_dump()
    doc['timestamp'] = doc['timestamp'].isoformat()
    
    _ = await db.status_checks.insert_one(doc)
    return status_obj


@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    if db is None:
        raise HTTPException(status_code=503, detail="Database connection not configured")
    status_checks = await db.status_checks.find({}, {"_id": 0}).to_list(1000)
    
    for check in status_checks:
        if isinstance(check['timestamp'], str):
            check['timestamp'] = datetime.fromisoformat(check['timestamp'])
    
    return status_checks


# Include public api router
app.include_router(api_router)


# --- Authentication Dependency for Debug Endpoints ---
ADMIN_KEY = os.environ.get("ADMIN_KEY") or os.environ.get("ADMIN_PASSWORD", "")

def verify_admin_key(
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    key: Optional[str] = Query(None, alias="key")
):
    provided = x_admin_key or key
    if not ADMIN_KEY or not provided or provided != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing admin key")
    return True


# --- Debug endpoints for QA of the TikTok bot service layer (Protected) ---
debug_router = APIRouter(prefix="/api/debug", dependencies=[Depends(verify_admin_key)])
import tiktok_service as tk
import formatting as F


def _akey(url):
    if not url:
        return ""
    seg = urlparse(url).path.rstrip("/").split("/")[-1]
    return seg.split("~")[0].split(".")[0] or seg


@debug_router.get("/profile/{username}")
async def dbg_profile(username: str):
    import time
    t0 = time.time()
    p = await tk.fetch_profile(username)
    took = round(time.time() - t0, 2)
    if not p:
        return {"ok": False, "took_sec": took}
    return {
        "ok": True,
        "took_sec": took,
        "uniqueId": p["uniqueId"],
        "nickname": p["nickname"],
        "followerCount": p["followerCount"],
        "videoCount": p["videoCount"],
        "avatar_key": _akey(p.get("avatar")),
        "storyStatus": p.get("storyStatus"),
        "card_len": len(F.profile_card(p)),
    }


@debug_router.get("/avatar-stable/{username}")
async def dbg_avatar_stable(username: str):
    """Fetch twice and confirm avatar_key is identical (false-change bug fix)."""
    p1 = await tk.fetch_profile(username)
    p2 = await tk.fetch_profile(username)
    if not p1 or not p2:
        return {"ok": False}
    k1, k2 = _akey(p1.get("avatar")), _akey(p2.get("avatar"))
    return {"ok": True, "stable": k1 == k2, "key1": k1, "key2": k2}


@debug_router.get("/posts/{username}")
async def dbg_posts(username: str):
    """Runs the posts fetch in a clean subprocess, falling back to direct service call."""
    import asyncio as _a
    import json as _j
    import re
    if not re.match(r"^[\w.\-]{1,30}$", username):
        return {"ok": False, "error": "bad username"}

    cli_path = ROOT_DIR / "posts_cli.py"
    if cli_path.exists():
        try:
            import sys as _sys
            proc = await _a.create_subprocess_exec(
                _sys.executable, str(cli_path), username,
                cwd=str(ROOT_DIR), stdout=_a.subprocess.PIPE, stderr=_a.subprocess.PIPE,
            )
            out, _ = await _a.wait_for(proc.communicate(), timeout=30)
            line = out.decode().strip().splitlines()[-1] if out else "{}"
            parsed = _j.loads(line)
            if parsed.get("ok"):
                return parsed
        except Exception:
            pass

    # Direct in-process fallback
    try:
        posts = await tk.fetch_posts(username, count=6)
        if posts is None:
            return {"ok": False, "posts": []}
        return {"ok": True, "count": len(posts), "posts": posts}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@debug_router.get("/stories/{username}")
async def dbg_stories(username: str):
    s = await tk.fetch_stories(username)
    return {"ok": True, "count": len(s), "has_story": bool(s)}


@debug_router.get("/download")
async def dbg_download(url: str):
    # Strict TikTok domain validation (SSRF Protection)
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    allowed_domains = {
        "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
        "m.tiktok.com", "v.douyin.com", "douyin.com"
    }
    if not any(hostname == d or hostname.endswith("." + d) for d in allowed_domains):
        raise HTTPException(
            status_code=400,
            detail="Invalid URL: Only TikTok domains (tiktok.com, vm.tiktok.com, vt.tiktok.com) are permitted"
        )

    import time
    t0 = time.time()
    res = await tk.download_video(url)
    took = round(time.time() - t0, 2)
    if not res:
        return {"ok": False, "took_sec": took}
    return {
        "ok": True,
        "took_sec": took,
        "id": res.get("id"),
        "type": res.get("type"),
        "stats": {
            "views": res.get("views"),
            "likes": res.get("likes"),
            "comments": res.get("comments"),
            "shares": res.get("shares"),
            "saves": res.get("saves"),
            "downloads": res.get("downloads"),
        },
        "has_play": bool(res.get("play")),
        "has_video_path": bool(res.get("video_path")),
        "images_count": len(res.get("images") or []),
    }


app.include_router(debug_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

@app.on_event("shutdown")
async def shutdown_db_client():
    if client is not None:
        client.close()
