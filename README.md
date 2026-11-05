# Bus board releases

Signed releases for home LED bus boards. Served by GitHub Pages at
`https://bristol-bus-bot.github.io/busboard-releases/<channel>/`.

Each channel folder holds the files an update may change (`busboard.py`, `logo.py`,
`updater.py`), a `manifest.json` listing each file's size and SHA-256, and
`manifest.sig`, an Ed25519 signature of the manifest. Boards install a release only
if that signature matches the public key installed on them over USB, and only if it
is newer than what they run. Nothing here is private: no settings, keys or locations.

Releases are published with `tools/release.py` from the private board repo.
