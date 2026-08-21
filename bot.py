"""
TaskBot — a personal Telegram bot that sends a daily task list and 3-hourly
reminders (9am, 12pm, 3pm, 6pm, 9pm London time), with two kinds of items:

  - Daily tasks: a fixed list you add/delete from. A fresh pending row is
    generated each day; history is kept so /daily can show, per task, what
    percentage of days it's been completed, plus a running streak.
  - To-dos: persistent items that stay on the list (across days) until
    you mark them done.

Every item in a reminder is a tap-to-toggle button, freely reversible.
A 10pm recap message sums up the day and reports the current streak.
"""

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    PicklePersistence,
    filters,
)

HERE = Path(__file__).resolve().parent
DB_FILE = Path(os.environ.get("TASKBOT_DB") or HERE / "taskbot.db")
TIMEZONE = ZoneInfo("Europe/London")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

TASK_HOURS = [9, 12, 15, 18, 21]  # 9am, 12pm, 3pm, 6pm, 9pm
RECAP_HOUR = 22  # 10pm day recap + streak update, after the last reminder

ADD_CHOOSE, ADD_NAME, ADD_MORE = range(3)
DEL_TYPE, DEL_ITEM, DEL_MORE = range(3)

# None when OPENAI_API_KEY isn't set — voice add just stays disabled.
client = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

TASK_EXTRACT_PROMPT = (
    'You extract tasks from a voice-note transcript for a personal task bot. '
    'Each task name must be SHORT (2-4 words, title case, like a button label) — '
    'e.g. "go to the gym every single day" becomes "Gym", not the full sentence. '
    'Classify each as "daily" (a recurring habit) or "todo" (a one-off thing). '
    'Default to "todo" if unclear. '
    'Return strict JSON: {"tasks": [{"name": str, "type": "daily"|"todo"}, ...]}. '
    'If there are no tasks, return {"tasks": []}.'
)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

def db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS daily_tasks "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, active INTEGER DEFAULT 1, created_ts TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS daily_log "
        "(task_id INTEGER, day TEXT, status TEXT, completed_ts TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS todos "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, status TEXT, created_ts TEXT, completed_ts TEXT)"
    )
    return conn


def now_iso():
    return datetime.now(TIMEZONE).isoformat()


def today():
    return datetime.now(TIMEZONE).strftime("%Y-%m-%d")


def generate_today_rows():
    """Idempotent: ensure every active daily task has a pending row for today."""
    conn = db()
    d = today()
    active_ids = [r[0] for r in conn.execute("SELECT id FROM daily_tasks WHERE active=1").fetchall()]
    existing = {r[0] for r in conn.execute("SELECT task_id FROM daily_log WHERE day=?", (d,)).fetchall()}
    for tid in active_ids:
        if tid not in existing:
            conn.execute("INSERT INTO daily_log VALUES (?,?,?,?)", (tid, d, "pending", None))
    conn.commit()
    conn.close()


def get_today_daily():
    conn = db()
    rows = conn.execute(
        "SELECT dt.id, dt.name, COALESCE(dl.status, 'pending') "
        "FROM daily_tasks dt LEFT JOIN daily_log dl ON dl.task_id = dt.id AND dl.day = ? "
        "WHERE dt.active = 1 ORDER BY dt.id",
        (today(),),
    ).fetchall()
    conn.close()
    return rows


def get_open_todos():
    conn = db()
    rows = conn.execute(
        "SELECT id, name, status FROM todos "
        "WHERE status = 'pending' OR (status = 'done' AND substr(completed_ts, 1, 10) = ?) "
        "ORDER BY id",
        (today(),),
    ).fetchall()
    conn.close()
    return rows


def toggle_daily(task_id):
    conn = db()
    d = today()
    row = conn.execute("SELECT status FROM daily_log WHERE task_id=? AND day=?", (task_id, d)).fetchone()
    if row is None:
        conn.execute("INSERT INTO daily_log VALUES (?,?,?,?)", (task_id, d, "done", now_iso()))
    else:
        new_status = "pending" if row[0] == "done" else "done"
        ts = now_iso() if new_status == "done" else None
        conn.execute(
            "UPDATE daily_log SET status=?, completed_ts=? WHERE task_id=? AND day=?",
            (new_status, ts, task_id, d),
        )
    conn.commit()
    conn.close()


