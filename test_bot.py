import json
import os
import tempfile

os.environ.setdefault("TELEGRAM_TOKEN", "123:TEST")
os.environ["TASKBOT_DB"] = os.path.join(tempfile.gettempdir(), "taskbot_test.db")

import asyncio  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

import bot  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeMessage:
    def __init__(self, chat_id, text, reply_markup=None):
        self.chat_id = chat_id
        self.text = text
        self.reply_markup = reply_markup


class FakeFile:
    def __init__(self, data=b"fake audio bytes"):
        self._data = data

    async def download_to_drive(self, path):
        with open(path, "wb") as f:
            f.write(self._data)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None):
        msg = FakeMessage(chat_id, text, reply_markup)
        self.sent.append(msg)
        return msg

    async def get_file(self, file_id):
        return FakeFile()


class FakeVoice:
    def __init__(self, file_id="fid1", file_unique_id="fuid1"):
        self.file_id = file_id
        self.file_unique_id = file_unique_id


class FakeTranscription:
    def __init__(self, text):
        self.text = text


class FakeAudioAPI:
    def __init__(self, text):
        self._text = text

    async def create(self, model=None, file=None):
        return FakeTranscription(self._text)


class FakeChatMessage:
    def __init__(self, content):
        self.content = content


class FakeChatChoice:
    def __init__(self, content):
        self.message = FakeChatMessage(content)


class FakeChatResponse:
    def __init__(self, content):
        self.choices = [FakeChatChoice(content)]


class FakeCompletionsAPI:
    def __init__(self, content):
        self._content = content

    async def create(self, **kwargs):
        return FakeChatResponse(self._content)


class FakeAudioNamespace:
    def __init__(self, text):
        self.transcriptions = FakeAudioAPI(text)


class FakeChatNamespace:
    def __init__(self, content):
        self.completions = FakeCompletionsAPI(content)


class FakeOpenAIClient:
    """Stands in for bot.client so tests never make real OpenAI calls."""

    def __init__(self, transcript_text, tasks_json_content):
        self.audio = FakeAudioNamespace(transcript_text)
        self.chat = FakeChatNamespace(tasks_json_content)


class FakeFailingAPI:
    """Simulates a network/API hiccup — any call raises."""

    async def create(self, **kwargs):
        raise RuntimeError("simulated API failure")


class FakeContext:
    def __init__(self, fake_bot=None):
        self.bot = fake_bot or FakeBot()
        self.args = []
        self.user_data = {}


class FakeChat:
    def __init__(self, chat_id):
        self.id = chat_id


class FakeCmdMessage:
    def __init__(self, chat_id, text="", voice=None):
        self.chat_id = chat_id
        self.text = text
        self.voice = voice
        self.replies = []
        self.reply_markup = None

    async def reply_text(self, text, reply_markup=None, parse_mode=None):
        self.replies.append(text)
        self.reply_markup = reply_markup


class FakeUpdate:
    def __init__(self, chat_id, text="", voice=None):
        self.effective_chat = FakeChat(chat_id)
        self.message = FakeCmdMessage(chat_id, text, voice=voice)


class FakeQuery:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage("owner", "", None)

    async def answer(self):
        pass

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.message.text = text
        self.message.reply_markup = reply_markup

    async def edit_message_reply_markup(self, reply_markup=None):
        self.message.reply_markup = reply_markup


class FakeCbUpdate:
    def __init__(self, data):
        self.callback_query = FakeQuery(data)


def fresh():
    if os.path.exists(bot.DB_FILE):
        os.remove(bot.DB_FILE)
    bot.CHAT_ID = "owner"
    bot.client = None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

async def test_generate_today_rows_creates_pending_for_each_active_task():
    fresh()
    bot.add_daily_task("Gym")
    bot.add_daily_task("Read")
    bot.generate_today_rows()
    rows = bot.get_today_daily()
    assert len(rows) == 2, "expected 2 daily rows"
    assert all(status == "pending" for _, _, status in rows), "should start pending"


async def test_generate_today_rows_idempotent():
    fresh()
    bot.add_daily_task("Gym")
    bot.generate_today_rows()
    bot.toggle_daily(1)
    bot.generate_today_rows()  # should not reset the row we just toggled
    rows = bot.get_today_daily()
    assert rows[0][2] == "done", "second generate call must not clobber existing rows"


