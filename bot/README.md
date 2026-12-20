# Kiwi Downloader

Use Python 3.11+, FFmpeg and FFprobe on PATH. Deploy the updated KiwiDL API and Instagram extractor first. Run one bot polling instance. Its SQLite data folder needs persistent storage.

1. Install dependencies with `python -m pip install -r requirements.txt`.
2. Copy `.env.example` to `.env` only on a fresh installation. Set BOT_TOKEN, numeric OWNER_ID, public HTTPS API_BASE and the matching API_KEY. Set INTERNAL_API_BASE to the same API or a trusted local instance. Both addresses must reach the same job store. Keep secrets, cookies, data and tmp private.
3. Run `python -m unittest test_bot` for offline tests, then `python bot.py`.
4. Add the bot to a private staff group with permission to send messages. From the owner account, send /setlogger there. The bot ignores other commands in that group except /unsetlogger. The saved destination overrides LOGGER_GROUP_ID. Use /unsetlogger to turn logging off. The logger batches activity, including IST timestamps, names, usernames, numeric IDs, chat titles, settings, request references, size when available, elapsed time and delivery outcomes. Restrict group access and inform users. It excludes media, message bodies, URLs and keys. Events can be dropped on overload, restart or Telegram failure.
5. Open /admin privately to set Support and Updates public usernames. Optional force join requires making the bot a channel administrator. Send off in the force join prompt to disable. Set OWNER_ID before enabling admin features. There is no public owner claim.

## User controls

- /start, /help and /settings for language, preferred quality and document delivery. File mode avoids Telegram video compression. Source and backend availability determine actual quality.
- Send up to five supported links at once. Single non-Shorts YouTube links prompt for quality in Auto. /file URL sends a document. Use /cancel to cancel jobs in this chat. The backend stops at the next cancellation checkpoint. A running external process may take longer.
- /trim 00:10 00:35 URL selects start and end. Clips are re-encoded. /extract URL requests MP3. /audio and /song identify music. /anime and /transcript (alias /tr) use the configured API. These tools use the source link.
- Instagram post albums are sent in groups of ten, up to twenty slides. File mode sends the ZIP. Single Telegram media IDs are cached for 24 hours. Button sessions expire after one hour or restart.
- Above 45 MiB use the temporary direct link or choose binary splitting up to 1 GiB. Anyone with the link can access the file while available. Keep it private. Join parts in order, for example on Windows in Command Prompt use `copy /b kiwi.mp4.001+kiwi.mp4.002 joined.mp4`. Include all parts. Large trimmed clips split automatically. Individual album slides above the limit require file mode.

## Staff

The owner can manage sudo accounts, maintenance, force join, rate limits, contact links and broadcasts. Broadcasts require a preview and confirmation. Only private users known to this installation are targeted. Use Stop broadcast to stop scheduling further sends. Sudo accounts can view stats and health and moderate ordinary users. Activity counts use the last 24 hours and download days use IST. Direct links are excluded from successful delivery counts. Error history stores the latest 50 error types.

Keep DATA_DIR backed up. Legacy JSON stats and sudo entries are imported on first start. Temporary media needs sufficient disk for three simultaneous jobs. Send only links you are allowed to download.