def toggle_todo(todo_id):
    conn = db()
    row = conn.execute("SELECT status FROM todos WHERE id=?", (todo_id,)).fetchone()
    if row is None:
        conn.close()
        return
    new_status = "pending" if row[0] == "done" else "done"
    ts = now_iso() if new_status == "done" else None
    conn.execute("UPDATE todos SET status=?, completed_ts=? WHERE id=?", (new_status, ts, todo_id))
    conn.commit()
    conn.close()


def add_daily_task(name):
    conn = db()
    conn.execute("INSERT INTO daily_tasks (name, active, created_ts) VALUES (?, 1, ?)", (name, now_iso()))
    conn.commit()
    conn.close()


def add_todo(name):
    conn = db()
    conn.execute(
        "INSERT INTO todos (name, status, created_ts, completed_ts) VALUES (?, 'pending', ?, NULL)",
        (name, now_iso()),
    )
    conn.commit()
    conn.close()


def delete_daily_task(task_id):
    """Deactivate, don't delete — keeps daily_log history for /daily and /history."""
    conn = db()
    conn.execute("UPDATE daily_tasks SET active=0 WHERE id=?", (task_id,))
    conn.commit()
    conn.close()


def delete_todo(todo_id):
    conn = db()
    conn.execute("DELETE FROM todos WHERE id=?", (todo_id,))
    conn.commit()
    conn.close()


def daily_streak():
    """Consecutive fully-completed days, ending yesterday (today isn't judged until recap)."""
    conn = db()
    cursor = datetime.now(TIMEZONE).date() - timedelta(days=1)
    streak = 0
    while True:
        rows = conn.execute("SELECT status FROM daily_log WHERE day=?", (cursor.strftime("%Y-%m-%d"),)).fetchall()
        if not rows or any(status != "done" for (status,) in rows):
            break
        streak += 1
        cursor -= timedelta(days=1)
    conn.close()
    return streak


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def build_keyboard():
    daily = get_today_daily()
    todos = get_open_todos()
    rows = []
    if daily:
        rows.append([InlineKeyboardButton("— 📅 Daily —", callback_data="noop|0")])
        for tid, name, status in daily:
            mark = "✅" if status == "done" else "⬜"
            rows.append([InlineKeyboardButton(f"{mark} {name}", callback_data=f"tgl|d|{tid}")])
    if todos:
        rows.append([InlineKeyboardButton("— 📝 To-do —", callback_data="noop|0")])
        for tid, name, status in todos:
            mark = "✅" if status == "done" else "⬜"
            rows.append([InlineKeyboardButton(f"{mark} {name}", callback_data=f"tgl|t|{tid}")])
    if not rows:
        rows.append([InlineKeyboardButton("Nothing yet — try /add", callback_data="noop|0")])
    return InlineKeyboardMarkup(rows)


def build_voice_review_keyboard(items):
    rows = []
    for i, item in enumerate(items):
        tag = "📅" if item["type"] == "daily" else "📝"
        rows.append([InlineKeyboardButton(f"{tag} {item['name']} (tap to flip)", callback_data=f"vc|flip|{i}")])
    rows.append(
        [InlineKeyboardButton("✅ Confirm", callback_data="vc|confirm"),
         InlineKeyboardButton("🛑 Cancel", callback_data="vc|cancel")]
    )
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Voice add: transcribe -> extract tasks -> review -> confirm
# ---------------------------------------------------------------------------

async def transcribe(path):
    with open(path, "rb") as f:
        resp = await client.audio.transcriptions.create(model="whisper-1", file=f)
    return resp.text


