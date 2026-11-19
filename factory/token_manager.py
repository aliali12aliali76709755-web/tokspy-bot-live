import re
import httpx
import logging
from typing import Optional, Dict, Any

log = logging.getLogger("factory.token_manager")

TOKEN_REGEX = re.compile(r"^\d{8,12}:[A-Za-z0-9_-]{30,50}$")


def validate_token_format(token: str) -> bool:
    """Check if token string matches standard Telegram Bot token format."""
    if not token or not isinstance(token, str):
        return False
    return bool(TOKEN_REGEX.match(token.strip()))


async def validate_token_api(token: str) -> Dict[str, Any]:
    """
    Validate bot token against Telegram Bot API getMe endpoint.
    Returns:
        {
            "valid": bool,
            "bot_id": int | None,
            "first_name": str | None,
            "username": str | None,
            "error": str | None
        }
    """
    clean_token = token.strip() if token else ""
    if not validate_token_format(clean_token):
        return {
            "valid": False,
            "bot_id": None,
            "first_name": None,
            "username": None,
            "error": "صيغة التوكن غير صحيحة. يجب أن يتكون من أرقام متبوعة بنقطتين ورمز التحقق (مثال: 123456789:ABC...)"
        }

    url = f"https://api.telegram.org/bot{clean_token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=12.0, verify=False) as client:
            resp = await client.get(url)
            data = resp.json()

            if resp.status_code == 200 and data.get("ok"):
                result = data.get("result", {})
                return {
                    "valid": True,
                    "bot_id": result.get("id"),
                    "first_name": result.get("first_name", "Unknown"),
                    "username": result.get("username", "unknown_bot"),
                    "can_join_groups": result.get("can_join_groups", False),
                    "error": None
                }
            elif resp.status_code == 401 or not data.get("ok"):
                desc = data.get("description", "Unauthorized")
                return {
                    "valid": False,
                    "bot_id": None,
                    "first_name": None,
                    "username": None,
                    "error": f"التوكن غير صالح أو تم إلغاؤه من BotFather ({desc})"
                }
            else:
                return {
                    "valid": False,
                    "bot_id": None,
                    "first_name": None,
                    "username": None,
                    "error": f"خطأ في خوادم تيليجرام: كود الاستجابة {resp.status_code}"
                }
    except httpx.TimeoutException:
        return {
            "valid": False,
            "bot_id": None,
            "first_name": None,
            "username": None,
            "error": "انتهت مهلة الاتصال بخوادم تيليجرام (Timeout). يرجى المحاولة ثانية."
        }
    except Exception as e:
        log.error("Token API validation error: %s", e)
        return {
            "valid": False,
            "bot_id": None,
            "first_name": None,
            "username": None,
            "error": f"فشل الاتصال بخوادم تيليجرام: {str(e)}"
        }


async def clear_bot_webhook(token: str) -> bool:
    """Clear any active webhook for the bot so polling works without conflict."""
    clean_token = token.strip() if token else ""
    url = f"https://api.telegram.org/bot{clean_token}/deleteWebhook"
    try:
        async with httpx.AsyncClient(timeout=10.0, verify=False) as client:
            resp = await client.post(url, json={"drop_pending_updates": False})
            data = resp.json()
            return bool(data.get("ok"))
    except Exception as e:
        log.warning("Could not clear webhook for token %s: %s", clean_token[:8], e)
        return False