async def test_toggle_daily_flips_status():
    fresh()
    bot.add_daily_task("Gym")
    bot.generate_today_rows()
    tid = bot.get_today_daily()[0][0]
    bot.toggle_daily(tid)
    assert bot.get_today_daily()[0][2] == "done"
    bot.toggle_daily(tid)
    assert bot.get_today_daily()[0][2] == "pending", "toggle must be reversible"


async def test_toggle_todo_flips_status():
    fresh()
    bot.add_todo("Renew passport")
    tid = bot.get_open_todos()[0][0]
    bot.toggle_todo(tid)
    assert bot.get_open_todos()[0][2] == "done"
    bot.toggle_todo(tid)
    assert bot.get_open_todos()[0][2] == "pending"


async def test_todo_persists_until_done_across_days():
    fresh()
    bot.add_todo("Renew passport")
    assert len(bot.get_open_todos()) == 1, "pending todo should always show"


async def test_daily_cmd_percentage():
    fresh()
    bot.add_daily_task("Gym")
    conn = bot.db()
    conn.execute("INSERT INTO daily_log VALUES (1, '2026-08-19', 'done', 'x')")
    conn.execute("INSERT INTO daily_log VALUES (1, '2026-08-20', 'pending', NULL)")
    conn.commit()
    conn.close()
    update = FakeUpdate("owner")
    await bot.daily_cmd(update, FakeContext())
    text = update.message.replies[0]
    assert "50%" in text, f"expected 50% in daily summary, got: {text}"
    assert "(1/2 days)" in text


async def test_history_cmd_shows_past_days():
    fresh()
    bot.add_daily_task("Gym")
    bot.add_todo("Renew passport")
    conn = bot.db()
    conn.execute("INSERT INTO daily_log VALUES (1, '2026-08-19', 'done', 'x')")
    conn.execute(
        "UPDATE todos SET status='done', completed_ts='2026-08-19T10:00:00' WHERE id=1"
    )
    conn.commit()
    conn.close()
    update = FakeUpdate("owner")
    await bot.history_cmd(update, FakeContext())
    text = update.message.replies[0]
    assert "2026-08-19" in text
    assert "Gym" in text
    assert "to-do done" in text


async def test_add_daily_via_conversation():
    fresh()
    update = FakeUpdate("owner")
    ctx = FakeContext()
    state = await bot.add_start(update, ctx)
    assert state == bot.ADD_CHOOSE

    cb_update = FakeCbUpdate("add|daily")
    state = await bot.add_choose(cb_update, ctx)
    assert state == bot.ADD_NAME
    assert ctx.user_data["add_kind"] == "daily"

    name_update = FakeUpdate("owner", "Meditate")
    state = await bot.add_name(name_update, ctx)
    assert state == bot.ADD_MORE, "should offer to add another instead of ending"

    rows = bot.get_today_daily()
    assert any(name == "Meditate" for _, name, _ in rows), "daily task should be added"


async def test_add_another_loops_back_to_choose():
    fresh()
    ctx = FakeContext()
    cb_update = FakeCbUpdate("addagain|yes")
    state = await bot.add_more(cb_update, ctx)
    assert state == bot.ADD_CHOOSE
    labels = [btn.text for row in cb_update.callback_query.message.reply_markup.inline_keyboard for btn in row]
    assert any("Daily" in l for l in labels)


async def test_add_done_ends_conversation():
    fresh()
    ctx = FakeContext()
    cb_update = FakeCbUpdate("addagain|no")
    state = await bot.add_more(cb_update, ctx)
    assert state == bot.ConversationHandler.END


async def test_add_todo_via_conversation():
    fresh()
    ctx = FakeContext()
    cb_update = FakeCbUpdate("add|todo")
    await bot.add_choose(cb_update, ctx)
    name_update = FakeUpdate("owner", "Book dentist")
    await bot.add_name(name_update, ctx)
    todos = bot.get_open_todos()
    assert any(name == "Book dentist" for _, name, _ in todos)


