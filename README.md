# Dolmetscher

Live subtitles for your Discord voice chat, translated, on top of your game.

Your friends speak German (or Greek, French, anything Whisper knows) and you read English, with each friend's name and color, while you play. Everything runs on your own PC: nothing anyone says is saved, uploaded or sold.


## Download and start

1. Download `Dolmetscher-<version>-windows.zip` from the [Releases page](https://github.com/TsoupeisEleftherios/QuickTalk/releases).
2. Unzip it anywhere you like, for example `Documents\Dolmetscher`.
3. Double-click **Dolmetscher.exe**. No Python, no install, no admin rights.

The first start downloads the speech model (once, a few hundred MB) and opens the settings window. Pick your friends' language and yours on **Basics** and click **Save**. From then on only the subtitles are on screen, and Dolmetscher sits in the hidden icons next to the clock.

Windows may show "Windows protected your PC" the first time, because the exe isn't code-signed. Click **More info > Run anyway**. The exe is built by GitHub from the code in this repository (see the Actions tab), and each release has a SHA-256 file next to the zip.

**NVIDIA graphics card?** Settings > Basics > **Add GPU support**. It downloads NVIDIA's libraries once (about 1.3 GB, checked before use) into the `gpu` folder. Subtitles get several times faster.

## Show who is talking (5 minutes, once)

Discord only tells apps you own who is speaking, so you create a free, private Discord app once. It is not a bot, never joins your calls and can't read messages. Only you do this, your friends don't need to do anything.

Tray icon > **Settings** > **Discord names**, then follow the 5 steps on screen:

1. **Create your Discord app.** Click *Open Discord Developer Portal*, log in with your normal Discord account, click **New Application**, type any name, tick the box, click **Create**.
2. **Copy the Client ID.** In Discord's left menu click **OAuth2**. Under **Client information** click **Copy** below Client ID. In Dolmetscher click **Paste**.
3. **Copy the Client Secret.** Same page: **Reset Secret**, **Yes, do it!**, **Copy**. In Dolmetscher click **Paste**. It's stored encrypted with your Windows account, never in a file.
4. **Add the redirect.** Same page, **Redirects** > **Add Redirect**. In Dolmetscher click **Copy**, paste it into Discord's field (`http://localhost`), then **Save Changes** at the bottom of Discord's page.
5. **Connect.** Keep the Discord app open and click **Connect**. Discord asks once: click **Authorize**.

Leave everything else in the Developer Portal alone: no bot, no token, no intents, no install link. Discord's Authorize window appears at most once. If something is wrong, the Discord names tab says exactly which step to redo.

## Made for gaming

- **Lines grow while they talk.** Long talk is cut at short pauses (a breath) about every 2.5 seconds and each piece is added to that friend's line as soon as it's ready. Text already on screen never changes.
- **Friend colors.** Every friend gets their own color, remembered by Discord ID. Change colors, short names and languages on the **Friends** tab.
- **Don't translate someone.** Discord names tab > *In your voice channel now*: untick a music bot or a friend who speaks your language. They're skipped before any GPU work.
- **Game mode.** When a game is in front (fullscreen or borderless), Dolmetscher switches to a lighter speech model, and back to the accurate one on the desktop. Windowed games: add their `.exe` name in Settings > Advanced.
- **GPU memory freed when idle.** When you leave the voice channel, pause, or nobody talks for 3 minutes, the model moves off the GPU. It comes back by itself in a fraction of a second.
- **Missed a line?** Ctrl+Alt+R shows the last 3 again. Tray > **Recent subtitles** shows the last 40 (kept in memory only).
- **Word fixes.** Settings > Advanced > Word fixes: `wrong = right`, one per line, for words it keeps getting wrong.
- **Position.** Bottom, top, or any corner, so subtitles stay clear of your map, chat or health bar.
- **Low priority.** Windows gives your game the CPU first. The subtitle window shrinks to the text and disappears completely when there's nothing to show.
- **Fullscreen.** Works in borderless, windowed, and the "fullscreen" most DirectX 11/12 games really run as. True exclusive fullscreen hides every other window (Dolmetscher tells you): switch the game to borderless, or open the optional browser view on a second screen or your phone.

## Hotkeys

| Keys | What |
|---|---|
| Ctrl+Alt+H | Show / hide subtitles |
| Ctrl+Alt+P | Pause / resume translating (also frees GPU memory) |
| Ctrl+Alt+R | Show the last 3 lines again |
| Ctrl+Alt+M | Mute whoever spoke last (not translated anymore) |
| Ctrl+Alt+U | Undo those mutes |
| Ctrl+Alt+PageUp / PageDown | Subtitles bigger / smaller |
| Ctrl+Alt+Home / End | Names bigger / smaller |
| Ctrl+Alt+Q | Quit |

They work while you play, also when the game runs as administrator, and Dolmetscher never sees any other key you press. Change them in Settings > Advanced.

## Speed and accuracy

Settings > Basics shows live which model runs and how quickly subtitles appear after someone pauses.

- **Quality**: Automatic uses *Accurate* on an NVIDIA GPU and *Light* on the CPU. Game stutters: pick **Light** (about 3x less GPU work). Too many misheard words: pick **Maximum** (best German, about 2x the GPU work of Accurate).
- **Words to recognise** (Advanced): your friends' names, maps, game slang. Recognised much more often.
- **One language** in "My friends speak" is fastest. If they mix two, pick both.

## Updating

Dolmetscher checks GitHub once a day and tells you when a new version is out (tray > **Update to ...**, or Settings > Advanced > Updates). It always asks first. It downloads the release zip, checks it against its SHA-256 file, swaps the program files and starts again. Your settings, friends, models and GPU files stay. The previous version is kept in `old-version` until the next update.

## Privacy and security

- Speech recognition and translation run on your PC. Nothing anyone says is saved: no recordings, no transcripts. `logs\errors.log` has technical errors only, never subtitle text.
- Discord: read-only (who speaks, names in your channel). Every other Discord command is refused in the code.
- No admin rights, no drivers, no services, no startup entries, nothing injected into games.
- Your Discord login and Client Secret are encrypted with your Windows account in `%APPDATA%\Dolmetscher`.
- Network use: the speech model download (once), GPU libraries (only if you ask), one update check a day (can be turned off), and DeepL only if you choose it as translator.

More in [SECURITY.md](SECURITY.md). Tell your friends you have live subtitles on. Nothing is recorded, but it's polite.

## What it puts on your PC

Everything lives in the Dolmetscher folder: `config.toml` (settings), `profiles` (remembered friends), `models`, `gpu`, `logs`, `old-version`. Outside it there is only the encrypted Discord login in `%APPDATA%\Dolmetscher`, the tray icon entry Windows remembers, and a firewall rule if you allowed phone access.

**Uninstall:** Settings > Advanced > **Uninstall Dolmetscher...** (or `Dolmetscher.exe --uninstall`). It shows the list, asks once, cancels the Discord login with Discord, removes the tray entry and firewall rule, and deletes the folder. Optional: delete your app in the Discord Developer Portal.

**Stuck?** Start Dolmetscher.exe again: it offers to close the copy that hangs. Quit in the tray always closes it, by force after 4 seconds if needed.

## Build it yourself

You need Windows and Python 3.12 from python.org.

```
git clone https://github.com/TsoupeisEleftherios/QuickTalk.git
cd QuickTalk
build.bat
```

`build.bat` runs the tests and makes `dist\Dolmetscher\Dolmetscher.exe` plus a zip. GitHub does the same on every push (Actions tab), and a tag like `v0.5.0` publishes a release.

Run from source without building:

```
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pythonw -m dolmetscher
```

Tests: `.venv\Scripts\pip install -r requirements-dev.txt` then `.venv\Scripts\python -m pytest tests`.

## How it works

```
Discord app audio (only Discord's sound) ──► ring buffer
Discord's local API: "Jonas started / stopped speaking" ──► cut exactly that audio, cut long talk at pauses
faster-whisper (Whisper on your GPU or CPU) ──► German speech straight to English text
your word fixes, friend colors and names ──► the line on screen
```

| File | What |
|---|---|
| `dolmetscher/runner.py` | the app: tray, subtitles, hotkeys, settings, updates |
| `dolmetscher/app.py` | the engine: audio, Discord, game mode, GPU memory |
| `dolmetscher/segmenter.py` | who said what, cuts at pauses |
| `dolmetscher/pipeline.py` | speech to subtitle, growing lines, word fixes |
| `dolmetscher/stt.py` | faster-whisper, parking and switching models |
| `dolmetscher/discord_rpc.py` | Discord local API, read-only, encrypted login |
| `dolmetscher/overlay.py` | the click-through subtitle window |
| `dolmetscher/gui.py` | settings and recent subtitles windows |
| `dolmetscher/gaming.py` | is a game in front? |
| `dolmetscher/updater.py`, `gpu_install.py`, `uninstall.py` | updates, GPU support, uninstall |
| `packaging/` | the PyInstaller recipe for Dolmetscher.exe |

Experimental voice replies (press a key, speak, your words are translated and spoken into Discord) are only in the source version: `pip install -r requirements-voice.txt`, then `[speak] enabled = true` in config.toml.

## License

MIT, see [LICENSE](LICENSE). Third-party parts are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
