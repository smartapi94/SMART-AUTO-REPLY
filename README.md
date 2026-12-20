# SMART BOY Fun Bot

A Telegram group companion inspired by Botyan-style conversational bots.

## Features
- AI conversation in private chats; in groups when mentioned, replied to, or occasionally when the chat is active.
- Truth or Dare, Rock-Paper-Scissors, dice, coin flip and slots.
- Virtual coins and daily rewards.
- Welcome messages, keyword replies and sticker memory.
- Owner controls for chatbot, welcome text and keyword replies.
- Public self-service bot cloning: users verify their own BotFather token in private chat; each clone runs as a separate bot worker.
- Clone tokens are encrypted at rest with Fernet; configure `CLONE_ENCRYPTION_KEY` before enabling clones.

## Railway setup
Keep your existing Railway variables and set:
- `BOT_TOKEN`
- `OWNER_ID`
- `MONGO_URI`
- `SMART_CHAT_API_URL`
- `SMART_CHAT_API_KEY`
- `CLONE_ENCRYPTION_KEY` (Fernet key; required for clone token encryption)

Deploy with the included Dockerfile. Only one replica should poll the Telegram bot token.

## Commands
`/start`, `/help`, `/truth`, `/dare`, `/rps rock`, `/roll`, `/coinflip`, `/daily`, `/balance`, `/slots 50`
Owner: `/chatbot on|off`, `/setwelcome text`, `/addkeyword word | reply`, `/delkeyword word`, `/addsticker`

Clone users: `/clone`, `/cancelclone`, `/myclone`, `/deleteclone BOT_USERNAME`

## Credits
This is a clean SMART BOY implementation inspired by the feature set of [Botyan](https://github.com/TheAndreyZakharov/Botyan). Botyan is licensed under Apache-2.0; this repository does not copy its source files. See the upstream project for its license and original credits.
