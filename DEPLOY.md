# Deploying TaskBot 24/7

TaskBot is a Telegram polling bot: it must run on an always-on host so it can
send your morning list and 3-hourly reminders on schedule. Code lives on
GitHub; a host (Railway recommended) runs it.

## 1. Create the bot (once)
1. In Telegram, message **@BotFather** → `/newbot`.
2. Pick a name and a `@username`. BotFather gives you a **token** like `8123456:AAE...`.
   This token *is* the bot — keep it secret, never commit it. Use a **new** bot here,
   separate from PassQuiz's token.

## 2. Put the code on GitHub (once)
```bash
git init
git add .
git commit -m "TaskBot"
# create an empty repo on github.com, then:
git remote add origin https://github.com/<you>/taskbot.git
git branch -M main
git push -u origin main
```
`.gitignore` already keeps your `.env` and `*.db` out of the repo.

## 3. Deploy on Railway
1. Go to railway.app → **New Project** → **Deploy from GitHub repo** → pick the repo.
2. Railway auto-detects Python and uses the `Procfile` (`worker: python bot.py`).
3. **Variables** tab → add:
   - `TELEGRAM_TOKEN` = the BotFather token
   - `TASKBOT_DB` = `/data/taskbot.db`
4. **Volume**: add a volume mounted at `/data` so tasks/history survive restarts.
5. Deploy. Check the **Logs** tab — you should see `Bot running.`

## 4. Get your own chat id
1. With the bot running, open Telegram, find it by @username, and send **/start**.
2. The bot replies with your chat id. Put that number in `TELEGRAM_CHAT_ID`
   (Railway → Variables) and redeploy.
3. From then on you'll get the list every day at 9am, 12pm, 3pm, 6pm and 9pm
   (London time) — tap tasks to check them off, use /add and /delete to manage
   your lists.

## Updating later
Push to GitHub → Railway redeploys automatically.