async def test_delete_daily_keeps_history():
    fresh()
    bot.add_daily_task("Gym")
    bot.generate_today_rows()
    tid = bot.get_today_daily()[0][0]
    bot.toggle_daily(tid)  # mark done today, to prove history survives deletion

    ctx = FakeContext()
    type_update = FakeCbUpdate("del|daily")
    state = await bot.del_choose_type(type_update, ctx)
    assert state == bot.DEL_ITEM

    item_update = FakeCbUpdate(f"delitem|daily|{tid}")
    await bot.del_choose_item(item_update, ctx)

    confirm_update = FakeCbUpdate(f"delconfirm|daily|{tid}|yes")
    state = await bot.del_confirm(confirm_update, ctx)
    assert state == bot.DEL_MORE, "should offer to delete another instead of ending"

    assert bot.get_today_daily() == [], "deactivated task should drop off today's list"
    conn = bot.db()
    remaining = conn.execute("SELECT status FROM daily_log WHERE task_id=?", (tid,)).fetchall()
    conn.close()
    assert remaining == [("done",)], "history row must survive deletion"


async def test_delete_todo_removes_it():
    fresh()
    bot.add_todo("Renew passport")
    tid = bot.get_open_todos()[0][0]
    ctx = FakeContext()
    confirm_update = FakeCbUpdate(f"delconfirm|todo|{tid}|yes")
    await bot.del_confirm(confirm_update, ctx)
    assert bot.get_open_todos() == []


async def test_delete_confirm_no_keeps_item():
    fresh()
    bot.add_todo("Renew passport")
    tid = bot.get_open_todos()[0][0]
    ctx = FakeContext()
    confirm_update = FakeCbUpdate(f"delconfirm|todo|{tid}|no")
    await bot.del_confirm(confirm_update, ctx)
    assert len(bot.get_open_todos()) == 1, "cancelling delete must keep the item"


async def test_delete_another_loops_back_to_type_choice():
    fresh()
    ctx = FakeContext()
    cb_update = FakeCbUpdate("delagain|yes")
    state = await bot.del_more(cb_update, ctx)
    assert state == bot.DEL_TYPE


async def test_delete_done_ends_conversation():
    fresh()
    ctx = FakeContext()
    cb_update = FakeCbUpdate("delagain|no")
    state = await bot.del_more(cb_update, ctx)
    assert state == bot.ConversationHandler.END


async def test_startup_catchup_backfills():
    fresh()
    bot.add_daily_task("Gym")
    conn = bot.db()
    before = conn.execute("SELECT * FROM daily_log WHERE day=?", (bot.today(),)).fetchall()
    conn.close()
    assert before == [], "no daily_log rows should exist yet"

    await bot.startup_catchup(FakeContext())

    conn = bot.db()
    after = conn.execute("SELECT status FROM daily_log WHERE day=?", (bot.today(),)).fetchall()
    conn.close()
    assert after == [("pending",)], "startup_catchup should backfill today's row"


async def test_send_reminder_respects_missing_chat_id():
    fresh()
    bot.CHAT_ID = ""
    ctx = FakeContext()
    await bot.send_reminder(ctx, "hi")
    assert ctx.bot.sent == [], "must not send when CHAT_ID unset"
    bot.CHAT_ID = "owner"


async def test_morning_job_sends_keyboard_with_tasks():
    fresh()
    bot.add_daily_task("Gym")
    bot.add_todo("Renew passport")
    ctx = FakeContext()
    await bot.morning_job(ctx)
    assert len(ctx.bot.sent) == 1
    markup = ctx.bot.sent[0].reply_markup
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert any("Gym" in l for l in labels)
    assert any("Renew passport" in l for l in labels)


async def test_toggle_button_updates_keyboard():
    fresh()
    bot.add_daily_task("Gym")
    bot.generate_today_rows()
    tid = bot.get_today_daily()[0][0]
    cb_update = FakeCbUpdate(f"tgl|d|{tid}")
    await bot.on_button(cb_update, FakeContext())
    assert bot.get_today_daily()[0][2] == "done"
    markup = cb_update.callback_query.message.reply_markup
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert any(l.startswith("✅ Gym") for l in labels)


async def test_noop_button_does_nothing():
    fresh()
    cb_update = FakeCbUpdate("noop|0")
    await bot.on_button(cb_update, FakeContext())  # should not raise


def _seed_full_day(task_id, day, status="done"):
    conn = bot.db()
    conn.execute("INSERT INTO daily_log VALUES (?, ?, ?, ?)", (task_id, day, status, "x"))
    conn.commit()
    conn.close()


