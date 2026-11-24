"""CLI helper to fetch public TikTok user posts in a clean subprocess."""
import sys
import json
import asyncio
from pathlib import Path

ROOT = Path(__file__).parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tiktok_service as tk


async def main():
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "No username provided"}))
        return
    username = sys.argv[1].strip().lstrip("@")
    count = 6
    if len(sys.argv) > 2 and sys.argv[2].isdigit():
        count = int(sys.argv[2])

    try:
        posts = await tk.fetch_posts(username, count=count)
        if posts is None:
            print(json.dumps({"ok": False, "count": 0, "posts": []}))
        else:
            print(json.dumps({"ok": True, "count": len(posts), "posts": posts}))
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e), "posts": []}))


if __name__ == "__main__":
    asyncio.run(main())
