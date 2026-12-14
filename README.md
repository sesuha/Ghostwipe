# 👻 Ghostwipe

Erase your own Discord messages, only in the conversations you choose.

Ghostwipe reads the message IDs from your official Discord data package, lets you pick which DMs, group chats, threads or server channels to clean, and then deletes your messages there at a safe, rate-limited pace. Progress is kept in a local SQLite database, so you can stop and resume at any time.

## Features

- **You choose what goes.** Nothing is touched unless its conversation is in your selection.
- **Dry runs** show exactly what would be deleted before anything is.
- **Resumable.** Stop with Ctrl+C or a `STOP` file, then run it again to pick up where it left off.
- **Careful by default.** It respects rate limits, stops on auth, captcha or network problems, and never counts an ambiguous response as a deletion.
- **Gap fill** finds messages the data package missed.
- **Date filters** (`--before` / `--after`) and filters by kind (DM, group DM, thread, server).

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # then put your DISCORD_TOKEN in .env
```

## Usage

1. **Get your data.** In Discord, go to Settings → Data & Privacy → Request Data, and tick Messages.
2. **Import it.**
   ```powershell
   python ingest.py --inspect C:\path\to\package
   python ingest.py C:\path\to\package --expect-channels N --expect-messages M
   ```
3. **Pick conversations.**
   ```powershell
   python selection.py list
   python selection.py pick        # interactive picker
   python selection.py show
   ```
4. **Delete.**
   ```powershell
   python run.py --dry-run
   python run.py --limit 50
   python run.py
   ```
5. **Check progress** with `python report.py`.

Missed something? Run `python gapfill.py crawl`, then `python run.py --retry-channel ID`.

Any constant in `config.py` can be overridden in `.env`, for example `CLEANER_BASE_DELAY_S=2.0`.

## Tests

```powershell
python -m unittest discover -s tests -t .
```

## Disclaimer

Ghostwipe uses your user token, and automating a user account goes against Discord's Terms of Service. Use it at your own risk and only on your own account. Deleted messages can't be recovered. Never share your `.env` or your token.

## License

[MIT](LICENSE)
