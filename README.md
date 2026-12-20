# SMART BOY AUTO REPLY

Public multi-bot Telegram auto-reply manager. One Railway service runs the main bot and registered BotFather bots.

## Features
- Add/remove your own BotFather bot using `/addbot` in the manager bot.
- Per-bot welcome message, keyword replies, and promotional message controls.
- `/dashboard` and `/mybots` in the manager bot.
- String Session Generator button opens https://telegram.tools/session-string-generator. This project does not collect or store user-account sessions.
- Bot tokens are encrypted at rest using Fernet; never print tokens to logs.

## Deploy
1. Create a MongoDB database and get its connection URI.
2. Generate an encryption key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
3. Set `BOT_TOKEN`, `OWNER_ID`, `MONGO_URI`, and `ENCRYPTION_KEY` in Railway Variables.
4. Deploy this repository using the Dockerfile.
5. Open the manager bot and send `/start`.

## Commands
Manager bot: `/start`, `/addbot`, `/mybots`, `/removebot`, `/dashboard`.
Each connected bot: `/start`, `/setwelcome text`, `/addkeyword keyword | reply`, `/delkeyword keyword`, `/setpromo text`, `/promo_on`, `/promo_off`, `/help`.

Use only bots you own or are authorized to administer. Promotional messages should be opt-in, relevant, and rate-limited; do not send unsolicited bulk messages.
