"""Проверки навыка без Telegram, Яндекса и реальных запросов к OpenAI."""

import io
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

import admin
import alice
import bot
import codex_cli


def packet(command, session="test", app="speaker", mid=0):
    return {"version": "1.0", "session": {"session_id": session, "skill_id": "test-skill",
            "application": {"application_id": app}, "message_id": mid, "new": mid == 0},
            "request": {"type": "SimpleUtterance", "command": command,
                        "original_utterance": "Алиса, спроси у Чатика " + command}}


class AliceTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.client = Mock(spec=codex_cli.VoiceCodex)
        self.client.running = True
        (self.data / ".telegram-codex").mkdir()
        self.skill = self.open_skill()

    def open_skill(self):
        skill = alice.Skill(self.data, {"skill_id": "test-skill", "secret": "s" * 43}, self.pool, self.client)
        return self.enterContext(closing(skill))

    def test_isolated_settings_and_output(self):
        root = self.data / ".telegram-codex"
        with closing(sqlite3.connect(root / "dialogs.sqlite")) as db:
            admin.setup(db)
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                           [("rules", "Просто."), ("model", "telegram"),
                            ("voice_model", "test"), ("voice_effort", "medium")])
            db.commit()
        msg = packet("почему небо синее")
        self.client.ask.return_value = "**Свет** [рассеивается](https://a.b)."
        self.assertEqual(self.skill.handle(msg), alice.reply("Свет рассеивается."))
        self.assertEqual(self.skill.handle(msg), alice.reply("Свет рассеивается."))
        self.client.ask.assert_called_once()
        question, opts = self.client.ask.call_args.args
        self.assertEqual(question, "почему небо синее")
        self.assertEqual((opts["model"], opts["effort"]), ("test", "medium"))
        self.assertIn("Ты Чатик, мой друг и помощник", opts["rules"])
        self.assertIn("Яндекс Станции с Алисой", opts["rules"])
        self.assertIn("только обычный текст", opts["rules"])
        self.assertNotIn("Просто.", opts["rules"])
        with closing(sqlite3.connect(root / "dialogs.sqlite")) as db:
            self.assertEqual(admin.settings(db)["rules"], "Просто.")
            db.execute("UPDATE settings SET value='luna' WHERE key='voice_model'")
            db.commit()
        self.skill.handle(packet("почему", session="other"))
        self.assertEqual(self.client.ask.call_args.args[1]["model"], "luna")
        self.assertEqual(self.client.ask.call_args.args[1]["voice_history"],
                         [("почему небо синее", "Свет рассеивается.")])

    @patch("alice.ask", side_effect=["Какой бюджет?", "Беру в расчёт 50 тысяч.", "Кухня.", "Помню.", "Забыл."])
    def test_followup_restart_and_manual_reset(self, ask):
        first = packet("подбери телевизор")
        second = packet("50 тысяч", mid=1)
        self.assertEqual(self.skill.handle(first), alice.reply("Какой бюджет?", False))
        self.assertEqual(self.skill.handle(second), alice.reply("Беру в расчёт 50 тысяч."))
        self.assertEqual(ask.call_args.args[-1], [("подбери телевизор", "Какой бюджет?")])
        self.assertEqual(self.skill.handle(first), alice.reply("Какой бюджет?", False))
        self.assertEqual(ask.call_count, 2)
        self.skill.handle(packet("где я", app="kitchen"))
        self.assertEqual(ask.call_args.args[-1], [])
        self.skill.close()
        skill = self.open_skill()
        skill.handle(packet("а какой лучше", session="other"))
        self.assertEqual(ask.call_args.args[-1], [("подбери телевизор", "Какой бюджет?"),
                                                 ("50 тысяч", "Беру в расчёт 50 тысяч.")])
        skill.handle(packet("Забудь контекст!", session="clear"))
        self.assertEqual(skill.history("kitchen"), [("где я", "Кухня.")])
        self.assertEqual(skill.history("speaker"), [])
        skill.handle(packet("что помнишь", session="after"))
        self.assertEqual(ask.call_args.args[-1], [])

    @patch("alice.ask", return_value="Какой цвет?")
    @patch("alice.datetime")
    def test_five_moscow_without_incoming_requests(self, clock, ask):
        clock.now.return_value = datetime(2026, 12, 31, 23, 58, tzinfo=alice.MOSCOW)
        self.skill.handle(packet("выбрать"))
        self.skill.handle(packet("второй", app="other"))
        clock.now.return_value = datetime(2027, 1, 1, 4, 59, 59, tzinfo=alice.MOSCOW)
        self.skill.handle(packet("зелёный", session="night"))
        self.assertEqual(ask.call_args.args[-1], [("выбрать", "Какой цвет?")])
        clock.now.return_value = datetime(2027, 1, 1, 5, tzinfo=alice.MOSCOW)
        server = self.enterContext(alice.Server(("127.0.0.1", 0), alice.Handler))
        server.skill = self.skill
        server.service_actions()
        clock.now.assert_called_with(alice.MOSCOW)
        self.assertEqual(alice.MOSCOW.utcoffset(None).total_seconds(), 10800)
        self.assertFalse(self.skill.jobs)
        self.assertEqual(self.skill.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.skill.handle(packet("помнишь", session="night", mid=1))
        self.assertEqual(ask.call_args.args[-1], [])

    def test_reset_while_waiting(self):
        pending = Future()
        with patch.object(self.pool, "submit", return_value=pending), patch("alice.WAIT", 0):
            self.skill.handle(packet("вопрос"))
            self.skill.handle(packet("забудь контекст", mid=1))
            pending.set_result("Старый ответ.")
            self.assertNotIn("Старый", str(self.skill.handle(packet("дальше", mid=2))))
            self.assertEqual(self.skill.history("speaker"), [])

    @patch("codex_cli.Timer")
    @patch("codex_cli.subprocess.Popen")
    def test_one_process_distinct_threads(self, launch, timer):
        events = [{"id": 1, "result": {}}, {"id": 2, "result": {"account": {"type": "chatgpt"}}}]
        for tid in ("one", "two"):
            state = {"thread": {"id": tid, "cwd": str(self.data), "modelProvider": "openai",
                                "environments": [], "ephemeral": True},
                     "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "never",
                     "runtimeWorkspaceRoots": [], "activePermissionProfile": {"id": "telegram"}}
            events.extend([{"id": 3, "result": state}, {"id": 4, "result": {"turn": {"id": "t"}}},
                           {"method": "item/completed", "params": {"threadId": tid, "turnId": "t",
                            "item": {"type": "agentMessage", "text": tid}}},
                           {"method": "item/completed", "params": {"threadId": "old", "turnId": "t",
                            "item": {"type": "agentMessage", "text": "old"}}},
                           {"method": "turn/completed", "params": {"threadId": tid,
                            "turn": {"id": "t", "status": "completed"}}},
                           {"id": 6, "result": {"status": "unsubscribed"}}])
        proc = launch.return_value.__enter__.return_value
        proc.poll.return_value = None
        proc.stdin = io.StringIO()
        proc.stdout = io.StringIO("\n".join(map(json.dumps, events)))
        with closing(codex_cli.VoiceCodex(self.data)) as client:
            client.start()
            self.assertEqual(client.ask("А", {"model": "luna", "effort": "low"}), "one")
            self.assertEqual(client.ask("Б", {"model": "astra", "effort": "medium"}), "two")
            self.assertEqual([c.args[0] for c in timer.call_args_list], [25, 45, 45])
            self.assertEqual(timer.return_value.cancel.call_count, 3)
            packets = list(map(json.loads, proc.stdin.getvalue().splitlines()))
        launch.assert_called_once()
        self.assertIn("thread_unload_delay_secs=0", launch.call_args.args[0])
        self.assertEqual([p["method"] for p in packets], ["initialize", "initialized", "account/read"] +
                         ["thread/start", "turn/start", "thread/unsubscribe"] * 2)
        self.assertTrue(all(p["params"]["ephemeral"] for p in packets[3::3]))
        self.assertEqual([p["params"]["threadId"] for p in packets[5::3]], ["one", "two"])
        self.assertEqual([(p["params"]["model"], p["params"]["effort"]) for p in packets[4::3]],
                         [("luna", "low"), ("astra", "medium")])
        self.assertTrue(proc.stdin.closed)

    @patch("codex_cli._server")
    @patch("codex_cli._connect")
    def test_restart_after_failure_no_replay(self, connect, server):
        proc = server.return_value.__enter__.return_value
        proc.poll.return_value = None
        rpc = Mock(side_effect=BrokenPipeError)
        connect.return_value = (rpc, iter(()))
        with closing(codex_cli.VoiceCodex(self.data)) as client:
            with self.assertRaises(BrokenPipeError):
                client.ask("вопрос", {})
            self.assertFalse(client.running)
            rpc.assert_called_once()
            client.start()
            self.assertTrue(client.running)
            proc.poll.return_value = 1
            client.start()
            self.assertEqual(connect.call_count, 3)
            rpc.assert_called_once()

    def test_background_restart(self):
        server = self.enterContext(alice.Server(("127.0.0.1", 0), alice.Handler))
        server.skill = self.skill
        self.client.running = False
        pending = Future()
        with patch.object(self.pool, "submit", return_value=pending) as submit:
            server.service_actions()
            server.service_actions()
            pending.set_exception(RuntimeError("private"))
            with self.assertLogs(level="WARNING") as logs:
                server.service_actions()
            self.assertNotIn("private", str(logs.output))
            submit.assert_called_once_with(self.client.start)
            server.retry_at = 0
            server.service_actions()
            self.assertEqual(submit.call_count, 2)

    @patch("admin.models", return_value={"astra": ["low", "medium"], "luna": ["low"]})
    def test_separate_profiles(self, models):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.executemany("INSERT INTO settings VALUES (?,?)", [("model", "astra"), ("effort", "medium"),
                                                                 ("rules", "Просто."), ("style", "short")])
            admin.setup(db)
            telegram = admin.settings(db)
            voice = {**telegram, "rules": admin.VOICE_PROMPT}
            self.assertEqual(admin.settings(db, voice=True), voice)
            home = admin.menu(db, self.data, "voice_model:luna")
            buttons = {b["callback_data"]: b["text"] for r in home["reply_markup"]["inline_keyboard"] for b in r}
            self.assertIn("Luna", buttons["voice_model"])
            self.assertIn("Низкое", buttons["voice_effort"])
            self.assertEqual(admin.settings(db), telegram)
            for action in ("voice_effort:medium", "voice_model:unknown"):
                with self.assertRaises(ValueError):
                    admin.menu(db, self.data, action)
            admin.setup(db)
            station = {**voice, "model": "luna", "effort": "low"}
            self.assertEqual(admin.settings(db, voice=True), station)
            admin.menu(db, self.data, "effort:low")
            admin.menu(db, self.data, "model:luna")
            admin.menu(db, self.data, "voice_model:astra")
            admin.menu(db, self.data, "voice_effort:medium")
            self.assertEqual(admin.settings(db, voice=True), voice)
            self.assertEqual(admin.settings(db), {**telegram, "model": "luna", "effort": "low"})

    @patch("bot.run_codex")
    def test_station_prompt_editor(self, ask):
        tg = Mock()
        root = self.data / ".telegram-codex"
        app = bot.Bot(root, {10, 20}, tg, admin_id=10)
        self.addCleanup(app.db.close)
        self.client.ask.return_value = "Ответ."

        def send(mid, text, **fields):
            app.handle({"from": {"id": 10}, "chat": {"type": "private", "id": 10},
                        "message_id": mid, "text": text, **fields})
            return tg.call.call_args.kwargs

        def click(action, uid=10, chat=10):
            app.callback({"from": {"id": uid}, "message": {"chat": {"type": "private", "id": chat},
                          "message_id": 1}, "id": "q", "data": action})
            return tg.call.call_args.kwargs if tg.call.called else {}

        def buttons(panel):
            return {b["text"].strip(" ›"): b["callback_data"]
                    for row in panel["reply_markup"]["inline_keyboard"] for b in row}

        with app.db:
            app.db.execute("INSERT INTO settings VALUES ('rules','Только для Telegram')")
            app.db.execute("INSERT INTO dialogs (uid,folder,thread,last_message) VALUES (20,'room','active',1)")
        before = admin.settings(app.db)
        for action in ("voice_rules", "voice_rules_edit", "voice_rules_reset"):
            click(action, 20, 20)
            click(action, 10, 20)
        self.assertFalse(tg.mock_calls or app.editing_rules)
        home = buttons(send(1, "/settings"))
        self.assertEqual(home["Общие правила Telegram"], "rules")
        panel = click(home["Общие правила Станции"])
        self.assertIn(admin.VOICE_PROMPT, panel["text"])
        self.assertNotIn(before["rules"], panel["text"])
        self.assertNotIn("Сбросить", buttons(panel))
        click(buttons(panel)["Изменить"])
        send(2, "пересланное", forward_origin={})
        self.assertIsNone(app.rules_draft)
        custom = "🎤" + "я" * (admin.RULE_LIMITS["voice_rules"] - 2)
        self.assertIn("слишком длинный", send(3, custom + "я")["text"])
        self.assertIsNone(app.rules_draft)
        discarded = send(4, "черновик")
        click(buttons(discarded)["Отмена"])
        click(buttons(discarded)["Сохранить"])
        self.assertEqual(admin.settings(app.db, voice=True)["rules"], admin.VOICE_PROMPT)
        click("voice_rules_edit")
        preview = send(5, custom)
        self.assertIn(custom, preview["text"])
        save = buttons(preview)["Сохранить"]
        self.assertNotIn(custom, save)
        self.assertEqual(admin.settings(app.db, voice=True)["rules"], admin.VOICE_PROMPT)
        click(save, 20, 20)
        self.assertEqual(admin.settings(app.db, voice=True)["rules"], admin.VOICE_PROMPT)
        panel = click(save)
        self.assertIn(custom, panel["text"])
        for view in (preview, panel, click("voice_rules_edit"), send(6, "   ")):
            self.assertLessEqual(len(view["text"].encode("utf-16-le")) // 2, 4096)
            block, = view["entities"]
            self.assertEqual(block["length"], 3800)
            self.assertEqual(view["text"].encode("utf-16-le")[2 * block["offset"]:],
                             custom.encode("utf-16-le"))
        click("voice_rules")
        self.assertEqual(admin.settings(app.db), before)
        self.assertEqual(app.db.execute("SELECT rules_dirty FROM dialogs WHERE uid=20").fetchone()[0], 0)
        self.skill.handle(packet("первый"))
        self.assertEqual(self.client.ask.call_args.args[1]["rules"], custom)
        app.db.close()
        app = bot.Bot(root, {10, 20}, tg, admin_id=10)
        self.addCleanup(app.db.close)
        self.assertIn(custom, click("voice_rules")["text"])
        stale = buttons(click("voice_rules_reset"))["Сбросить"]
        click("rules_edit")
        tg_save = buttons(send(7, "Новый текст Telegram"))["Сохранить"]
        click(stale)
        click(tg_save)
        self.assertEqual(admin.settings(app.db)["rules"], "Новый текст Telegram")
        self.assertEqual(admin.settings(app.db, voice=True)["rules"], custom)
        click(buttons(click("rules_reset"))["Сбросить"])
        self.assertEqual(admin.settings(app.db, voice=True)["rules"], custom)
        click(buttons(click("voice_rules_reset"))["Сбросить"])
        self.skill.handle(packet("второй", mid=1))
        self.assertEqual(self.client.ask.call_args.args[1]["rules"], admin.VOICE_PROMPT)
        self.assertEqual(admin.settings(app.db)["rules"], "")
        self.assertEqual(len(self.skill.history("speaker")), 2)
        ask.assert_not_called()

    def test_station_menu_is_admin_only(self):
        tg = Mock()
        app = bot.Bot(self.data, {10, 20}, tg, admin_id=20)
        self.addCleanup(app.db.close)
        with patch("admin.models") as models:
            app.callback({"from": {"id": 10}, "message": {"chat": {"type": "private", "id": 10},
                          "message_id": 1}, "id": "q", "data": "voice_model:luna"})
            models.assert_not_called()
        self.assertFalse(tg.mock_calls)

    @patch.dict("os.environ", TELEGRAM_BOT_TOKEN="stub", OPENAI_API_KEY="stub")
    @patch("bot.subprocess.Popen")
    def test_optional_process(self, launch):
        self.assertIsNone(bot.start_alice(self.data))
        launch.assert_not_called()
        (self.data / "alice").mkdir()
        (self.data / "alice" / "config.json").write_text("{}", encoding="utf-8")
        bot.start_alice(self.data)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0][-2:], ["--data", str(self.data)])
        self.assertFalse({"TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY"} & launch.call_args.kwargs["env"].keys())

    def test_delayed_answer_and_scope(self):
        pending = Future()
        with patch.object(self.pool, "submit", return_value=pending) as submit, patch("alice.WAIT", 0):
            self.assertEqual(self.skill.handle(packet("вопрос")), alice.reply(alice.MORE, False))
            self.assertEqual(self.skill.handle(packet("дальше", mid=1)), alice.reply(alice.MORE, False))
            pending.set_result("Четыре?")
            self.assertNotIn("Четыре", str(self.skill.handle(packet("дальше", app="other"))))
            self.assertNotIn("Четыре", str(self.skill.handle(packet("дальше", session="other"))))
            self.assertEqual(self.skill.handle(packet("дальше", mid=2)), alice.reply("Четыре?", False))
            self.assertEqual(self.skill.handle(packet("дальше", mid=2)), alice.reply("Четыре?", False))
            self.assertEqual(self.skill.history("speaker"), [("вопрос", "Четыре?")])
            submit.assert_called_once()
            self.skill.expire(float("inf"))
            self.assertFalse(self.skill.jobs)

    @patch("alice.ask", side_effect=["Четыре.", "Двенадцать!", "6"])
    def test_conversation_until_exit(self, ask):
        self.assertFalse(self.skill.handle(packet(""))["response"]["end_session"])
        for mid, (question, answer) in enumerate((
                ("сколько будет два плюс два", "Четыре."),
                ("умножь на три", "Двенадцать!"),
                ("раздели пополам", "6")), 1):
            response = self.skill.handle(packet(question, mid=mid))["response"]
            self.assertEqual(response, {"text": answer, "end_session": False})
        self.assertEqual(ask.call_args.args[-1], [("сколько будет два плюс два", "Четыре."),
                                                 ("умножь на три", "Двенадцать!")])
        self.assertFalse(self.skill.handle(packet("Стоп!", mid=4))["response"]["end_session"])
        self.assertTrue(self.skill.handle(packet("Выйти", mid=5))["response"]["end_session"])
        self.assertEqual(ask.call_count, 3)
        self.assertEqual(len(self.skill.history("speaker")), 3)

    def test_cancel_pending_and_correct_question(self):
        slow, corrected = Future(), Future()
        slow.set_running_or_notify_cancel()
        corrected.set_result("Шесть.")
        with patch.object(self.pool, "submit", side_effect=[slow, corrected]) as submit, patch("alice.WAIT", 0):
            first = packet("дважды четыре")
            self.assertEqual(self.skill.handle(first), alice.reply(alice.MORE))
            self.skill.handle(packet("стоп", app="kitchen", mid=1))
            self.assertEqual(self.skill.handle(first), alice.reply(alice.MORE))
            self.assertEqual(self.skill.handle(packet("Стоп!", mid=1)), alice.reply("Слушаю тебя."))
            self.assertEqual(self.skill.handle(packet("дважды три", mid=2)), alice.reply("Шесть."))
            slow.set_result("Восемь.")
            self.assertEqual(self.skill.handle(first), alice.reply("Слушаю тебя."))
            self.assertEqual(self.skill.history("speaker"), [("дважды три", "Шесть.")])
            self.assertEqual(submit.call_count, 2)

    def test_cancel_queued_question(self):
        pending = Future()
        with patch.object(self.pool, "submit", return_value=pending) as submit, patch("alice.WAIT", 0):
            self.skill.handle(packet("вопрос"))
            self.assertFalse(self.skill.handle(packet("отмена", mid=1))["response"]["end_session"])
            self.assertTrue(pending.cancelled())
            self.assertEqual(self.skill.handle(packet("дальше", mid=2)), alice.reply("Слушаю тебя."))
            submit.assert_called_once()
            self.assertEqual(self.skill.history("speaker"), [])

    def test_voice_wording(self):
        greeting = self.skill.handle(packet(""))["response"]["text"]
        self.assertIn("Я Чатик", greeting)
        self.assertIn("скажи «Закрой навык»", greeting)
        self.assertIn("скажи «дальше»", alice.MORE)
        self.assertIn("Попробуй", alice.ERROR)

    def test_commands_and_failure(self):
        with patch("alice.ask", side_effect=ValueError("private")) as ask:
            for cmd in ("", "что ты умеешь", "помощь", "пинг", "забудь контекст", "дальше", "стоп", "отмена"):
                self.assertFalse(self.skill.handle(packet(cmd))["response"]["end_session"])
            for cmd in ("выйти", "алиса вернись", "закрой навык", "выйти из навыка"):
                self.assertTrue(self.skill.handle(packet(cmd))["response"]["end_session"])
            ask.assert_not_called()
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(self.skill.handle(packet("вопрос")), alice.reply(alice.ERROR, False))
            self.assertNotIn("private", str(logs.output))
            self.assertFalse(self.skill.history("speaker"))

    def test_voice_rpc(self):
        state = {"thread": {"id": "tmp", "cwd": str(self.data), "modelProvider": "openai",
                            "environments": [], "ephemeral": True},
                 "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "never",
                 "runtimeWorkspaceRoots": [], "activePermissionProfile": {"id": "telegram"}}
        events = [{"method": "item/completed", "params": {"threadId": "tmp", "turnId": "a",
                   "item": {"type": "agentMessage", "text": "Четыре."}}},
                  {"method": "turn/completed", "params": {"threadId": "tmp",
                   "turn": {"id": "a", "status": "completed"}}}]
        rpc = Mock(side_effect=[state, {}, {"turn": {"id": "a"}}, state])
        with patch("codex_cli._connect", return_value=(rpc, iter(events))):
            opts = {"voice": True, "rules": "Общее правило.", "voice_history": [("посчитай", "Сколько?")]}
            _, result, _ = codex_cli._conversation(None, self.data, None, [], opts)
            self.assertEqual(result, {"text": "Четыре."})
            start, history, turn = [c.args for c in rpc.call_args_list]
            self.assertEqual(history, (5, "thread/inject_items", {"threadId": "tmp", "items": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "посчитай"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Сколько?"}]},
            ]}))
            self.assertTrue(start[2]["ephemeral"])
            self.assertIn("Общее правило.", start[2]["developerInstructions"])
            self.assertNotIn("outputSchema", turn[2])
            with self.assertRaises(ValueError):
                codex_cli._conversation(None, self.data, "telegram", [], opts)
            state["thread"]["ephemeral"] = False
            with self.assertRaises(codex_cli.CodexNotice):
                codex_cli._conversation(None, self.data, None, [], opts)
            self.assertEqual(rpc.call_count, 4)

    def test_local_webhook(self):
        server = self.enterContext(alice.Server(("127.0.0.1", 0), alice.Handler))
        server.skill = self.skill
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        def post(data, path=self.skill.path.decode()):
            with closing(HTTPConnection(*server.server_address, timeout=3)) as client:
                client.request("POST", path, data, {"Content-Type": "application/json"})
                result = client.getresponse()
                return result.status, result.read()

        with patch("alice.ask", return_value="Четыре.") as ask:
            data = packet("сколько будет два плюс два")
            self.assertEqual(post(json.dumps(data), "/other")[0], 404)
            self.assertEqual(post("{")[0], 400)
            self.assertEqual(post("[]")[0], 400)
            wrong = packet("вопрос")
            wrong["session"]["skill_id"] = "denied"
            self.assertEqual(post(json.dumps(wrong))[0], 403)
            ask.assert_not_called()
            status, body = post(json.dumps(data))
            self.assertEqual((status, json.loads(body)), (200, alice.reply("Четыре.")))
            ask.assert_called_once()


if __name__ == "__main__":
    unittest.main()
