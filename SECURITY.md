# Security

Please report security problems privately: on GitHub, open the repository's **Security** tab and click
**Report a vulnerability**. Don't open a public issue for them.

## How QuickTalk is built to be safe

- **No admin rights**, no drivers, no services, nothing injected into games
  (so anti-cheat has nothing to flag). Hotkeys use Windows' RegisterHotKey: QuickTalk only learns
  about its own key combinations, never anything else you type.
- **Speech never leaves your PC** with the default settings. Nothing anyone says is saved.
  The only log is `logs\errors.log` with technical errors, never subtitle text.
- **Discord access is read-only** (`rpc` + `rpc.voice.read`): who is speaking and the names in your
  voice channel. Every other Discord command is refused in the code (allowlist).
  Only if you turn on talk-back, QuickTalk also asks for `rpc.voice.write`, and then it may send exactly
  one thing: `SET_VOICE_SETTINGS` with `{"mute": true}` or `{"mute": false}`. Deafen, volume, input
  device, other users' settings and channel changes are refused in the code, and a test checks it.
  You're unmuted even if translating fails, and after a crash on the next start.
- **Microphone**: only talk-back uses it, from the hotkey until you stop talking (15 seconds at most).
  The recording stays in memory, is never written to disk and is dropped once the line is shown.
- **Secrets are encrypted** with your Windows account (DPAPI): the Discord login and your app's
  Client Secret live in `%APPDATA%\QuickTalk`, never in `config.toml` or in this repository.
  There are no keys, tokens or IDs in this code: every user creates their own Discord app.
- **Downloads are checked**: GPU libraries against SHA-256 values written in `gpu_install.py`,
  updates against the `.sha256` file the GitHub build publishes, and only from this repository's
  own release downloads. Archives that try to write outside their folder are refused.
- **Network**: model downloads from Hugging Face (once, also the ONNX model for AMD / Intel cards), GPU libraries from pypi.org (only if you
  click Add GPU support), one update check a day to api.github.com (can be turned off), Discord
  only through the local Discord app. The optional browser view listens on 127.0.0.1 only, unless
  you allow your phone, and then needs a random key.
- **Start with Windows** is off unless you turn it on. It's a normal per-user entry (the same list Discord
  and Steam use), and Uninstall removes it.
- **Game profiles** you import (button or drag and drop) are plain JSON. Every value is checked against
  the same rules as the settings window before it's used, the file size is limited, and nothing in it
  can run. An import is always added as a new profile, it never overwrites one. Exported profiles
  contain no Discord IDs, logins or secrets.
- **AMD / Intel graphics cards** use Microsoft's ONNX Runtime with DirectML, a normal user-mode DirectX 12
  library inside QuickTalk's folder. No drivers or system settings are changed.
- **Game detection** only asks Windows which program's window is in front (and, while a game's profile
  is loaded, whether that program still runs). Nothing is read from or injected into any game.
