# QuickTalk

Live subtitles for your Discord voice chat, translated, on top of your game.

Your friends speak German (or Greek, French, anything Whisper knows) and you read English, with each friend's name and color, while you play. Everything runs on your own PC: nothing anyone says is saved, uploaded or sold.

**QuickTalk is free and open source, and it stays free.** No ads, no account, no paid version, no features held back. If it makes your game nights better, a [sponsorship on GitHub](https://github.com/sponsors/TsoupeisEleftherios) is very much appreciated and helps me keep improving it. ♥


## Download and start

1. Download `QuickTalk-<version>-windows.zip` from the [Releases page](https://github.com/TsoupeisEleftherios/QuickTalk/releases).
2. Unzip it anywhere you like, for example `Documents\QuickTalk`.
3. Double-click **QuickTalk.exe**. No Python, no install, no admin rights.

The first start downloads the speech model (once, a few hundred MB) and opens the settings window. Pick your friends' language and yours on **Basics** and click **Save**. From then on only the subtitles are on screen, and QuickTalk sits in the hidden icons next to the clock.

Windows may show "Windows protected your PC" the first time, because the exe isn't code-signed. Click **More info > Run anyway**. The exe is built by GitHub from the code in this repository (see the Actions tab), and each release has a SHA-256 file next to the zip.

**NVIDIA graphics card?** Settings > Basics > **Add GPU support**. It downloads NVIDIA's libraries once (about 1.3 GB, checked before use) into the `gpu` folder. Subtitles get several times faster.

## Show who is talking (5 minutes, once)

Discord only tells apps you own who is speaking, so you create a free, private Discord app once. It is not a bot, never joins your calls and can't read messages. Only you do this, your friends don't need to do anything.

Tray icon > **Settings** > **Discord names**, then follow the 5 steps on screen:

1. **Create your Discord app.** Click *Open Discord Developer Portal*, log in with your normal Discord account, click **New Application**, type any name, tick the box, click **Create**.
2. **Copy the Client ID.** In Discord's left menu click **OAuth2**. Under **Client information** click **Copy** below Client ID. In QuickTalk click **Paste**.
3. **Copy the Client Secret.** Same page: **Reset Secret**, **Yes, do it!**, **Copy**. In QuickTalk click **Paste**. It's stored encrypted with your Windows account, never in a file.
4. **Add the redirect.** Same page, **Redirects** > **Add Redirect**. In QuickTalk click **Copy**, paste it into Discord's field (`http://localhost`), then **Save Changes** at the bottom of Discord's page.
5. **Connect.** Keep the Discord app open and click **Connect**. Discord asks once: click **Authorize**.

Leave everything else in the Developer Portal alone: no bot, no token, no intents, no install link. Discord's Authorize window appears at most once. If something is wrong, the Discord names tab says exactly which step to redo.

## Made for gaming

- **Lines grow while they talk, and get better as they grow.** Long talk is cut at short pauses (a breath) about every 2.5 seconds so text keeps coming. Every time a piece arrives, QuickTalk hears that friend's whole sentence again (up to 14 seconds) and replaces the line with the new translation. A piece on its own often translates badly (German puts the verb at the very end), the whole sentence translates right. A short pause from the same person (up to about a second) also continues the same line.
- **Friend colors.** Every friend gets their own color, remembered by Discord ID. Change colors, short names and languages on the **Friends** tab.
- **Don't translate someone.** Discord names tab > *In your voice channel now*: untick a music bot or a friend who speaks your language. They're skipped before any GPU work.
- **Same accuracy in games.** QuickTalk keeps the accurate (medium) model on the graphics card while you play. If your GPU is weak you can still pick a lighter *Quality while gaming* in Settings > Advanced, and add windowed games' `.exe` names there.
- **Only Discord is heard.** QuickTalk records Discord's own sound, never your game, music or YouTube. Settings > Basics says "Hearing: only Discord". If it ever says "everything your PC plays", restart QuickTalk with Discord open.
- **GPU memory freed when you leave the call.** During short breaks the model stays ready on the graphics card (it uses no GPU time while nobody talks). When you leave the voice channel it's freed, and it comes back by itself when you join.
- **Missed a line?** Ctrl+Alt+R shows the last 3 again. Tray > **Recent subtitles** shows the last 40 (kept in memory only).
- **Word fixes.** Settings > Advanced > Word fixes: `wrong = right`, one per line, for words it keeps getting wrong.
- **Position.** Bottom, top, or any corner, so subtitles stay clear of your map, chat or health bar.
- **Low priority.** Windows gives your game the CPU first. The subtitle window shrinks to the text and disappears completely when there's nothing to show.
- **Fullscreen.** Works in borderless, windowed, and the "fullscreen" most DirectX 11/12 games really run as. True exclusive fullscreen hides every other window (QuickTalk tells you): switch the game to borderless, or open the optional browser view on a second screen or your phone.

## Talk-back: answer in their language

Settings > Advanced > **Use talk-back**. Then, in a game:

1. Press **Ctrl+Alt+T** and say what you want to say, in your language ("My name is Lefteris").
2. QuickTalk mutes you in Discord while you talk (only mute, never deafen, so you still hear everyone), and stops recording when you stop talking (or press the keys again).
3. The sentence shows up in your friends' language, with a plain-letter version underneath so you can read it out:
   **Say:** Ich heiße Lefteris
   **Sounds like:** Ich heisse Lefteris
4. You're unmuted at that moment, so you can say it right away. The line stays on screen for 15 seconds (*Show the line for* in the same section).

Into English, Whisper translates by itself. Into other languages (German, Greek, ...) talk-back uses an offline translation model of about 100 MB, downloaded once from argos-net.com as soon as talk-back is on, so the first press doesn't have to wait. If that download is blocked on your network, QuickTalk shows the file's link: download it in your browser and put it into the `models\mt` folder, it's picked up from there.

"Translate it into" follows your friends' language from Basics, or pick one. The plain-letter version is shown for languages with umlauts, accents or another alphabet (German, Greek, Russian, French, Spanish, ...). If you were already muted, QuickTalk leaves you muted. If anything goes wrong while you're muted, you're unmuted anyway, also after a crash (on the next start).

Turning talk-back on makes Discord show its Authorize window once more, now also asking to change your voice settings: QuickTalk only ever sends "mute me" and "unmute me", every other change is refused in the code.

## Profiles: one setup per game

Settings > **Profiles**. A profile keeps where the subtitles are, their sizes and colors, each friend's color, the languages, the quality, words to recognise and word fixes.

1. Set everything up the way you like it for a game (top of the screen for Wardogs, say), then **New from my current settings**.
2. Start the game once, come back and click **Add Wardogs.exe**. From now on the profile loads by itself when that game is in front, and your previous settings come back when the game closes.
3. Switch by hand any time: tray icon > **Profile**.

**Export** makes a small file to share with friends (no Discord IDs, logins or secrets in it, friend colors are matched by name). To add one, **drag the file onto the Profiles tab** or click **Import from a file...** (several at once is fine). An imported profile is always added as a new one, it never replaces one you have: if the name is taken it becomes "Wardogs (2)". Every value is checked before it's added.

**Show test subtitles** (Basics, or the tray) puts 3 sample lines on screen, so you can check a position or size without anyone talking.

## Hotkeys

| Keys | What |
|---|---|
| Ctrl+Alt+H | Show / hide subtitles |
| Ctrl+Alt+P | Pause / resume translating (also frees GPU memory) |
| Ctrl+Alt+R | Show the last 3 lines again |
| Ctrl+Alt+M | Mute whoever spoke last (not translated anymore) |
| Ctrl+Alt+U | Undo those mutes |
| Ctrl+Alt+T | Talk-back: say something, get it in their language (when turned on) |
| Ctrl+Alt+PageUp / PageDown | Subtitles bigger / smaller |
| Ctrl+Alt+Home / End | Names bigger / smaller |
| Ctrl+Alt+Q | Quit |

They work while you play, also when the game runs as administrator, and QuickTalk never sees any other key you press. Change them in Settings > Advanced.

## Speed, accuracy and your GPU

Settings > Basics shows live which model runs, where, and how quickly subtitles appear after someone pauses.

QuickTalk keeps the work per sentence as small as it can:

- **Short listening window.** Whisper normally works on 30 seconds of audio for every sentence, even a 2 second one. QuickTalk gives it the sentence plus a few seconds (at least 10): 3 to 4 times less work for the same text. When the model isn't sure about a sentence, that one sentence is done again with the full 30 seconds.
- **Clean sound.** Discord's 48 kHz audio is brought down to Whisper's 16 kHz with a proper filter, so the hiss of "s", "sch" and "f" can't fold back into the voice as noise.
- **Graphics card only.** *Automatic* (Basics > Runs on) keeps all the work on the graphics card, also while you play: sharing it with the processor and RAM made games stutter. The model stays loaded during breaks, so nothing moves between GPU and RAM.
- **Split mode** (only if you pick it). The graphics card only "listens" and 2 processor cores "write" the words. Lightest on the GPU, heavier on the processor.
- **Runs on** (Basics): *Automatic* picks what your PC has: an NVIDIA card, an AMD Radeon or Intel Arc card, or the processor. *Processor only* never touches the GPU.
- **AMD and Intel graphics cards (experimental).** QuickTalk.exe runs Whisper on them through DirectML (Microsoft's DirectX 12 compute, Windows 10 1903 or newer). The model is downloaded once (Accurate: about 1.5 GB, Light: about 500 MB) from huggingface.co/Xenova. *Automatic* uses Radeon and Arc cards by itself, Intel UHD / Iris only if you pick *AMD / Intel graphics card*. If the card doesn't work, QuickTalk says so and uses the processor. It doesn't have the short window, split mode or game mode of the NVIDIA engine yet (its memory is freed when you leave the voice channel), so if a game stutters, pick *Processor only*.
- **Quality**: Automatic uses *Accurate* (the medium model) on a graphics card, everywhere including games, and *Light* (small) on the processor. *Light* is still there if you want it, but it gets noticeably more wrong. *Maximum* understands German best and costs about 2x the work of Accurate.
- **Words to recognise** (Advanced): maps, game slang, nicknames. The names of the people in your voice channel are added by themselves.
- No runaway loops: every sentence has a length cap, so a rare "100% 100% 100%..." can't keep the GPU busy.

## Updating

QuickTalk checks GitHub once a day and tells you when a new version is out (tray > **Update to ...**, or Settings > Advanced > Updates). It always asks first. It downloads the release zip, checks it against its SHA-256 file, swaps the program files and starts again. Your settings, friends, models and GPU files stay. The previous version is kept in `old-version` until the next update.

## Privacy and security

- Speech recognition and translation run on your PC. Nothing anyone says is saved: no recordings, no transcripts. `logs\errors.log` has technical errors only, never subtitle text.
- Discord: read-only (who speaks, names in your channel). With talk-back on, it may also mute and unmute you, nothing else. Every other Discord command is refused in the code.
- No admin rights, no drivers, no services, no startup entries, nothing injected into games.
- Talk-back listens to your microphone only from the hotkey until you stop talking. The recording stays in memory and is dropped as soon as the line is shown.
- Your Discord login and Client Secret are encrypted with your Windows account in `%APPDATA%\QuickTalk`.
- Network use: the speech model download (once), GPU libraries (only if you ask), one update check a day (can be turned off), and DeepL only if you choose it as translator.

More in [SECURITY.md](SECURITY.md). Tell your friends you have live subtitles on. Nothing is recorded, but it's polite.

## Does it use your Discord app or mine?

Yours. Every user creates their own free Discord app in the Developer Portal (5 minutes, once) and pastes its Client ID and Client Secret into QuickTalk. This repository contains no IDs, keys or secrets, and nothing ever goes through the author's account. It isn't a bot either: it never joins your calls or reads messages, it only asks the Discord app on your own PC who is talking. A shared app isn't possible anyway: Discord lets only an app's owner and its few test users connect to that local Discord interface.

## What it puts on your PC

Everything lives in the QuickTalk folder: `config.toml` (settings), `profiles` (remembered friends and game profiles), `models`, `gpu`, `logs`, `old-version`. Outside it there is only the encrypted Discord login in `%APPDATA%\QuickTalk`, the tray icon entry Windows remembers, the "start with Windows" entry if you turned it on (Settings > Advanced), and a firewall rule if you allowed phone access.

**Uninstall:** Settings > Advanced > **Uninstall QuickTalk...** (or `QuickTalk.exe --uninstall`). It shows the list, asks once, cancels the Discord login with Discord, removes the tray entry, the "start with Windows" entry and the firewall rule, and deletes the folder. Optional: delete your app in the Discord Developer Portal.

**Stuck?** Start QuickTalk.exe again: it offers to close the copy that hangs. Quit in the tray always closes it, by force after 4 seconds if needed.

## Build it yourself

You need Windows and Python 3.12 from python.org.

```
git clone https://github.com/TsoupeisEleftherios/QuickTalk.git
cd QuickTalk
build.bat
```

`build.bat` runs the tests and makes `dist\QuickTalk\QuickTalk.exe` plus a zip. It swaps in the DirectML build of ONNX Runtime, so the exe also works with AMD and Intel graphics cards. GitHub does the same on every push (Actions tab), and a tag like `v0.5.0` publishes a release.

Run from source without building:

```
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pythonw -m quicktalk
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
| `quicktalk/runner.py` | the app: tray, subtitles, hotkeys, settings, updates |
| `quicktalk/app.py` | the engine: audio, Discord, game mode, GPU memory |
| `quicktalk/segmenter.py` | who said what, cuts at pauses |
| `quicktalk/pipeline.py` | speech to subtitle, growing lines, word fixes |
| `quicktalk/stt.py` | faster-whisper, parking and switching models |
| `quicktalk/discord_rpc.py` | Discord local API, read-only (plus your own mute for talk-back), encrypted login |
| `quicktalk/talkback.py`, `romanize.py` | talk-back: record your mic, translate, plain-letter version |
| `quicktalk/dml.py` | AMD / Intel graphics cards (DirectML, experimental) |
| `quicktalk/overlay.py` | the click-through subtitle window |
| `quicktalk/gui.py` | settings and recent subtitles windows |
| `quicktalk/gaming.py` | is a game in front? |
| `quicktalk/game_profiles.py` | profiles per game, automatic switching, export and import |
| `quicktalk/updater.py`, `gpu_install.py`, `uninstall.py` | updates, GPU support, uninstall |
| `packaging/` | the PyInstaller recipe for QuickTalk.exe |

## Support QuickTalk

QuickTalk is a free side project, built and tested in my own time. You never have to pay for it, and every feature is for everyone.

If you'd like to say thanks or help it grow (more languages, more GPUs, more games), you can [sponsor me on GitHub](https://github.com/sponsors/TsoupeisEleftherios), monthly or just once. GitHub passes on the full amount. A star on the repo, a bug report or telling your friends about it helps a lot too.

You'll also find **Support QuickTalk ♥** in the tray menu and in Settings > Advanced. They only open that page in your browser, nothing else.

## License

MIT, see [LICENSE](LICENSE). Third-party parts are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
