# Changelog

The text under each version is also what GitHub shows on its release page, and what QuickTalk
shows when it offers that update.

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
