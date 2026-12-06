import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bot
import factory.factory_bot as fb
import factory.runtime_manager as rm
import group_guard


def _make_update(chat_type: str, chat_id: int, text: str = "/start", has_cb: bool = False):
    chat = SimpleNamespace(id=chat_id, type=chat_type, title="TestGroup")
    user = SimpleNamespace(id=999111222, username="tester", first_name="Test", language_code="ar")
    msg = MagicMock()
    msg.chat = chat
    msg.text = text
    msg.caption = None
    msg.entities = []
    msg.reply_text = AsyncMock()
    msg.reply_photo = AsyncMock()

    cq = None
    if has_cb:
        cq = MagicMock()
        cq.data = "main_mon"
        cq.from_user = user
        cq.message = msg
        cq.answer = AsyncMock()

    return SimpleNamespace(
        effective_chat=chat,
        effective_user=user,
        effective_message=msg,
        message=msg if not has_cb else None,
        callback_query=cq,
    )


class TestGroupMuteGuard(unittest.IsolatedAsyncioTestCase):
    async def test_group_and_supergroup_and_channel_are_ignored_everywhere(self):
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.args = []
        ctx.bot = MagicMock()
        ctx.bot.send_message = AsyncMock()
        ctx.bot.reply_text = AsyncMock()

        for chat_type, chat_id in [
            ("group", -123456),
            ("supergroup", -1003646633599),
            ("channel", -1003380512344),
        ]:
            upd_msg = _make_update(chat_type, chat_id, "مرحبا بالجميع https://www.tiktok.com/@a/video/123")
            upd_cb = _make_update(chat_type, chat_id, has_cb=True)

            await bot.start(upd_msg, ctx)
            await bot.router(upd_msg, ctx)
            await bot.show_vip(upd_msg, ctx)
            await bot.support_cmd(upd_msg, ctx)
            await bot.lang_cmd(upd_msg, ctx)
            await bot.my_monitors(upd_msg, ctx)
            await bot.show_invite(upd_msg, ctx)
            await bot.agency_cmd(upd_msg, ctx)
            await bot.admin_cmd(upd_msg, ctx)
            await bot.broadcast_cmd(upd_msg, ctx)
            await bot.factory_cmd(upd_msg, ctx)
            await bot.on_callback(upd_cb, ctx)
            await fb.start_handler(upd_msg, ctx)
            await fb.message_router(upd_msg, ctx)
            await fb.callback_router(upd_cb, ctx)

            # Simulate an error inside global_error_handler on a group update
            ctx.error = RuntimeError("simulated boom")
            await bot.global_error_handler(upd_msg, ctx)
            await bot.global_error_handler(upd_cb, ctx)

            upd_msg.effective_message.reply_text.assert_not_called()
            upd_cb.callback_query.answer.assert_not_called()
            ctx.bot.send_message.assert_not_called()

    async def test_outbound_guard_blocks_non_private_chat_ids_and_allows_private_and_reads(self):
        fake_bot = MagicMock()
        orig_post = AsyncMock(return_value={"ok": True})
        fake_bot._post = orig_post
        fake_bot._group_mute_installed = False

        group_guard.install_group_mute_guard(fake_bot)

        # Blocked sends to group, supergroup, channel username, and non-numeric targets
        self.assertIsNone(await fake_bot._post("sendMessage", {"chat_id": -1003646633599, "text": "spam"}))
        self.assertIsNone(await fake_bot._post("sendPhoto", {"chat_id": "-1004336889504"}))
        self.assertIsNone(await fake_bot._post("sendVideo", {"chat_id": "@e_dh_t"}))
        self.assertIsNone(await fake_bot._post("sendPaidMedia", {"chat_id": -1003646633599}))
        self.assertIsNone(await fake_bot._post("sendInvoice", {"chat_id": -1003646633599}))
        self.assertIsNone(await fake_bot._post("sendGame", {"chat_id": -1003646633599}))
        self.assertEqual(await fake_bot._post("sendMediaGroup", {"chat_id": -123}), [])
        self.assertTrue(await fake_bot._post("sendChatAction", {"chat_id": -100111}))
        self.assertTrue(await fake_bot._post("pinChatMessage", {"chat_id": -100111, "message_id": 1}))
        self.assertIsNone(await fake_bot._post("editMessageText", {"chat_id": -100111, "text": "x"}))
        orig_post.assert_not_called()

        # Allowed reads in groups (forced subscription check) & inline message edits
        await fake_bot._post("getChatMember", {"chat_id": -1003646633599, "user_id": 123})
        await fake_bot._post("approveChatJoinRequest", {"chat_id": -1003646633599, "user_id": 123})
        await fake_bot._post("editMessageText", {"inline_message_id": "abc", "text": "inline"})
        # Allowed DM to positive private user ID
        await fake_bot._post("sendMessage", {"chat_id": 7933086359, "text": "private ok"})

        self.assertEqual(orig_post.call_count, 4)

    async def test_join_request_approves_only_channel_and_mutes_groups(self):
        ctx = MagicMock()
        ctx.bot = MagicMock()
        ctx.bot.send_message = AsyncMock()

        # 1. Group & supergroup join requests must be completely muted (no approve, no DM welcome)
        for gtype in ("group", "supergroup"):
            g_req = MagicMock()
            g_req.approve = AsyncMock()
            g_req.chat = SimpleNamespace(id=-1003646633599, type=gtype)
            g_req.user_chat_id = 777888999
            g_req.from_user = SimpleNamespace(id=777888999, language_code="ar")
            await bot.on_join_request(SimpleNamespace(chat_join_request=g_req), ctx)
            g_req.approve.assert_not_called()
        ctx.bot.send_message.assert_not_called()

        # 2. Channel join requests still auto-approve and only DM positive user ID
        req = MagicMock()
        req.approve = AsyncMock()
        req.chat = SimpleNamespace(id=-1003380512344, type="channel")
        req.user_chat_id = 777888999
        req.from_user = SimpleNamespace(id=777888999, language_code="ar")
        upd = SimpleNamespace(chat_join_request=req)

        with patch("bot.get_settings", new_callable=AsyncMock, return_value={"forced_channels": []}), \
             patch("bot._save_user_background", new_callable=AsyncMock):
            await bot.on_join_request(upd, ctx)
            import asyncio
            await asyncio.sleep(0.05)

        req.approve.assert_awaited_once()
        ctx.bot.send_message.assert_awaited_once()
        self.assertEqual(ctx.bot.send_message.call_args.kwargs["chat_id"], 777888999)

    async def test_dispatcher_process_update_mutes_group_join_leave_and_factory(self):
        from telegram import Update

        fake_app = bot.build_application(
            token="8818854508:AAH_DUMMY_TOKEN_FOR_TESTS_ONLY_123456",
            register_jobs=False,
            attach_lifecycle=False,
        )
        fake_factory = fb.create_factory_application("8996956321:AAH_DUMMY_TOKEN_FOR_TESTS_ONLY_123456")

        payloads = [
            # Member enters group
            {
                "update_id": 1001,
                "message": {
                    "message_id": 11,
                    "date": 1700000000,
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "new_chat_members": [{"id": 555111, "is_bot": False, "first_name": "Ali"}],
                },
            },
            # Member exits group
            {
                "update_id": 1002,
                "message": {
                    "message_id": 12,
                    "date": 1700000001,
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "left_chat_member": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                },
            },
            # chat_member join/leave event in supergroup
            {
                "update_id": 1003,
                "chat_member": {
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "date": 1700000002,
                    "old_chat_member": {"user": {"id": 555111, "is_bot": False, "first_name": "Ali"}, "status": "left"},
                    "new_chat_member": {"user": {"id": 555111, "is_bot": False, "first_name": "Ali"}, "status": "member"},
                },
            },
            # my_chat_member bot promoted as admin in group
            {
                "update_id": 1004,
                "my_chat_member": {
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 7933086359, "is_bot": False, "first_name": "Owner"},
                    "date": 1700000003,
                    "old_chat_member": {"user": {"id": 8818854508, "is_bot": True, "first_name": "TokSpy"}, "status": "member"},
                    "new_chat_member": {
                        "user": {"id": 8818854508, "is_bot": True, "first_name": "TokSpy"},
                        "status": "administrator",
                        "can_be_edited": False,
                        "is_anonymous": False,
                        "can_manage_chat": True,
                        "can_delete_messages": True,
                        "can_manage_video_chats": False,
                        "can_restrict_members": True,
                        "can_promote_members": False,
                        "can_change_info": False,
                        "can_invite_users": True,
                        "can_post_stories": False,
                        "can_edit_stories": False,
                        "can_delete_stories": False,
                    },
                },
            },
            # group callback_query (e.g., checksub / button click inside group)
            {
                "update_id": 1007,
                "callback_query": {
                    "id": "cb_grp_1",
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "chat_instance": "123456",
                    "data": "checksub",
                    "message": {
                        "message_id": 14,
                        "date": 1700000006,
                        "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                        "from": {"id": 8818854508, "is_bot": True, "first_name": "TokSpy"},
                        "text": "old",
                    },
                },
            },
            # group text /start@bot and random chat message
            {
                "update_id": 1005,
                "message": {
                    "message_id": 13,
                    "date": 1700000004,
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "text": "/start@TokSpy3Bot",
                },
            },
            # supergroup chat_join_request
            {
                "update_id": 1006,
                "chat_join_request": {
                    "chat": {"id": -1003646633599, "type": "supergroup", "title": "GroupA"},
                    "from": {"id": 555111, "is_bot": False, "first_name": "Ali"},
                    "user_chat_id": 555111,
                    "date": 1700000005,
                },
            },
        ]

        for app_inst in (fake_app, fake_factory):
            with patch("telegram.Bot.initialize", new_callable=AsyncMock), \
                 patch("telegram.Bot.shutdown", new_callable=AsyncMock), \
                 patch("telegram.Bot.delete_my_commands", new_callable=AsyncMock) as m_del_cmds, \
                 patch("telegram.Bot.set_my_commands", new_callable=AsyncMock) as m_set_cmds, \
                 patch("telegram.Bot.send_message", new_callable=AsyncMock) as m_send, \
                 patch("telegram.Bot.approve_chat_join_request", new_callable=AsyncMock) as m_app:
                await app_inst.initialize()
                try:
                    for raw in payloads:
                        upd = Update.de_json(raw, app_inst.bot)
                        await app_inst.process_update(upd)
                    m_send.assert_not_called()
                    m_app.assert_not_called()
                    # Also verify real slotted Bot._post blocks outbound sendMessage to group chat_id
                    if app_inst is fake_app:
                        with patch("telegram.request.HTTPXRequest.do_request", new_callable=AsyncMock) as m_http:
                            res = await app_inst.bot._post("sendMessage", {"chat_id": -1003646633599, "text": "leak"})
                            self.assertIsNone(res)
                            m_http.assert_not_called()
                    if app_inst is fake_factory:
                        with patch("telegram.Bot.set_chat_menu_button", new_callable=AsyncMock):
                            await fake_factory.post_init(fake_factory)
                        # Ensure factory _post_init cleared non-private command scopes
                        self.assertGreaterEqual(m_del_cmds.await_count, 3)
                        self.assertGreaterEqual(m_set_cmds.await_count, 1)
                finally:
                    await app_inst.shutdown()

    def test_runtime_manager_skips_master_bot_id(self):
        with patch.dict("os.environ", {"BOT_TOKEN": "8996956321:DUMMY_SECRET"}):
            self.assertEqual(rm._get_master_bot_id(), 8996956321)
            ok, _msg = rm.start_instance(8996956321)
            self.assertFalse(ok)

    def test_webhook_payload_group_mute_and_secret_auth(self):
        import asyncio
        import json
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        import main

        self.assertTrue(bot.is_non_private_webhook_payload({"message": {"chat": {"id": -1005788294034, "type": "supergroup"}, "text": "hi"}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"message": {"chat": {"id": -1005788294034, "type": "supergroup"}, "new_chat_members": [{"id": 1}]}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"message": {"chat": {"id": -1005788294034, "type": "supergroup"}, "left_chat_member": {"id": 1}}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"edited_message": {"chat": {"id": -123, "type": "group"}, "text": "ed"}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"channel_post": {"chat": {"id": -10099, "type": "channel"}, "text": "ch"}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"callback_query": {"id": "1", "message": {"chat": {"id": -1005788294034, "type": "supergroup"}}}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"my_chat_member": {"chat": {"id": -1005788294034, "type": "supergroup"}}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"chat_member": {"chat": {"id": -1005788294034, "type": "supergroup"}}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"chat_join_request": {"chat": {"id": -1003646633599, "type": "supergroup"}, "user_chat_id": 12345}}))
        self.assertTrue(bot.is_non_private_webhook_payload({"chat_join_request": {"chat": {"id": -12345, "type": "group"}, "user_chat_id": 12345}}))
        self.assertFalse(bot.is_non_private_webhook_payload({"message": {"chat": {"id": 7933086359, "type": "private"}, "text": "/start"}}))
        self.assertFalse(bot.is_non_private_webhook_payload({"chat_join_request": {"chat": {"id": -1003646633599, "type": "channel"}, "user_chat_id": 12345}}))

        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        fake_app = MagicMock()
        fake_app.bot = MagicMock()
        fake_app.process_update = AsyncMock()
        bot._WEBHOOK_APPS["8818854508"] = (fake_app, loop, "8818854508:DUMMY", "https://example.com/tg/webhook/8818854508")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), main.HealthHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            with patch.dict("os.environ", {"TELEGRAM_WEBHOOK_SECRET": "test_sec_123"}):
                # 1. Invalid secret rejected with 403
                req_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/tg/webhook/8818854508",
                    data=b'{"message":{"chat":{"id":123,"type":"private"}}}',
                    headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "wrong"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    urllib.request.urlopen(req_bad, timeout=5)
                self.assertEqual(ctx_err.exception.code, 403)
                ctx_err.exception.close()

                # 2. Valid secret + group payload -> muted at webhook edge without dispatching
                with patch("bot.Update.de_json", side_effect=lambda data, b: SimpleNamespace(
                    chat_join_request=None,
                    effective_chat=SimpleNamespace(id=-1005788294034, type="supergroup"),
                )):
                    req_grp = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tg/webhook/8818854508",
                        data=json.dumps({"update_id": 1, "message": {"chat": {"id": -1005788294034, "type": "supergroup"}, "text": "hello"}}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "test_sec_123"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_grp, timeout=5) as resp_grp:
                        body_grp = json.loads(resp_grp.read().decode("utf-8"))
                        self.assertEqual(body_grp["status"], "muted_non_private")

                # 3. Valid secret + private DM payload -> queued and processed
                fake_dm_upd = SimpleNamespace(
                    chat_join_request=None,
                    effective_chat=SimpleNamespace(id=7933086359, type="private"),
                )
                with patch("bot.Update.de_json", return_value=fake_dm_upd):
                    req_dm = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tg/webhook/8818854508",
                        data=json.dumps({"update_id": 2, "message": {"chat": {"id": 7933086359, "type": "private"}, "text": "/start"}}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "test_sec_123"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_dm, timeout=5) as resp_dm:
                        body_dm = json.loads(resp_dm.read().decode("utf-8"))
                        self.assertEqual(body_dm["status"], "queued")
                    # Wait briefly for loop_thread to finish processing
                    import time
                    for _ in range(20):
                        if fake_app.process_update.await_count >= 1:
                            break
                        time.sleep(0.02)
                    fake_app.process_update.assert_awaited_once_with(fake_dm_upd)
        finally:
            bot._WEBHOOK_APPS.pop("8818854508", None)
            srv.shutdown()
            srv.server_close()
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=2)
            loop.close()


if __name__ == "__main__":
    unittest.main()