async def test_daily_streak_counts_consecutive_done_days():
    fresh()
    bot.add_daily_task("Gym")
    yesterday = (datetime.now(bot.TIMEZONE) - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_ago = (datetime.now(bot.TIMEZONE) - timedelta(days=2)).strftime("%Y-%m-%d")
    _seed_full_day(1, yesterday, "done")
    _seed_full_day(1, two_days_ago, "done")
    assert bot.daily_streak() == 2


async def test_daily_streak_breaks_on_missed_day():
    fresh()
    bot.add_daily_task("Gym")
    yesterday = (datetime.now(bot.TIMEZONE) - timedelta(days=1)).strftime("%Y-%m-%d")
    three_days_ago = (datetime.now(bot.TIMEZONE) - timedelta(days=3)).strftime("%Y-%m-%d")
    _seed_full_day(1, yesterday, "done")
    _seed_full_day(1, three_days_ago, "done")  # gap at two_days_ago breaks the streak
    assert bot.daily_streak() == 1


async def test_daily_cmd_shows_streak():
    fresh()
    bot.add_daily_task("Gym")
    yesterday = (datetime.now(bot.TIMEZONE) - timedelta(days=1)).strftime("%Y-%m-%d")
    _seed_full_day(1, yesterday, "done")
    update = FakeUpdate("owner")
    await bot.daily_cmd(update, FakeContext())
    assert "Streak (through yesterday): 1 day" in update.message.replies[0]


async def test_recap_job_reports_progress_and_streak():
    fresh()
    bot.add_daily_task("Gym")
    bot.add_daily_task("Read")
    bot.add_todo("Renew passport")
    bot.generate_today_rows()
    rows = bot.get_today_daily()
    bot.toggle_daily(rows[0][0])  # only 1 of 2 done today
    todo_id = bot.get_open_todos()[0][0]
    bot.toggle_todo(todo_id)

    ctx = FakeContext()
    await bot.recap_job(ctx)
    assert len(ctx.bot.sent) == 1
    text = ctx.bot.sent[0].text
    assert "1/2 done" in text
    assert "Read" in text  # the missed one is named
    assert "Renew passport" in text
    assert "Streak: 0 day" in text  # not a full day, so today doesn't count yet


async def test_recap_job_quiet_day_skips_zero_over_zero():
    fresh()
    ctx = FakeContext()
    await bot.recap_job(ctx)
    assert len(ctx.bot.sent) == 1
    text = ctx.bot.sent[0].text
    assert "0/0" not in text
    assert "Quiet day" in text


async def test_recap_job_full_day_counts_toward_streak():
    fresh()
    bot.add_daily_task("Gym")
    bot.generate_today_rows()
    bot.toggle_daily(1)  # complete the only daily task today
    ctx = FakeContext()
    await bot.recap_job(ctx)
    assert "Streak: 1 day" in ctx.bot.sent[0].text


async def test_extract_tasks_parses_and_defaults_bad_type_to_todo():
    fresh()
    bot.client = FakeOpenAIClient(
        transcript_text="unused here",
        tasks_json_content=json.dumps(
            {"tasks": [{"name": "Gym", "type": "daily"}, {"name": "Renew passport", "type": "weird"}]}
        ),
    )
    items = await bot.extract_tasks("go to the gym every day and renew my passport")
    assert items == [
        {"name": "Gym", "type": "daily"},
        {"name": "Renew passport", "type": "todo"},
    ]


async def test_extract_tasks_handles_malformed_json():
    fresh()
    bot.client = FakeOpenAIClient(transcript_text="unused", tasks_json_content="not json")
    items = await bot.extract_tasks("blah")
    assert items == []


async def test_on_voice_disabled_without_client():
    fresh()
    update = FakeUpdate("owner", voice=FakeVoice())
    await bot.on_voice(update, FakeContext())
    assert "isn't set up" in update.message.replies[0]


async def test_on_voice_full_flow_builds_review():
    fresh()
    bot.client = FakeOpenAIClient(
        transcript_text="gym daily and renew my passport",
        tasks_json_content=json.dumps(
            {"tasks": [{"name": "Gym", "type": "daily"}, {"name": "Renew passport", "type": "todo"}]}
        ),
    )
    update = FakeUpdate("owner", voice=FakeVoice())
    ctx = FakeContext()
    await bot.on_voice(update, ctx)

    assert "Heard" in update.message.replies[0]
    assert ctx.user_data["voice_pending"] == [
        {"name": "Gym", "type": "daily"},
        {"name": "Renew passport", "type": "todo"},
    ]
    labels = [btn.text for row in update.message.reply_markup.inline_keyboard for btn in row]
    assert any("Gym" in l for l in labels)
    assert any("Confirm" in l for l in labels)


async def test_on_voice_no_tasks_found():
    fresh()
    bot.client = FakeOpenAIClient(transcript_text="just rambling", tasks_json_content='{"tasks": []}')
    update = FakeUpdate("owner", voice=FakeVoice())
    await bot.on_voice(update, FakeContext())
    assert "No tasks" in update.message.replies[0]


async def test_voice_review_flip_toggles_type():
    fresh()
    ctx = FakeContext()
    ctx.user_data["voice_pending"] = [{"name": "Gym", "type": "daily"}]
    cb_update = FakeCbUpdate("vc|flip|0")
    await bot.on_button(cb_update, ctx)
    assert ctx.user_data["voice_pending"][0]["type"] == "todo"


async def test_voice_review_confirm_adds_tasks():
    fresh()
    ctx = FakeContext()
    ctx.user_data["voice_pending"] = [
        {"name": "Gym", "type": "daily"},
        {"name": "Renew passport", "type": "todo"},
    ]
    cb_update = FakeCbUpdate("vc|confirm")
    await bot.on_button(cb_update, ctx)
    assert "voice_pending" not in ctx.user_data
    assert any(name == "Gym" for _, name, _ in bot.get_today_daily())
    assert any(name == "Renew passport" for _, name, _ in bot.get_open_todos())


async def test_voice_review_cancel_discards():
    fresh()
    ctx = FakeContext()
    ctx.user_data["voice_pending"] = [{"name": "Gym", "type": "daily"}]
    cb_update = FakeCbUpdate("vc|cancel")
    await bot.on_button(cb_update, ctx)
    assert "voice_pending" not in ctx.user_data
    assert bot.get_today_daily() == []


async def test_voice_review_expired_state_handled():
    fresh()
    cb_update = FakeCbUpdate("vc|confirm")
    await bot.on_button(cb_update, FakeContext())  # no voice_pending set — should not raise
    assert "expired" in cb_update.callback_query.message.text


async def test_on_voice_transcribe_failure_replies_with_error():
    fresh()
    bot.client = FakeOpenAIClient(transcript_text="unused", tasks_json_content="{}")
    bot.client.audio.transcriptions = FakeFailingAPI()
    update = FakeUpdate("owner", voice=FakeVoice())
    await bot.on_voice(update, FakeContext())
    assert "Couldn't process that voice note" in update.message.replies[0]


async def test_on_voice_extract_failure_replies_with_error():
    fresh()
    bot.client = FakeOpenAIClient(transcript_text="gym daily", tasks_json_content="{}")
    bot.client.chat.completions = FakeFailingAPI()
    update = FakeUpdate("owner", voice=FakeVoice())
    await bot.on_voice(update, FakeContext())
    reply = update.message.replies[0]
    assert 'Heard: "gym daily"' in reply
    assert "Couldn't turn that into tasks" in reply


async def test_on_button_unrecognized_callback_replies_instead_of_silence():
    fresh()
    cb_update = FakeCbUpdate("mystery|123")
    await bot.on_button(cb_update, FakeContext())
    assert "expired" in cb_update.callback_query.message.text


async def test_fallback_text_replies_instead_of_silence():
    fresh()
    update = FakeUpdate("owner", "some random stray message")
    await bot.fallback_text(update, FakeContext())
    assert "Not sure what to do with that" in update.message.replies[0]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def main():
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and asyncio.iscoroutinefunction(obj)
    ]
    passed = 0
    for name, fn in tests:
        try:
            asyncio.run(fn())
            print(f"PASS  {name}")
            passed += 1
        except AssertionError as e:
            print(f"FAIL  {name}: {e}")
        except Exception as e:  # noqa: BLE001
            print(f"ERROR {name}: {e!r}")
    print(f"\n{passed}/{len(tests)} passed")
    if os.path.exists(bot.DB_FILE):
        os.remove(bot.DB_FILE)
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
