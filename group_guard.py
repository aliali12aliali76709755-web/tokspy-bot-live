"""Shared group/channel mute guard for Telegram bot instances.

Ensures the bot never sends messages, media, replies, actions, or edits into
any Telegram group, supergroup, or channel while keeping private DMs,
forced-subscription checks (getChatMember), and join-request approvals working.
"""
import functools
import logging
from typing import Any

log = logging.getLogger("group_guard")

# Outbound Telegram Bot API endpoints that deliver or modify chat messages
_STRICT_TARGET_ENDPOINTS = frozenset({
    "sendMessage",
    "sendPhoto",
    "sendVideo",
    "sendAudio",
    "sendDocument",
    "sendAnimation",
    "sendVoice",
    "sendVideoNote",
    "sendSticker",
    "sendMediaGroup",
    "sendLocation",
    "sendVenue",
    "sendContact",
    "sendPoll",
    "sendDice",
    "sendChatAction",
    "copyMessage",
    "copyMessages",
    "forwardMessage",
    "forwardMessages",
    "setMessageReaction",
})

_EDIT_TARGET_ENDPOINTS = frozenset({
    "editMessageText",
    "editMessageCaption",
    "editMessageMedia",
    "editMessageReplyMarkup",
})

_LIST_RETURN_ENDPOINTS = frozenset({
    "sendMediaGroup",
    "copyMessages",
    "forwardMessages",
})

_BOOL_RETURN_ENDPOINTS = frozenset({
    "sendChatAction",
    "setMessageReaction",
})


def is_private_chat(update: Any) -> bool:
    """Return True strictly when the incoming update belongs to a private 1-to-1 chat."""
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        cq = getattr(update, "callback_query", None)
        if cq is not None and getattr(cq, "message", None) is not None:
            chat = getattr(cq.message, "chat", None)
    return bool(chat is not None and getattr(chat, "type", None) == "private")


def is_private_target_chat_id(chat_id: Any) -> bool:
    """Return True strictly for positive integer private user chat IDs (> 0)."""
    if chat_id is None or isinstance(chat_id, bool):
        return False
    if isinstance(chat_id, int):
        return chat_id > 0
    try:
        return int(str(chat_id).strip()) > 0
    except (TypeError, ValueError):
        return False


def _muted_stub_response(endpoint: str) -> Any:
    """Return a type-compatible empty value for muted Telegram API calls."""
    if endpoint in _LIST_RETURN_ENDPOINTS:
        return []
    if endpoint in _BOOL_RETURN_ENDPOINTS:
        return True
    return None


def install_group_mute_guard(bot_instance: Any) -> None:
    """Intercept outbound Bot._post calls targeting non-private chats."""
    if bot_instance is None or getattr(bot_instance, "_group_mute_installed", False):
        return

    orig_post = getattr(bot_instance, "_post", None)
    if orig_post is None:
        return

    @functools.wraps(orig_post)
    async def guarded_post(endpoint: str, data: dict | None = None, *args, **kwargs):
        payload = data or {}
        if endpoint in _STRICT_TARGET_ENDPOINTS:
            target = payload.get("chat_id")
            if not is_private_target_chat_id(target):
                log.info("Muted outbound %s to non-private chat_id=%s", endpoint, target)
                return _muted_stub_response(endpoint)
        elif endpoint in _EDIT_TARGET_ENDPOINTS:
            if "chat_id" in payload and payload.get("chat_id") is not None:
                target = payload.get("chat_id")
                if not is_private_target_chat_id(target):
                    log.info("Muted outbound %s to non-private chat_id=%s", endpoint, target)
                    return _muted_stub_response(endpoint)
        return await orig_post(endpoint, data=data, *args, **kwargs)

    setattr(bot_instance, "_post", guarded_post)
    setattr(bot_instance, "_group_mute_installed", True)