async def extract_tasks(text):
    resp = await client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": TASK_EXTRACT_PROMPT},
            {"role": "user", "content": text},
        ],
    )
    try:
        raw_items = json.loads(resp.choices[0].message.content).get("tasks", [])
    except (json.JSONDecodeError, AttributeError):
        return []
    items = []
    for raw in raw_items:
        name = (raw.get("name") or "").strip()
        ttype = raw.get("type") if raw.get("type") in ("daily", "todo") else "todo"
        if name:
            items.append({"name": name, "type": ttype})
    return items


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if client is None:
        await update.message.reply_text("Voice add isn't set up (missing OPENAI_API_KEY) — use /add instead.")
        return

    voice = update.message.voice
    tmp_path = Path(tempfile.gettempdir()) / f"taskbot_voice_{voice.file_unique_id}.ogg"
    try:
        tg_file = await context.bot.get_file(voice.file_id)
        await tg_file.download_to_drive(tmp_path)
        text = await transcribe(tmp_path)
    except Exception as e:  # network/API hiccup — never leave the user without a reply
        print(f"voice transcribe failed: {e!r}")
        await update.message.reply_text("Couldn't process that voice note (a network hiccup) — try again, or use /add.")
        return
    finally:
        tmp_path.unlink(missing_ok=True)

    if not text.strip():
        await update.message.reply_text("Couldn't hear anything in that — try again?")
        return

    try:
        items = await extract_tasks(text)
    except Exception as e:
        print(f"voice extract_tasks failed: {e!r}")
        await update.message.reply_text(f'Heard: "{text}"\n\nCouldn\'t turn that into tasks — try /add instead.')
        return

    if not items:
        await update.message.reply_text(f'Heard: "{text}"\n\nNo tasks in that — try rephrasing, or use /add.')
        return

    context.user_data["voice_pending"] = items
    await update.message.reply_text(
        f'🎙️ Heard: "{text}"\n\nTap any to flip Daily/To-do, then Confirm:',
        reply_markup=build_voice_review_keyboard(items),
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"👋 TaskBot is running.\nYour chat id: {update.effective_chat.id}\n\n"
        "Get started with /add, or just send me a voice note describing your tasks. "
        "/help for everything else."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>Commands</b>\n"
        "/today — show today's list\n"
        "/daily — % completion per daily task\n"
        "/history — last 7 days\n"
        "/add — add a daily task or to-do\n"
        "/delete — remove a daily task or to-do\n"
        "/cancel — exit out of /add or /delete early\n"
        "🎙️ Send a voice note — I'll transcribe it and pull out tasks for you to confirm\n"
    )
    await update.message.reply_text(text, parse_mode="HTML")


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    generate_today_rows()
    await update.message.reply_text("📋 Today's list:", reply_markup=build_keyboard())


async def daily_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = db()
    tasks = conn.execute("SELECT id, name FROM daily_tasks WHERE active=1 ORDER BY id").fetchall()
    streak = daily_streak()
    lines = [
        f"🔥 Streak (through yesterday): {streak} day{'s' if streak != 1 else ''}",
        "",
        "<b>Daily task history</b>",
    ]
    if not tasks:
        lines.append("No daily tasks yet — add one with /add.")
    for tid, name in tasks:
        total = conn.execute("SELECT COUNT(*) FROM daily_log WHERE task_id=?", (tid,)).fetchone()[0]
        done = conn.execute(
            "SELECT COUNT(*) FROM daily_log WHERE task_id=? AND status='done'", (tid,)
        ).fetchone()[0]
        pct = round(100 * done / total) if total else 0
        lines.append(f"{name} — {pct}% ({done}/{total} days)")
    conn.close()
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = db()
    days = [(datetime.now(TIMEZONE) - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    lines = ["<b>Last 7 days</b>"]
    for d in days:
        daily_rows = conn.execute(
            "SELECT dt.name, dl.status FROM daily_log dl "
            "JOIN daily_tasks dt ON dt.id = dl.task_id WHERE dl.day=? ORDER BY dt.id",
            (d,),
        ).fetchall()
        done_todos = conn.execute(
            "SELECT name FROM todos WHERE status='done' AND substr(completed_ts, 1, 10)=?", (d,)
        ).fetchall()
        if not daily_rows and not done_todos:
            continue
        parts = []
        if daily_rows:
            parts.append(", ".join(f"{n} {'✅' if s == 'done' else '❌'}" for n, s in daily_rows))
        if done_todos:
            parts.append("to-do done: " + ", ".join(n for (n,) in done_todos))
        lines.append(f"<b>{d}</b>: " + " | ".join(parts))
    conn.close()
    if len(lines) == 1:
        lines.append("No history yet.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# /add conversation
# ---------------------------------------------------------------------------

def add_choice_keyboard():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📅 Daily task", callback_data="add|daily"),
          InlineKeyboardButton("📝 To-do", callback_data="add|todo")]]
    )


async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("What do you want to add?", reply_markup=add_choice_keyboard())
    return ADD_CHOOSE


async def add_choose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, kind = query.data.split("|")
    context.user_data["add_kind"] = kind
    label = "daily task" if kind == "daily" else "to-do"
    await query.edit_message_text(f"Send me the name of the new {label} (or /cancel).")
    return ADD_NAME


async def add_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Name can't be empty — try again, or /cancel.")
        return ADD_NAME
    kind = context.user_data.get("add_kind")
    if kind == "daily":
        add_daily_task(name)
    else:
        add_todo(name)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("➕ Add another", callback_data="addagain|yes"),
          InlineKeyboardButton("✅ Done", callback_data="addagain|no")]]
    )
    await update.message.reply_text(f'✅ Added "{name}". Add another?', reply_markup=kb)
    return ADD_MORE


