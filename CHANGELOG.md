# Changelog

The text under each version is also what GitHub shows on its release page, and what QuickTalk
shows when it offers that update.

## 0.7.1

### Fixed
- **Talk-back "HTTP Error 403: Forbidden".** The server with the offline translation models (argos-net.com) refuses Python's default way of asking. QuickTalk now asks the way Argos Translate's own app does, retries, tries every mirror, and if the download is still blocked, tells you the link to download in your browser and where to put the file (`models\mt`), from where it's picked up without the internet.
- Talk-back now downloads its translation model in the background as soon as it's turned on, not at your first press in the middle of a game.
- **Lag when sharing the work with the processor and RAM.** *Automatic* now keeps everything on the graphics card, also while a game runs. Split mode is only used if you pick it.
- **Stutter when someone talked after a break.** During short breaks the model no longer moves from the graphics card to RAM and back. It stays ready on the card (using no GPU time while nobody talks) and is only freed when you leave the voice channel.
- **Worse subtitles while gaming.** Game mode switched to the small model when a game was in front, exactly when you need it. The medium model (Accurate) is now used everywhere, games included. Light (small) is still there as a choice. If you never changed "Quality while gaming", the update moves it to Accurate for you.

### Better translations
- **Whole sentences instead of pieces.** Long talk still shows up in pieces every 2.5 seconds, but each time a piece arrives, the friend's whole sentence (up to 14 seconds) is heard and translated again, and the line is replaced. German puts the verb at the very end, so a piece alone often came out wrong. A short pause from the same person (up to about a second) also continues the same sentence instead of starting a new, context-free one.
- **Cleaner sound.** Discord's 48 kHz audio was brought down to 16 kHz by averaging every 3 samples. That let the hiss of "s", "sch" and "f" fold back into the voice as noise, and Whisper misheard words. A proper filter now keeps the voice band untouched (flat up to 6 kHz) and blocks everything above 8.5 kHz by more than 50 dB. Same for 44.1 kHz devices and your microphone in talk-back.
- **Better word choices on the graphics card.** Finished sentences are decoded with 4 beams instead of 2. On a graphics card that's one batch, so almost no extra time.
- **Names recognised.** The names of the people in your voice channel are now hints for Whisper by themselves (on top of your own word list), so names come out right and don't get "translated".
- Discord's own audio is captured with a better resampler setting.

### Changed
- Settings > Basics shows what QuickTalk hears: "only Discord (game sounds can't get in)", or a warning if the Discord-only capture didn't start and everything your PC plays is heard.
- AMD / Intel cards use the medium model by default too (about 1.5 GB download once).
- Quality labels are clearer: Accurate (medium model, recommended) and Light (small model, noticeably less accurate).

### Performance
- No more moving the model between graphics card and RAM: no RAM spikes, no stutter when the first person talks again.
- No processor sharing by default: the processor stays free for your game.
- Re-hearing a growing sentence costs little: the short listening window already looks at 10 seconds minimum, so a sentence up to about 6 seconds costs the same as one piece.
- The new audio filter takes about 0.1 ms per 30 ms of sound (well under 1% of one core).

## 0.7.0

