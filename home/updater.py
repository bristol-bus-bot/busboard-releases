# Status reports and signed updates. Imported by main.py only when needed.
#
# Status reports go to a private ntfy topic that only the owner reads (state.json
# "status_topic"). They name the board by its random ID and never include the
# stop, WiFi name or password.
#
# Updates come from the public release site:
#   <release_url><channel>/manifest.json   version, lowest version allowed to
#                                           update straight to it, and each
#                                           file's name, size and SHA-256
#   <release_url><channel>/manifest.sig    Ed25519 signature of manifest.json, in hex
#   <release_url><channel>/<file>           the files themselves
# A manifest is only used if its signature matches pubkey.py. Files are
# downloaded in 1 KB pieces to <name>.new, checked, then installed in steps that
# boot.py can finish or undo after a power cut.

import gc
import json
import os
import time
import machine

try:
    import requests
except ImportError:
    import urequests as requests
try:
    import binascii
except ImportError:
    import ubinascii as binascii
import hashlib

STATE = "state.json"
UPDATABLE = ("busboard.py", "logo.py", "updater.py")    # never main.py, boot.py, pubkey.py, ed25519.py
RELEASE_URL = "https://bristol-bus-bot.github.io/busboard-releases/"
HEADERS = {"User-Agent": "busboard/1.0"}


# ---------------------------------------------------------------- state.json
def read_state():
    try:
        with open(STATE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(state):
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
    os.rename(STATE + ".tmp", STATE)


def update_state(**changes):
    state = read_state()
    if not state:
        return state                     # a board not set up for updates
    state.update(changes)
    write_state(state)
    return state


def exists(name):
    try:
        os.stat(name)
        return True
    except OSError:
        return False


def remove(name):
    try:
        os.remove(name)
    except OSError:
        pass


# ---------------------------------------------------------------- status reports
def report(event, board_id, version, details=None, urgent=False):
    """Send one status report. Returns True if ntfy took it."""
    topic = read_state().get("status_topic")
    if not topic:
        return False
    lines = ["version %s" % version]
    if hasattr(time, "ticks_ms"):                # not on a PC
        lines.append("uptime %d min" % (time.ticks_ms() // 60000))
    for k, v in (details or {}).items():
        if v is not None and v != "":
            lines.append("%s %s" % (k, v))
    try:
        import network
        lines.append("wifi %s dBm" % network.WLAN(network.STA_IF).status("rssi"))
    except Exception:
        pass
    gc.collect()
    if hasattr(gc, "mem_free"):
        lines.append("free memory %d KB" % (gc.mem_free() // 1024))
    body = json.dumps({"topic": topic, "title": "Board %s: %s" % (board_id[-6:], event),
                       "message": "\n".join(lines), "priority": 4 if urgent else 2,
                       "tags": ["rotating_light" if urgent else "bus"]})
    try:
        r = requests.post("https://ntfy.sh/", data=body,
                          headers={"Content-Type": "application/json", "User-Agent": "busboard/1.0"})
        ok = r.status_code == 200
        r.close()
        return ok
    except Exception as e:
        print("status report failed:", e)
        return False


def crash_report(board_id, version, error, hour):
    """At most one crash report per hour (hour is the server clock, e.g. "2026-11-05 14"),
    so a board stuck crashing can't flood the topic."""
    state = read_state()
    if not state or (hour and state.get("crash_hour") == hour):
        return False
    update_state(crash_hour=hour)
    return report("crashed", board_id, version, {"error": error}, urgent=True)


def note_crash():
    """One more crash in a row. boot.py rolls back after three."""
    state = read_state()
    if state:
        update_state(crashes=state.get("crashes", 0) + 1)


def mark_healthy(version):
    """busboard.py has run for 10 minutes: this version is good, so clear the crash count."""
    state = read_state()
    if state and (state.get("crashes") or state.get("version") != version):
        update_state(crashes=0, version=version)


def take_pending():
    """A note from boot.py ("updated to v3", "rolled back from v4...") to report once."""
    state = read_state()
    note = state.get("pending")
    if note:
        state.pop("pending")
        write_state(state)
    return note


# ---------------------------------------------------------------- updates
def _get(url):
    gc.collect()
    r = requests.get(url, headers=HEADERS)
    if r.status_code != 200:
        r.close()
        raise OSError("HTTP %d for %s" % (r.status_code, url.rsplit("/", 1)[-1]))
    return r


def _download(url, name, size, digest, progress=None):
    """Stream one file to name.new, checking its size and SHA-256. Anything that goes
    wrong, including a dropped connection, leaves no .new file behind."""
    r = _get(url)
    h, done = hashlib.sha256(), 0
    try:
        with open(name + ".new", "wb") as f:
            while True:
                chunk = r.raw.read(1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > size:
                    raise OSError("%s is bigger than the manifest says" % name)
                h.update(chunk)
                f.write(chunk)
                if progress:
                    progress(done)
        if done != size or binascii.hexlify(h.digest()).decode() != digest:
            raise OSError("%s failed its check" % name)
    except Exception:
        remove(name + ".new")
        raise
    finally:
        r.close()


def check(version, progress=None):
    """Look for a newer signed release and install it. Returns a short note of what
    happened; after a successful install the board restarts and never returns."""
    state = read_state()
    if not state:
        return "not set up for updates"
    base = state.get("release_url", RELEASE_URL) + state.get("channel", "home") + "/"
    r = _get(base + "manifest.json")
    raw = r.content
    r.close()
    manifest = json.loads(raw)
    new = manifest.get("version")
    if not isinstance(new, int) or new <= version:
        return "up to date (v%s)" % version
    if new in state.get("bad_versions", []):
        return "v%d was rolled back before; not installing it again" % new
    r = _get(base + "manifest.sig")
    sig = binascii.unhexlify(r.text.strip())
    r.close()
    gc.collect()
    import ed25519
    import pubkey
    if not ed25519.verify(pubkey.PUBLIC, raw, sig):
        return "signature does not match; ignored"
    del ed25519, pubkey, raw, sig
    gc.collect()
    if version < manifest.get("min_version", 0):
        return "v%d can't update straight from v%s" % (new, version)
    files = manifest.get("files") or []
    if not files or any(f.get("name") not in UPDATABLE for f in files):
        return "release lists a file updates may not change; ignored"
    for f in files:                       # leftovers from an interrupted download
        remove(f["name"] + ".new")
    total = sum(f["size"] for f in files) or 1
    got = 0
    try:
        for f in files:
            base_done = got
            _download(base + f["name"], f["name"], f["size"], f["sha256"],
                      progress and (lambda n: progress((base_done + n) * 100 // total)))
            got += f["size"]
    except Exception:
        for f in files:                   # all or nothing
            remove(f["name"] + ".new")
        raise
    install({f["name"]: f["sha256"] for f in files}, new, version)


def install(files, new_version, old_version):
    """Steps 2 to 5 of a safe install. boot.py finishes or undoes it if power is lost."""
    state = read_state()
    state["installing"] = {"version": new_version, "from": old_version, "files": files}
    state["previous_version"] = old_version
    write_state(state)
    for name in files:
        if exists(name):
            remove(name + ".bak")
            os.rename(name, name + ".bak")
    for name in files:
        os.rename(name + ".new", name)
    state.pop("installing")
    state.update(version=new_version, crashes=0, pending="updated to v%d" % new_version)
    write_state(state)
    machine.reset()
