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
    "sendPaidMedia",
    "sendInvoice",
    "sendGame",
    "sendChecklist",
    "sendMessageDraft",
    "sendChatAction",
    "copyMessage",
    "copyMessages",
    "forwardMessage",
    "forwardMessages",
    "setMessageReaction",
    "pinChatMessage",
    "unpinChatMessage",
    "unpinAllChatMessages",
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
    "pinChatMessage",
    "unpinChatMessage",
    "unpinAllChatMessages",
})


def is_private_chat(update: Any) -> bool:
    """Return True strictly when the incoming update belongs to a private 1-to-1 chat."""
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        cq = getattr(update, "callback_query", None)
        if cq is not None and getattr(cq, "message", None) is not None:
            chat = getattr(cq.message, "chat", None)
    if chat is None:
        return False
    ctype = getattr(chat, "type", None)
    ctype = getattr(ctype, "value", ctype)
    return ctype == "private"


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


_GUARDED_BOT_IDS: set[int] = set()
_GUARDED_CLASSES: set[type] = set()


def _wrap_post_callable(orig_post, *, pass_self: bool):
    @functools.wraps(orig_post)
    async def guarded_post(*args, **kwargs):
        if pass_self:
            rest = args[1:]
        else:
            rest = args
        endpoint = rest[0] if rest else kwargs.get("endpoint", "")
        data = rest[1] if len(rest) > 1 else kwargs.get("data")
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
        return await orig_post(*args, **kwargs)

    return guarded_post


def install_group_mute_guard(bot_instance: Any) -> None:
    """Intercept outbound Bot._post calls targeting non-private chats across PTB versions."""
    if bot_instance is None or getattr(bot_instance, "_group_mute_installed", False):
        return
    if id(bot_instance) in _GUARDED_BOT_IDS:
        return

    orig_post = getattr(bot_instance, "_post", None)
    if orig_post is None:
        return

    cls = type(bot_instance)
    is_slotted = any("__slots__" in c.__dict__ for c in cls.__mro__)
    if not is_slotted or "_post" in getattr(cls, "__slots__", ()):
        try:
            setattr(bot_instance, "_post", _wrap_post_callable(orig_post, pass_self=False))
            try:
                setattr(bot_instance, "_group_mute_installed", True)
            except AttributeError:
                pass
            _GUARDED_BOT_IDS.add(id(bot_instance))
            return
        except AttributeError:
            pass

    owner_cls = cls
    for mro_cls in cls.__mro__:
        if "_post" in mro_cls.__dict__:
            owner_cls = mro_cls
            break
    if owner_cls not in _GUARDED_CLASSES:
        cls_orig_post = owner_cls.__dict__["_post"]
        setattr(owner_cls, "_post", _wrap_post_callable(cls_orig_post, pass_self=True))
        _GUARDED_CLASSES.add(owner_cls)
    _GUARDED_BOT_IDS.add(id(bot_instance))