### Added
- **Talk-back** (Settings > Advanced, off by default). Press Ctrl+Alt+T and say something in your language. QuickTalk mutes you in Discord (only mute, never deafen), records your microphone until you stop talking, then shows the sentence in your friends' language with a plain-letter version to read out, and unmutes you so you can say it. Example: "My name is Lefteris" becomes **Ich heiße Lefteris** / **Ich heisse Lefteris**.
- Talk-back settings: hotkey, the language you speak, the language to translate into (your friends' language by default), how long the line stays on screen (3 to 120 seconds, 15 by default) and whether to mute you in Discord.
- Plain-letter versions for German, the Nordic languages, Greek, Russian and other Cyrillic languages, and accented Latin languages (French, Spanish, Portuguese, Polish, Czech, ...).
- **AMD and Intel graphics cards (experimental).** QuickTalk.exe can run speech recognition on them through DirectML (Windows 10 1903 or newer). *Automatic* uses AMD Radeon and Intel Arc cards by itself, any other AMD or Intel card can be picked in Settings > Basics > Runs on. The model is downloaded once from huggingface.co/Xenova. If the card doesn't work, QuickTalk says so and uses the processor.
- Settings > Basics now names the AMD or Intel card it found and says whether QuickTalk uses it.
- **Support QuickTalk ♥** in the tray menu and in Settings > Advanced. QuickTalk stays free with every feature for everyone, these only open the GitHub Sponsors page for anyone who wants to say thanks.
- **Drag and drop profile files** onto the Profiles tab to add them. **Import from a file...** now takes several files at once. An imported profile is always added as a new one and never replaces one you have: a taken name becomes "Wardogs (2)".

### Changed
- Discord permissions: with talk-back turned on, QuickTalk also asks Discord for permission to change your voice settings (one Authorize window, once). The code only ever sends "mute me" or "unmute me", every other change is refused. With talk-back off nothing changes: Discord access stays read-only.
- "Runs on" (Settings > Basics) has a new choice, *AMD / Intel graphics card (experimental)*. *Automatic* now means "best for this PC": NVIDIA card, AMD Radeon / Intel Arc card, or the processor.
- Talk-back hotkey, languages and times apply right away. Only turning talk-back on or off, or its Discord mute, restarts the translator (Discord has to allow muting first).
- The exe self check at build time now also loads drag and drop for real and checks that DirectML is inside.

### Removed
- The experimental voice replies of the source version (`[speak]`, `requirements-voice.txt`, the text-to-speech and audio cable routing). Talk-back replaces them: you say the line yourself, so no virtual audio cable, no extra 80 MB download and no robot voice in your friends' ears. An old `[speak]` section in config.toml is simply ignored.
- The leftover icon file from the app's old name (`packaging/quicktalk.ico` is the one in use).
- Every remaining trace of the old name in the code (moving the old settings folder, old tray icon entries).

### Performance
- Talk-back costs nothing until you press the key: no microphone is opened and no extra speech model is loaded. It uses the speech model that is already running, and an offline translation model only the first time it's needed for that language.
- On AMD and Intel cards speech recognition no longer runs on the processor. The cached part of the model stays put between words, so only the small new part is copied per word piece.
- On AMD and Intel cards the model memory is freed when you leave the voice channel (reloading it onto those cards takes a few seconds, so short quiet moments keep it loaded).
- Changing talk-back's hotkey, languages or display time no longer restarts the translator, so there is no gap in the subtitles.
- QuickTalk.exe's download grows by about 13 MB (DirectML for AMD and Intel cards).

### Safety
- You are never left muted. You're unmuted when the line shows, also when translating fails, when Discord answers late, and (on the next start) after a crash while recording. If you were already muted, QuickTalk leaves you muted.
- The microphone is only open from the hotkey until you stop talking (15 seconds at most). The recording stays in memory and is dropped once the line is shown.

### Known limits
- The AMD / Intel engine is new and has not been tried on every card yet. It doesn't have the short listening window, split mode or game mode of the NVIDIA engine. If a game stutters, pick *Processor only*. Reports are welcome on GitHub.
- Talk-back mutes and unmutes through the Discord app on your PC, so it needs Discord names connected (Settings > Discord names).

## 0.6.0

### Lighter on your GPU
- Short listening window: the model now looks at about 10 seconds of audio per sentence instead of always 30. That is 3 to 4 times less work for the same text. When the model isn't sure about a sentence, it does that one sentence again with the full 30 seconds.
- New split mode: the graphics card only "listens" (one short burst per sentence) and 2 processor cores "write" the text. The writing is what kept the GPU busy in bursts, so the GPU load per sentence drops to a short blip.
- New "Runs on" setting (Settings > Basics): Automatic (graphics card on the desktop, split while a game is in front), graphics card only, split, or processor only.
- Every sentence has a length cap, so a rare loop like "100% 100% 100%..." can't keep the GPU busy anymore.
- Memory is freed in two steps: a quiet moment in a call frees only GPU memory (back in a fraction of a second), leaving the voice channel frees everything.

### Profiles per game
- New Profiles tab: save the subtitle position, sizes, colors, friend colors, languages, quality, words to recognise and word fixes as a profile per game.
- A profile can load by itself when its game is in front, and your previous settings come back when the game closes.
- Switch profiles from the tray menu. Export a profile to share it with friends (no Discord IDs or logins in the file), import theirs.

### More
- Show test subtitles (Basics or tray): 3 sample lines on screen to check position, size and colors.
- Start QuickTalk when you log in to Windows (Settings > Advanced, off by default, removed by Uninstall).
- Word fixes and gaming settings now apply right away, without restarting the translator.

### Fixed
- The settings window froze while resizing it. It now redraws only once you pause, which made each resize step about 8 times faster.
- Turning game mode off while a game was running could leave the lighter setup in place.

## 0.5.1

### Fixed
- Discord names could fail with "'Engine' object has no attribute 'seg_names'" when you clicked Connect while the speech model was still loading. Now QuickTalk waits until the model is ready and then connects.
- A Discord event that arrives too early is ignored instead of breaking the connection.
- A problem handling a Discord event is written to logs\errors.log and the connection stays up.
- Stopping the Discord connection could crash on Python 3.12, the version the app is built with.

## 0.5.0

First public release.