async def add_more(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, choice = query.data.split("|")
    if choice == "no":
        await query.edit_message_text("All set! Use /today anytime to see your list.")
        return ConversationHandler.END
    await query.edit_message_text("What do you want to add?", reply_markup=add_choice_keyboard())
    return ADD_CHOOSE


add_conv = ConversationHandler(
    entry_points=[CommandHandler("add", add_start)],
    states={
        ADD_CHOOSE: [CallbackQueryHandler(add_choose, pattern=r"^add\|")],
        ADD_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_name)],
        ADD_MORE: [CallbackQueryHandler(add_more, pattern=r"^addagain\|")],
    },
    fallbacks=[CommandHandler("cancel", cancel_cmd)],
    persistent=True,
    name="add_conv",
)


# ---------------------------------------------------------------------------
# /delete conversation
# ---------------------------------------------------------------------------

def del_type_keyboard():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📅 Daily task", callback_data="del|daily"),
          InlineKeyboardButton("📝 To-do", callback_data="del|todo")]]
    )


async def del_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Delete which kind of item?", reply_markup=del_type_keyboard())
    return DEL_TYPE


async def del_choose_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, kind = query.data.split("|")
    conn = db()
    if kind == "daily":
        items = conn.execute("SELECT id, name FROM daily_tasks WHERE active=1 ORDER BY id").fetchall()
    else:
        items = conn.execute("SELECT id, name FROM todos ORDER BY id").fetchall()
    conn.close()
    if not items:
        await query.edit_message_text("Nothing to delete there.")
        return ConversationHandler.END
    rows = [[InlineKeyboardButton(name, callback_data=f"delitem|{kind}|{tid}")] for tid, name in items]
    await query.edit_message_text("Which one?", reply_markup=InlineKeyboardMarkup(rows))
    return DEL_ITEM


async def del_choose_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, kind, id_str = query.data.split("|")
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Yes, delete", callback_data=f"delconfirm|{kind}|{id_str}|yes"),
          InlineKeyboardButton("🛑 Cancel", callback_data=f"delconfirm|{kind}|{id_str}|no")]]
    )
    await query.edit_message_text("⚠️ Delete this? Can't be undone.", reply_markup=kb)
    return DEL_ITEM


async def del_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, kind, id_str, action = query.data.split("|")
    if action == "yes":
        if kind == "daily":
            delete_daily_task(int(id_str))
        else:
            delete_todo(int(id_str))
        result_text = "🗑️ Deleted."
    else:
        result_text = "👍 Cancelled — nothing deleted."
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🗑️ Delete another", callback_data="delagain|yes"),
          InlineKeyboardButton("✅ Done", callback_data="delagain|no")]]
    )
    await query.edit_message_text(f"{result_text}\n\nDelete something else?", reply_markup=kb)
    return DEL_MORE


