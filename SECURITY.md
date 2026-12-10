# Security

Please report security problems privately: on GitHub, open the repository's **Security** tab and click
**Report a vulnerability**. Don't open a public issue for them.

## How Dolmetscher is built to be safe

- **No admin rights**, no drivers, no services, no startup entries, nothing injected into games
  (so anti-cheat has nothing to flag). Hotkeys use Windows' RegisterHotKey: Dolmetscher only learns
  about its own key combinations, never anything else you type.
- **Speech never leaves your PC** with the default settings. Nothing anyone says is saved.
  The only log is `logs\errors.log` with technical errors, never subtitle text.
- **Discord access is read-only** (`rpc` + `rpc.voice.read`): who is speaking and the names in your
  voice channel. Every other Discord command is refused in the code (allowlist).
- **Secrets are encrypted** with your Windows account (DPAPI): the Discord login and your app's
  Client Secret live in `%APPDATA%\Dolmetscher`, never in `config.toml` or in this repository.
  There are no keys, tokens or IDs in this code: every user creates their own Discord app.
- **Downloads are checked**: GPU libraries against SHA-256 values written in `gpu_install.py`,
  updates against the `.sha256` file the GitHub build publishes, and only from this repository's
  own release downloads. Archives that try to write outside their folder are refused.
- **Network**: model downloads from Hugging Face (once), GPU libraries from pypi.org (only if you
  click Add GPU support), one update check a day to api.github.com (can be turned off), Discord
  only through the local Discord app. The optional browser view listens on 127.0.0.1 only, unless
  you allow your phone, and then needs a random key.