async def del_more(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, choice = query.data.split("|")
    if choice == "no":
        await query.edit_message_text("All set!")
        return ConversationHandler.END
    await query.edit_message_text("Delete which kind of item?", reply_markup=del_type_keyboard())
    return DEL_TYPE


del_conv = ConversationHandler(
    entry_points=[CommandHandler("delete", del_start)],
    states={
        DEL_TYPE: [CallbackQueryHandler(del_choose_type, pattern=r"^del\|")],
        DEL_ITEM: [
            CallbackQueryHandler(del_choose_item, pattern=r"^delitem\|"),
            CallbackQueryHandler(del_confirm, pattern=r"^delconfirm\|"),
        ],
        DEL_MORE: [CallbackQueryHandler(del_more, pattern=r"^delagain\|")],
    },
    fallbacks=[CommandHandler("cancel", cancel_cmd)],
    persistent=True,
    name="del_conv",
)


# ---------------------------------------------------------------------------
# Toggle buttons (outside any conversation)
# ---------------------------------------------------------------------------

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split("|")
    kind = parts[0]

    if kind == "noop":
        return

    if kind == "tgl":
        _, ttype, id_str = parts
        if ttype == "d":
            toggle_daily(int(id_str))
        else:
            toggle_todo(int(id_str))
        await query.edit_message_reply_markup(reply_markup=build_keyboard())
        return

    if kind == "vc":
        action = parts[1]
        items = context.user_data.get("voice_pending")
        if items is None:
            await query.edit_message_text("This voice review expired — send the voice note again.")
            return
        if action == "flip":
            idx = int(parts[2])
            items[idx]["type"] = "todo" if items[idx]["type"] == "daily" else "daily"
            await query.edit_message_reply_markup(reply_markup=build_voice_review_keyboard(items))
        elif action == "confirm":
            for item in items:
                if item["type"] == "daily":
                    add_daily_task(item["name"])
                else:
                    add_todo(item["name"])
            context.user_data.pop("voice_pending", None)
            await query.edit_message_text(f"✅ Added {len(items)} task(s).")
        else:  # cancel
            context.user_data.pop("voice_pending", None)
            await query.edit_message_text("👍 Cancelled — nothing added.")
        return

    # Unrecognized callback — e.g. a stale button tapped after a restart wiped
    # the /add or /delete conversation state. Never leave a tap with no reply.
    await query.edit_message_text("That button's expired — try the command again.")


async def fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Catches any text that isn't a command and isn't part of an active /add or
    /delete conversation, so a stray message never gets silently dropped."""
    await update.message.reply_text(
        "Not sure what to do with that — /help for commands, /add to add a task, or send a voice note."
    )


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

async def send_reminder(context: ContextTypes.DEFAULT_TYPE, header: str):
    if not CHAT_ID:
        return
    generate_today_rows()
    await context.bot.send_message(CHAT_ID, header, reply_markup=build_keyboard())


async def morning_job(context: ContextTypes.DEFAULT_TYPE):
    await send_reminder(context, "🌞 Good morning! Here's today's list:")


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    await send_reminder(context, "⏰ Reminder — here's where things stand:")


async def startup_catchup(context: ContextTypes.DEFAULT_TYPE):
    generate_today_rows()


async def recap_job(context: ContextTypes.DEFAULT_TYPE):
    if not CHAT_ID:
        return
    conn = db()
    d = today()
    daily_rows = conn.execute(
        "SELECT dt.name, dl.status FROM daily_log dl "
        "JOIN daily_tasks dt ON dt.id = dl.task_id WHERE dl.day=? ORDER BY dt.id",
        (d,),
    ).fetchall()
    done_todos = conn.execute(
        "SELECT name FROM todos WHERE status='done' AND substr(completed_ts, 1, 10)=?", (d,)
    ).fetchall()
    conn.close()

    done_count = sum(1 for _, status in daily_rows if status == "done")
    total = len(daily_rows)
    missed = [name for name, status in daily_rows if status != "done"]

    if total == 0 and not done_todos:
        await context.bot.send_message(
            CHAT_ID, "🌙 Quiet day — nothing completed. Your list carries over to tomorrow."
        )
        return

    streak = daily_streak() + (1 if total and done_count == total else 0)

    lines = ["🌙 <b>Day recap</b>", f"Daily tasks: {done_count}/{total} done"]
    if missed:
        lines.append("Missed: " + ", ".join(missed))
    if done_todos:
        lines.append("To-dos done today: " + ", ".join(name for (name,) in done_todos))
    lines.append(f"🔥 Streak: {streak} day{'s' if streak != 1 else ''}")

    await context.bot.send_message(CHAT_ID, "\n".join(lines), parse_mode="HTML")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("Set TELEGRAM_TOKEN")

    # Same directory as the DB (a Railway volume in production), so an /add or
    # /delete in progress survives a redeploy instead of getting silently dropped.
    persistence = PicklePersistence(filepath=str(DB_FILE.parent / "taskbot_conv.pickle"))
    app = Application.builder().token(TELEGRAM_TOKEN).persistence(persistence).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("daily", daily_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(add_conv)
    app.add_handler(del_conv)
    app.add_handler(MessageHandler(filters.VOICE, on_voice))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, fallback_text))

    jq = app.job_queue
    jq.run_daily(morning_job, time=dtime(hour=TASK_HOURS[0], minute=0, tzinfo=TIMEZONE), name=f"slot-{TASK_HOURS[0]}")
    for h in TASK_HOURS[1:]:
        jq.run_daily(reminder_job, time=dtime(hour=h, minute=0, tzinfo=TIMEZONE), name=f"slot-{h}")
    jq.run_daily(recap_job, time=dtime(hour=RECAP_HOUR, minute=0, tzinfo=TIMEZONE), name="recap")
    jq.run_once(startup_catchup, when=5)

    print("Bot running.")
    app.run_polling()


if __name__ == "__main__":
    main()
