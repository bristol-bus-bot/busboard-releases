# Bus departure board for Interstate 75 W + 96x48 panel.
# Saved on the board as busboard.py; main.py starts it whenever the board gets power.
# Needs logo.py saved on the board alongside it, and settings from config.py
# and/or settings.json and wifi.json (see load_settings). With updater.py,
# boot.py, pubkey.py, ed25519.py and state.json on the board too, it sends status
# reports and installs signed updates by itself (see updater.py).
#
# Data comes from bristolbuses.live (the busbot site):
#   /api/departures/<stop>            live buses
#   /api/scheduled-departures/<stop>  the timetable
#   /api/busbot-posts                 the bot's recent posts
# plus optional messages from ntfy.sh.
#
# Buttons: A = change brightness, B = refresh now / dismiss a message,
#          hold B for 3 seconds = check for an update now.
# Demo mode: hold A while pressing RST (or set DEMO_MODE = True in config.py).

import gc
import json
import math
import time
import machine
import network
import rp2
from interstate75 import Interstate75, SWITCH_A, SWITCH_B

try:
    import requests
except ImportError:
    import urequests as requests
try:
    import binascii
except ImportError:
    import ubinascii as binascii

import logo

# ---------------------------------------------------------------- settings
VERSION = 6            # a plain counter: each release is one more than the last
BOARD_ID = binascii.hexlify(machine.unique_id()).decode()

DEFAULTS = {"WIFI_SSID": None, "WIFI_PASSWORD": None, "STOP_CODE": None,
            "BASE_URL": "https://bristolbuses.live"}


def read_json(name):
    """A JSON file on the board as a dict, or {} if it's missing or broken."""
    try:
        with open(name) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class Settings:
    pass


def load_settings():
    """Settings in layers, each overriding the one before:
    DEFAULTS, an old-style config.py, settings.json (same names as config.py),
    then wifi.json ({"ssid": ..., "password": ...}, written by setup mode)."""
    s = dict(DEFAULTS)
    try:
        import config as old
        for k in dir(old):
            if k.isupper():
                s[k] = getattr(old, k)
    except ImportError:
        pass
    for k, v in read_json("settings.json").items():
        if k.isupper():
            s[k] = v
    wifi = read_json("wifi.json")
    if wifi.get("ssid"):
        s["WIFI_SSID"] = wifi["ssid"]
        s["WIFI_PASSWORD"] = wifi.get("password", "")
    out = Settings()
    for k, v in s.items():
        setattr(out, k, v)
    return out


config = load_settings()
print("busboard version", VERSION, "board", BOARD_ID)


def updates(name, *args, **kwargs):
    """Call updater.<name>. A board without updater.py, or any failure in it,
    never stops the bus times."""
    try:
        import updater
        return getattr(updater, name)(*args, **kwargs)
    except Exception as e:
        print("updater", name, "failed:", e)
        return None


HEALTHY_AFTER_S = 600      # running this long clears the crash count (see boot.py)
last_hour = None           # server clock "YYYY-MM-DD HH" of the last good fetch

REFRESH_SECONDS = getattr(config, "REFRESH_SECONDS", 15)
# Bot posts go out every 20 minutes or so; checking every 2 minutes, as the
# website does, is plenty and keeps the bot's API calls down.
POSTS_CHECK_SECONDS = getattr(config, "POSTS_CHECK_SECONDS", 120)
MESSAGE_SECONDS = getattr(config, "MESSAGE_SECONDS", 30)          # ntfy messages and bot posts
SLEEP_ANIMATION_MINUTES = getattr(config, "SLEEP_ANIMATION_MINUTES", 5)
SHOW_BOT_POSTS = getattr(config, "SHOW_BOT_POSTS", True)
NTFY_TOPIC = getattr(config, "NTFY_TOPIC", None)
NTFY_CHECK_SECONDS = getattr(config, "NTFY_CHECK_SECONDS", 15)
MORNING_SECONDS = 5

# ---------------------------------------------------------------- display
ORDERS = {
    "RGB": Interstate75.COLOR_ORDER_RGB, "RBG": Interstate75.COLOR_ORDER_RBG,
    "GRB": Interstate75.COLOR_ORDER_GRB, "GBR": Interstate75.COLOR_ORDER_GBR,
    "BRG": Interstate75.COLOR_ORDER_BRG, "BGR": Interstate75.COLOR_ORDER_BGR,
}
i75 = Interstate75(display=Interstate75.DISPLAY_INTERSTATE75_96X48,
                   color_order=ORDERS.get(getattr(config, "COLOR_ORDER", "RGB"),
                                          Interstate75.COLOR_ORDER_RGB))
g = i75.display
W, H = g.get_bounds()
g.set_font("bitmap6")

BRIGHT_STEPS = [1.0, 0.6, 0.35, 0.15]
brightness = getattr(config, "BRIGHTNESS", 0.5)

COLOURS = {
    "amber": (255, 150, 0),
    "amber_dim": (150, 85, 0),
    "green": (60, 230, 90),
    "white": (210, 210, 200),
    "grey": (60, 60, 60),
    "red": (255, 40, 30),
    "blue": (0, 60, 190),
    "yellow": (255, 200, 0),
    "cyan": (90, 200, 255),
    "grey_text": (140, 140, 140),    # secondary text (grey is for lines only)
    "green_dim": (20, 80, 32),       # unlit live bars, the approach bar's track
    # Christmas Day
    "tree": (20, 130, 40),
    "brown": (110, 60, 20),
    "snow": (170, 185, 230),
    "gold": (255, 185, 0),
    "skin": (255, 170, 120),
    "sleigh": (170, 10, 20),
    "tan": (170, 110, 50),
}
pens = {}
logo_pens = []


def make_pens():
    global logo_pens
    for name, (r, gg, b) in COLOURS.items():
        pens[name] = g.create_pen(int(r * brightness), int(gg * brightness), int(b * brightness))
    pens["black"] = g.create_pen(0, 0, 0)
    logo_pens = logo.make_pens(g, brightness)


make_pens()


def pen(r, gg, b, level=1.0):
    """A one-off pen, scaled by the brightness setting and a fade level."""
    k = brightness * level
    return g.create_pen(int(r * k), int(gg * k), int(b * k))


def col(name, level=1.0):
    """A named colour at a fade level (the ready-made pen when it's full)."""
    if level >= 1:
        return pens[name]
    r, gg, b = COLOURS[name]
    return pen(r, gg, b, max(0.0, level))


def ease(p):
    """0 -> 1, slow at both ends."""
    p = max(0.0, min(1.0, p))
    return p * p * (3 - 2 * p)


def text_width(s):
    return g.measure_text(s, scale=1)


def fit(s, max_w):
    """Trim text until it fits in max_w pixels."""
    while s and text_width(s) > max_w:
        s = s[:-1]
    return s.rstrip()


def wrap_lines(s, width):
    """Split s into lines that fit width pixels in the current font."""
    lines, cur = [], ""
    for word in s.split(" "):
        test = cur + " " + word if cur else word
        if cur and text_width(test) > width:
            lines.append(cur)
            cur = word
        else:
            cur = test
    if cur:
        lines.append(cur)
    return lines


QUOTES = {"‘": "'", "’": "'", "“": '"', "”": '"',
          "–": "-", "—": "-", "…": "...", "°": "",
          "é": "e", "è": "e", "ê": "e", "ë": "e", "à": "a", "â": "a", "î": "i", "ï": "i",
          "ô": "o", "ö": "o", "û": "u", "ü": "u", "ç": "c"}


def clean(s):
    """Keep only characters the panel's fonts can draw (drops emoji)."""
    out = []
    for c in (s or "").replace("\n", " "):
        c = QUOTES.get(c, c)
        if c == "£" or (c and 32 <= ord(c[0]) < 127):      # the fonts include a pound sign
            out.append(c)
    return " ".join("".join(out).split())


# ---------------------------------------------------------------- screens with the logo
def splash(status, t):
    """Start-up screen: burning bus, name, and what it's doing."""
    g.set_pen(pens["black"])
    g.clear()
    logo.draw(g, 0, 0, logo_pens, t)
    g.set_font("bitmap8")
    g.set_pen(pens["amber"])
    g.text("Bristol", 40, 6, -1, 1)
    g.set_pen(pens["white"])
    g.text("Bus Bot", 40, 16, -1, 1)
    g.set_font("bitmap6")
    g.set_pen(pens["grey"])
    g.line(40, 27, W - 2, 27)
    g.set_pen(pens["cyan"])
    g.text(status + "." * ((t // 400) % 4), 40, 31, W - 42, 1)
    i75.update()


def error_screen(title, reason, t):
    """Something's wrong: burning bus, flashing title, the reason, and at the
    bottom "retrying" taking turns with the version and board ID (for the owner)."""
    g.set_pen(pens["black"])
    g.clear()
    logo.draw(g, 0, 0, logo_pens, t)
    g.set_font("bitmap8")
    if (t // 500) % 2 == 0:
        g.set_pen(pens["red"])
        g.text(title, 40, 4, -1, 1)
    g.set_font("bitmap6")
    g.set_pen(pens["white"])
    g.text(reason[:40], 40, 16, W - 42, 1)
    g.set_pen(pens["grey_text"])
    g.text("retrying" if (t // 3000) % 2 == 0 else short_id(), 40, 41, -1, 1)
    i75.update()


def short_id():
    """'v1 3f9a2c': the version and the end of the board ID, short enough for the panel."""
    return "v%d %s" % (VERSION, BOARD_ID[-6:])


def morning_screen(t):
    """Waking up: the flames brighten like a sunrise."""
    level = min(1.0, 0.15 + t / 2500)
    g.set_pen(pens["black"])
    g.clear()
    logo.draw(g, 0, 0, logo.make_pens(g, brightness * level), t)
    g.set_font("bitmap8")
    g.set_pen(pen(255, 150, 0, level))
    g.text("Good", 40, 6, -1, 1)
    g.set_pen(pen(210, 210, 200, level))
    g.text("morning!", 40, 16, -1, 1)
    g.set_font("bitmap6")
    g.set_pen(pens["grey"])
    g.line(40, 27, W - 2, 27)
    g.set_pen(pens["cyan"])
    g.text("Bus times" + "." * ((t // 400) % 4), 40, 31, W - 42, 1)
    i75.update()


def draw_z(x, y, size, p):
    g.set_pen(p)
    g.line(x, y, x + size - 1, y)
    g.line(x + size - 1, y, x, y + size - 1)
    g.line(x, y + size - 1, x + size - 1, y + size - 1)


def sleep_screen(t, total_ms):
    """Bedtime: dim logo with Zs drifting up, fading out at the end."""
    left = total_ms - t
    fade = 1.0 if left > 10000 else max(0.0, left / 10000)
    g.set_pen(pens["black"])
    g.clear()
    logo.draw(g, 6, 0, logo.make_pens(g, brightness * 0.45 * fade), t // 4)
    for k in range(3):                               # three Zs, a second apart
        p = ((t + k * 1000) % 3000) / 3000           # 0 -> 1 over each Z's life
        size = 4 + int(p * 5)
        x = int(40 + p * 34 + math.sin(p * 6.3) * 3)
        y = int(16 - p * 15)
        draw_z(x, y, size, pen(140, 180, 255, (1 - p) * fade))
    g.set_font("bitmap6")
    g.set_pen(pen(140, 140, 140, fade))
    end = to_minutes(getattr(config, "NIGHT_END", 6)) or 0
    wake = "%02d:%02d" % (end // 60, end % 60)
    for i, msg in enumerate(("back at", wake)):
        g.text(msg, W - text_width(msg) - 2, 33 + i * 8, -1, 1)
    i75.update()


def blank():
    g.set_pen(pens["black"])
    g.clear()
    i75.update()


# ---------------------------------------------------------------- messages (ntfy) and bot posts
PAGE_LINES = 4         # lines of bitmap8 on a page of a message or post
PAGE_MIN_MS = 4000     # shortest time a page stays up
PAGE_SLIDE_MS = 220    # the next page slides up over this long


def make_pages(text, extra=None):
    """Word-wrap text in bitmap8 and cut it into pages of PAGE_LINES.
    extra is one more (bitmap6) line for the end, e.g. the web address."""
    g.set_font("bitmap8")
    lines = [(s, False) for s in wrap_lines(text, W - 2)]
    if extra:
        lines.append((extra, True))
    return [lines[i:i + PAGE_LINES] for i in range(0, len(lines), PAGE_LINES)] or [[]]


def page_at(pages, t, total_ms):
    """Which page to show t ms in, and how far it still has to slide up."""
    per = max(PAGE_MIN_MS, total_ms // len(pages))
    i = min(len(pages) - 1, max(0, t) // per)
    into = t - i * per
    slide = 0
    if i > 0 and into < PAGE_SLIDE_MS:
        slide = int(PAGE_LINES * 9 * (1 - ease(into / PAGE_SLIDE_MS)))
    return i, slide


def has_number(word):
    for c in word:
        if "0" <= c <= "9" or c == "£":
            return True
    return False


def page_text(page, x, y, colour, emphasis):
    """Draw one page of lines. With emphasis, words holding numbers or £ go amber."""
    for i, (line, small) in enumerate(page):
        ly = y + i * 9
        if small:
            g.set_font("bitmap6")
            g.set_pen(pens["amber"])
            g.text(line, x, ly + 1, -1, 1)
            g.set_font("bitmap8")
            continue
        if not emphasis:
            g.set_pen(pens[colour])
            g.text(line, x, ly, -1, 1)
            continue
        cx = x
        for word in line.split(" "):
            g.set_pen(pens["amber"] if has_number(word) else pens[colour])
            g.text(word, cx, ly, -1, 1)
            cx += text_width(word + " ") + 1


def paged(pages, t, total_ms, x, top, colour, emphasis):
    """Pages in a box from top to the line above the bottom row, sliding between them."""
    i, slide = page_at(pages, t, total_ms)
    g.set_font("bitmap8")
    g.set_clip(0, top - 1, W, H - top)
    if slide:
        page_text(pages[i - 1], x, top + slide - PAGE_LINES * 9, colour, emphasis)
    page_text(pages[i], x, top + slide, colour, emphasis)
    g.remove_clip()


def draw_note(note, now):
    """An ntfy message: amber title bar, big white text, a border marching round at first."""
    title, text, shown_at = note[0], note[1], note[2]
    elapsed = time.ticks_diff(now, shown_at)
    if len(note) < 4:
        note.append(make_pages(text))                   # worked out once per message
    g.set_pen(pens["black"])
    g.clear()
    g.set_font("bitmap6")
    g.set_pen(pens["amber"])
    g.rectangle(0, 0, W, 9)
    g.set_pen(pens["black"])
    g.text(fit(title or "Message", W - 4), 2, 2, -1, 1)
    paged(note[3], elapsed, MESSAGE_SECONDS * 1000 - 1000, 2, 12, "white", False)
    if elapsed < 4000:                                  # 4 on, 4 off, moving along every 40 ms
        g.set_pen(pens["amber"])
        shift = elapsed // 40
        i = 0
        for x in range(W):
            if (i + shift) % 8 < 4:
                g.pixel(x, H - 1)
            i += 1
        for y in range(10, H - 1):
            if (i + shift) % 8 < 4:
                g.pixel(0, y)
                g.pixel(W - 1, y)
            i += 1
    i75.update()


def post_header(post):
    """Blue bar with the route in a yellow badge, BUSBOT, and the delay in a red badge."""
    g.set_font("bitmap6")
    g.set_pen(pens["blue"])
    g.rectangle(0, 0, W, 9)
    line = post["line"]
    lw = text_width(line)
    g.set_pen(pens["yellow"])
    g.rectangle(0, 0, lw + 4, 9)
    g.set_pen(pens["black"])
    g.text(line, 2, 2, -1, 1)
    g.set_pen(pens["white"])
    g.text("BUSBOT", lw + 7, 2, -1, 1)
    mins = post["delay"] // 60
    if mins >= 1:
        d = "+%dm" % mins
        dw = text_width(d)
        g.set_pen(pens["red"])
        g.rectangle(W - dw - 4, 0, dw + 4, 9)
        g.set_pen(pens["black"])                        # black on red reads; white on red didn't
        g.text(d, W - dw - 2, 2, -1, 1)


POST_INTRO_MS = 3200   # the burning bus, route and delay, before the text
POST_WIPE_MS = 300


def post_intro(post, t):
    """The burning bus; BUSBOT, the route and the delay slide in, the delay counts up."""
    logo.draw(g, 0, 0, logo_pens, t)
    x0 = int(96 - 56 * ease((t - 200) / 400))
    g.set_font("bitmap6")
    g.set_pen(pens["cyan"])
    g.text("BUSBOT", x0, 1, -1, 1)
    g.set_font("bitmap8")
    lw = text_width(post["line"])
    g.set_pen(pens["yellow"])
    g.rectangle(x0, 10, lw + 4, 11)
    g.set_pen(pens["black"])
    g.text(post["line"], x0 + 2, 12, -1, 1)
    mins = post["delay"] // 60
    if mins >= 1:
        g.set_pen(pens["red"])
        g.text("+%d" % int(mins * ease((t - 500) / 700)), x0 + lw + 7, 12, -1, 1)
        g.set_font("bitmap6")
        g.set_pen(pens["white"])
        g.text("MINS", x0, 25, -1, 1)
        g.text("LATE", x0, 33, -1, 1)
    if t > POST_INTRO_MS:                               # wipe to the text, left to right
        g.set_pen(pens["black"])
        g.rectangle(0, 0, int(W * ease((t - POST_INTRO_MS) / POST_WIPE_MS)), H)


def draw_post(post, t):
    """A bot post: the burning-bus intro, then the text in still pages of four lines,
    numbers in amber, and a line along the bottom showing the time left."""
    total = MESSAGE_SECONDS * 1000
    g.set_pen(pens["black"])
    g.clear()
    if t < POST_INTRO_MS + POST_WIPE_MS:
        post_intro(post, t)
        i75.update()
        return
    if "pages" not in post:                             # worked out once per post
        post["pages"] = make_pages(post["text"], "bristolbusbot.live")
    rt = t - POST_INTRO_MS - POST_WIPE_MS
    paged(post["pages"], rt, total - POST_INTRO_MS - POST_WIPE_MS - 1500, 1, 11, "white", True)
    post_header(post)
    left = max(0, W - W * t // total)
    g.set_pen(pen(90, 200, 255, 0.35))
    g.line(0, H - 1, W - 1, H - 1)
    if left:
        g.set_pen(pens["cyan"])
        g.rectangle(0, H - 1, left, 1)
    i75.update()


# ---------------------------------------------------------------- departures
# Layout (LED pixels): header y0-7, the next bus in a band at y9-19, an approach bar
# at y21, then three more rows. See the Busboard Display design system.
HERO_Y = 9
BAR_Y = 21
ROW_Y = [24, 32, 40]
SLIDE_MS = 450       # rows slide up when the next bus goes
SCROLL_SPEED = 18      # pixels per second
SCROLL_PAUSE = 1500    # ms to hold at each end of a scroll

# Shorter forms for common words, so fewer names need to scroll at all.
ABBREVIATIONS = [
    ("Bus Station", "Bus Stn"), ("Railway Station", "Rly Stn"), ("Station", "Stn"),
    ("Trading Estate", "Trd Est"), ("Industrial Estate", "Ind Est"),
    ("Shopping Centre", "Shop Ctr"), ("City Centre", "City Ctr"), ("Centre", "Ctr"),
    ("Hospital", "Hosp"), ("Park & Ride", "P&R"), ("Leisure Park", "Leis Pk"),
    ("Road", "Rd"), ("Street", "St"), ("Avenue", "Ave"), ("Lane", "Ln"),
    (", ", " "),
]


def shorten(s):
    if not getattr(config, "ABBREVIATE", True):
        return s
    for long, short in ABBREVIATIONS:
        s = s.replace(long, short)
    return s


def server_seconds(board, age_s):
    """Seconds since midnight, advanced from the site's last_updated."""
    try:
        hh = int(board["updated"][11:13])
        mm = int(board["updated"][14:16])
        ss = int(board["updated"][17:19])
    except (ValueError, IndexError, TypeError):
        return None
    return (hh * 3600 + mm * 60 + ss + int(age_s)) % 86400


def hhmm(minute):
    return "%02d:%02d" % (minute // 60, minute % 60)


def server_clock(board, age_s):
    total = server_seconds(board, age_s)
    if total is None:
        return None, None
    return total // 60, hhmm(total // 60)


def to_minutes(v):
    """A NIGHT_START / NIGHT_END setting as minutes since midnight:
    23 (an hour) -> 1380, "00:30" -> 30, None -> None."""
    if v is None:
        return None
    if isinstance(v, str):
        hh, mm = v.split(":")
        return int(hh) * 60 + int(mm)
    return int(v) * 60


def is_night(minute):
    """Is this minute of the day (0-1439) inside NIGHT_START to NIGHT_END?"""
    start = to_minutes(getattr(config, "NIGHT_START", None))
    end = to_minutes(getattr(config, "NIGHT_END", None))
    if start is None or end is None or minute is None:
        return False
    if start > end:
        return minute >= start or minute < end
    return start <= minute < end


def scroll_pos(elapsed, travel):
    """Hold, scroll left, hold. Returns (x offset, finished)."""
    scroll_ms = travel * 1000 // SCROLL_SPEED
    if elapsed < SCROLL_PAUSE:
        return 0, False
    if elapsed < SCROLL_PAUSE + scroll_ms:
        return (elapsed - SCROLL_PAUSE) * SCROLL_SPEED // 1000, False
    if elapsed < 2 * SCROLL_PAUSE + scroll_ms:
        return travel, False
    return travel, True


def clipped_text(s, x, y, w, offset):
    """Draw s inside a w-pixel-wide box starting at x, shifted left by offset."""
    g.set_clip(x, y, w, 7)
    g.text(s, x - offset, y, -1, 1)
    g.remove_clip()


anim = {"head_t": 0, "row_i": 0, "row_t": 0,                    # scrolling state, kept between frames
        "where": False, "where_t": 0,                            # next bus: showing where it is, since when
        "hero": None, "prev": None, "slide_t": None}             # the next bus, and the one that just left


def live_bars(x, base, t, level=1.0):
    """The 5x5 'live' glyph: three bars, 1, 3 and 5 high, lighting up in turn."""
    lit = (1, 2, 3, 3)[(t // 260) % 4]
    for b, h in enumerate((1, 3, 5)):
        g.set_pen(col("green" if b < lit else "green_dim", level))
        g.rectangle(x + b * 2, base - h, 1, h)


def when_parts(r):
    """(number or time, unit) for a departure: ("Due", ""), ("4", "m") or ("18:35", "")."""
    mins = r[0]
    if mins <= 0:
        return "Due", ""
    if mins < 60:
        return str(mins), "m"
    return r[4] or "--", ""


DEST_SHOW_MS = 5000    # the next bus's destination shows at least this long...
WHERE_SHOW_MS = 3500   # ...then where the bus is now, for this long
SWAP_MS = 200          # the new text slides up into place


def where_text(r, here):
    """'at Baden Rd' for a live bus whose position we know, else None."""
    stop = r[5] if len(r) > 5 else None
    if not (r[3] and stop):
        return None
    stop = shorten(stop)
    return "at your stop" if stop == here else "at " + stop


def draw_hero(r, now, level, here=""):
    """The next bus, big: yellow route chip, destination (taking turns with where
    the bus is now, for live buses), minutes or a pulsing Due chip."""
    eta, line, dest, live = r[0], r[1], r[2], r[3]
    y = HERO_Y
    g.set_font("bitmap8")
    lw = text_width(line)
    g.set_pen(col("yellow", level))
    g.rectangle(0, y, lw + 4, 11)
    g.set_pen(pens["black"])
    g.text(line, 2, y + 2, -1, 1)

    num, unit = when_parts(r)
    if num == "Due":                                     # breathes between 65% and 100%
        pulse = 0.65 + 0.35 * (0.5 + 0.5 * math.cos(now / 500 * math.pi))
        dw = text_width("Due")
        rx = W - dw - 4
        g.set_pen(col("green", level * pulse))
        g.rectangle(rx, y, dw + 4, 11)
        g.set_pen(pens["black"])
        g.text("Due", rx + 2, y + 2, -1, 1)
    else:
        g.set_font("bitmap6")
        uw = text_width(unit) + 1 if unit else 0
        g.set_font("bitmap8")
        rx = W - uw - text_width(num)
        g.set_pen(col("green" if live else "amber", level))
        g.text(num, rx, y + 2, -1, 1)
        if unit:
            g.set_font("bitmap6")
            g.text(unit, W - uw + 1, y + 3, -1, 1)
            g.set_font("bitmap8")
        if live:
            rx -= 7
            live_bars(rx, y + 9, now, level)

    # destination and "at <stop>" take turns; a long one scrolls before its turn ends
    dest = shorten(dest)
    where = where_text(r, here)
    if where is None:
        anim["where"] = False
    dx = lw + 7
    dw = rx - dx - 3
    texts = [(dest, "white" if live else "grey_text"), (where, "cyan")]
    showing = 1 if anim["where"] else 0
    el = time.ticks_diff(now, anim["where_t"])
    travel = text_width(texts[showing][0]) - dw
    if travel > 0:
        off, done = scroll_pos(el, travel)
    else:
        off, done = 0, el >= (WHERE_SHOW_MS if showing else DEST_SHOW_MS)
    if done:                                             # next turn (or scroll again)
        if where is not None:
            anim["where"] = not anim["where"]
            showing = 1 - showing
        anim["where_t"] = now
        el, off = 0, 0
    g.set_clip(dx, y, dw, 11)
    rise = 0
    if where is not None and el < SWAP_MS:               # the old text moves up and out
        rise = int(11 * (1 - ease(el / SWAP_MS)))
        old, old_colour = texts[1 - showing]
        g.set_pen(col(old_colour, level))
        g.text(old, dx, y + 2 + rise - 11, -1, 1)
    text, colour = texts[showing]
    g.set_pen(col(colour, level))
    g.text(text, dx - off, y + 2 + rise, -1, 1)
    g.remove_clip()
    g.set_font("bitmap6")


def bar_fill(r):
    """How much of the approach bar to light: full when due, 1/15 more each minute nearer."""
    return 1.0 if r[0] <= 0 else max(0.06, min(1.0, 1 - r[0] / 15))


def approach_bar(r, fill, now):
    g.set_pen(pens["green_dim"] if r[3] else pen(150, 85, 0, 0.6))
    g.line(0, BAR_Y, W - 1, BAR_Y)
    n = int(W * fill + 0.5)
    if n > 0:
        g.set_pen(pens["green"] if r[3] else pens["amber"])
        g.rectangle(0, BAR_Y, n, 1)
    if r[0] <= 0:                                        # due: a white comet runs along it
        cx = (now % 1200) * (W + 8) // 1200 - 4
        g.set_pen(pens["white"])
        g.rectangle(max(0, cx - 2), BAR_Y, max(0, min(cx + 1, W) - max(0, cx - 2)), 1)


def draw(board, age_s, stale, offline, now):
    g.set_font("bitmap6")
    g.set_pen(pens["black"])
    g.clear()
    _, clock = server_clock(board, age_s)
    clock = clock or ""

    # header: clock (colon blinks) and stop name (scrolls if too long)
    cw = text_width(clock)
    cx = W - cw
    g.set_pen(pens["white"])
    g.text(clock, cx, 0, -1, 1)
    if clock and (now // 1000) % 2:
        g.set_pen(pens["black"])
        g.text(":", cx + text_width(clock[:2]), 0, -1, 1)

    name = shorten(board["name"])
    name_w = cx - 3
    travel = text_width(name) - name_w
    g.set_pen(pens["amber"])
    if travel > 0:
        off, done = scroll_pos(time.ticks_diff(now, anim["head_t"]), travel)
        if done:
            anim["head_t"] = now
        clipped_text(name, 0, 0, name_w, off)
    else:
        g.text(name, 0, 0, -1, 1)
    g.set_pen(pens["grey"])
    g.line(0, 7, W, 7)

    # status dot under the clock: red = offline, amber = old data
    if offline or stale:
        g.set_pen(pens["red"] if offline else pens["amber"])
        g.rectangle(W - 2, 8, 2, 2)

    # departures: the next one big, then three more
    rows = []
    for r in board["rows"]:
        mins = r[0] - age_s // 60
        if mins >= -1:
            rows.append((mins, r[1], r[2], r[3], r[4], r[5] if len(r) > 5 else None))
        if len(rows) == 1 + len(ROW_Y):
            break
    if not rows:
        anim["hero"] = None
        g.set_pen(pens["grey_text"])
        g.text("No buses due", 0, 24, -1, 1)
        i75.update()
        return

    # when the next bus changes (it's gone), cross-fade the hero and slide the rows up
    hero = rows[0]
    if anim["hero"] and (anim["hero"][1], anim["hero"][2]) != (hero[1], hero[2]):
        anim["prev"] = anim["hero"]
        anim["slide_t"] = now
        anim["where"], anim["where_t"] = False, now      # a new bus starts with its destination
        anim["row_i"] = -1
    anim["hero"] = hero
    p = 1.0
    if anim["slide_t"] is not None:
        p = time.ticks_diff(now, anim["slide_t"]) / SLIDE_MS
        if p >= 1:
            anim["slide_t"] = None
            p = 1.0
    here = shorten(board["name"])
    if p < 0.5:
        draw_hero(anim["prev"], now, 1 - ease(p * 2), here)
    else:
        draw_hero(hero, now, ease(p * 2 - 1) if p < 1 else 1.0, here)
    fill = bar_fill(hero)
    if p < 1:
        before = bar_fill(anim["prev"])
        fill = before + (fill - before) * ease(p)
    approach_bar(hero, fill, now)

    small = rows[1:]
    shift = int(8 * (1 - ease(p)) + 0.5)
    route_w = 0
    for r in small:
        route_w = max(route_w, text_width(r[1]))
    laid_out = []
    overflowing = []
    for i, r in enumerate(small):
        num, unit = when_parts(r)
        when = num + unit
        right = text_width(when) + (7 if r[3] and unit else 0)
        dest = shorten(r[2])
        dest_w = W - route_w - 3 - right - 3
        if text_width(dest) > dest_w:
            overflowing.append(i)
        laid_out.append((r, when, dest, dest_w))

    # only one row scrolls at a time; move on to the next when it finishes
    if overflowing and anim["row_i"] not in overflowing:
        anim["row_i"] = overflowing[0]
        anim["row_t"] = now

    for i, (r, when, dest, dest_w) in enumerate(laid_out):
        y = ROW_Y[i] + shift
        if y > H - 7:
            continue
        live = r[3]
        g.set_pen(pens["yellow"])
        g.text(r[1], 0, y, -1, 1)
        if when == "Due":                                # breathes, doesn't blink
            g.set_pen(col("green", 0.55 + 0.45 * (0.5 + 0.5 * math.cos(now / 500 * math.pi))))
        else:
            g.set_pen(pens["green"] if live else pens["amber"])
        tx = W - text_width(when)
        g.text(when, tx, y, -1, 1)
        if live and when != "Due" and r[0] < 60:
            live_bars(tx - 7, y + 6, now + i * 300)
        g.set_pen(pens["white"] if live else pens["grey_text"])
        dx = route_w + 3
        if i == anim["row_i"] and i in overflowing:
            off, done = scroll_pos(time.ticks_diff(now, anim["row_t"]), text_width(dest) - dest_w)
            clipped_text(dest, dx, y, dest_w, off)
            if done:
                nxt = overflowing.index(i) + 1
                anim["row_i"] = overflowing[nxt % len(overflowing)]
                anim["row_t"] = now
        else:
            g.text(fit(dest, dest_w), dx, y, -1, 1)
    i75.update()


# ---------------------------------------------------------------- wifi
rp2.country("GB")
wlan = network.WLAN(network.STA_IF)


def wifi_connect(while_waiting=None):
    """Join WiFi. while_waiting(t) is called every 100 ms so a screen can animate."""
    if wlan.isconnected():
        return True
    if not config.WIFI_SSID:
        raise OSError("No WiFi set up")
    wlan.active(True)
    wlan.config(pm=0xa11140)
    wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)
    for i in range(300):                      # up to 30 seconds
        if wlan.isconnected():
            return True
        if while_waiting:
            while_waiting(i * 100)
        time.sleep(0.1)
    status = wlan.status()
    try:
        wlan.disconnect()
        wlan.active(False)
    except Exception:
        pass
    raise OSError("No WiFi (" + str(status) + ")")


# ---------------------------------------------------------------- data
def get_url(url):
    gc.collect()
    r = requests.get(url, headers={"User-Agent": "busboard/1.0"})
    try:
        if r.status_code != 200:
            raise OSError("HTTP " + str(r.status_code))
        return r.text
    finally:
        r.close()


def get_json(path):
    return json.loads(get_url(config.BASE_URL + path))


def merge(live, sched):
    """Same rule as mergeDepartures() in the website's app.js:
    keep every live bus; drop a timetabled one if a live bus on the same
    line is within 5 minutes of it; sort by minutes to go."""
    used = set()
    out = []
    for lv in live:
        for i, s in enumerate(sched):
            if i in used:
                continue
            if s.get("line") == lv.get("line") and abs(s.get("eta_mins", 999) - lv.get("eta_mins", 0)) <= 5:
                used.add(i)
                break
        out.append((lv.get("eta_mins", 0), lv.get("line", ""), lv.get("destination", ""), True, None,
                    lv.get("current_stop")))
    for i, s in enumerate(sched):
        if i not in used:
            out.append((s.get("eta_mins", 0), s.get("line", ""), s.get("destination", ""), False,
                        s.get("scheduled_time"), None))
    out.sort(key=lambda d: d[0])
    return out


def retry_after(board, error):
    """Seconds until the next try after a failed fetch. Retry quickly only
    when there is nothing on screen yet, and never after "HTTP 429": the
    site is asking us to slow down."""
    if board is None and "HTTP 429" not in (error or ""):
        return 10
    return REFRESH_SECONDS


def fetch_board():
    if not config.STOP_CODE:
        raise OSError("No stop set")
    live = get_json("/api/departures/" + config.STOP_CODE)
    sched = get_json("/api/scheduled-departures/" + config.STOP_CODE)
    name = live.get("stop_name") or sched.get("stop_name") or config.STOP_CODE
    updated = live.get("last_updated") or sched.get("last_updated") or ""
    rows = merge(live.get("departures", []), sched.get("scheduled_departures", []))
    del live, sched
    gc.collect()
    return {"name": name, "updated": updated, "rows": rows}


posts_state = {"seen": [], "primed": False}


def fetch_new_posts():
    """New bot posts since last time. The first call just remembers what's
    already there, so old posts aren't replayed when the board starts."""
    data = get_json("/api/busbot-posts")
    fresh = []
    for p in data.get("posts", []):
        key = p.get("postUrl") or p.get("timestamp")
        if not key or key in posts_state["seen"]:
            continue
        posts_state["seen"] = (posts_state["seen"] + [key])[-40:]
        if posts_state["primed"] and p.get("postText"):
            fresh.append({"line": clean(p.get("line") or "?")[:4],
                          "delay": p.get("delaySeconds") or 0,
                          "text": clean(p.get("postText"))})
    posts_state["primed"] = True
    fresh.reverse()              # the feed is newest first; show oldest first
    return fresh


ntfy = {"seen": [], "since": None}


def check_ntfy():
    """(title, text) of the newest ntfy message we haven't shown yet, or None."""
    since = ntfy["since"] or (str(NTFY_CHECK_SECONDS + 10) + "s")
    body = get_url("https://ntfy.sh/" + NTFY_TOPIC + "/json?poll=1&since=" + since)
    newest = None
    for line in body.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("event") != "message" or m.get("id") in ntfy["seen"]:
            continue
        ntfy["seen"] = (ntfy["seen"] + [m.get("id")])[-10:]
        ntfy["since"] = m.get("id")
        newest = (clean(m.get("title") or ""), clean(m.get("message") or ""))
    return newest


# ---------------------------------------------------------------- Christmas Day
# On 25 December no buses run, so the board shows festive scenes instead of the
# times, and flashes the jobs from the family's Christmas timeline at their times.
# It goes back to normal by itself on the 26th.
#
# The timeline is one tab of a Google Sheet, published to the web as CSV (the board
# can't sign in to Google). Its link arrives by ntfy and is kept in xmas.json.
# ntfy commands (send them as the message text):
#   xmas sheet <link>   use this published CSV link for the jobs
#   xmas preview / stop rehearse the whole day / leave the rehearsal early
#   xmas delay 15       move dinner only, 15 minutes later than the sheet
#   xmas served / reset sit down now / use the sheet's dinner time again
#   xmas off / xmas on  skip Christmas mode this year / bring it back
# The jobs are the rows under a header row with "Time" and "Task" columns (and
# optionally "Where", "Who" and "Helper"), whose time looks like 14:48.
XMAS_FILE = "xmas.json"
XMAS_SCENE_MS = 10000         # each festive scene stays up this long
XMAS_JOB_MS = 45000           # each job from the timeline stays up this long
XMAS_JOB_INTRO_MS = 3500      # the time and who's doing it, big, before the details
XMAS_JOB_LATE = 10            # a job is still shown up to this many minutes after its time
XMAS_SHEET_SECONDS = 300      # how often to read the sheet again (picks up edits)
XMAS_PREVIEW_MINUTES = 15
CHRISTMAS_DAY = getattr(config, "CHRISTMAS_DAY", True)

_saved = read_json(XMAS_FILE)
xmas = {"url": _saved.get("url"), "off": _saved.get("off"), "jobs": [], "error": None,
        "next_sheet": 0, "shown": [], "queue": [], "job": None, "preview": None,
        "delay": 0, "served": None, "arrival": None, "arrived": False}
del _saved

DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def board_date(board, age_s):
    """'YYYY-MM-DD' by the board's clock: the site's date, moved on past midnight
    if the last fetch was a while ago."""
    try:
        u = board["updated"]
        y, m, d = int(u[0:4]), int(u[5:7]), int(u[8:10])
        secs = int(u[11:13]) * 3600 + int(u[14:16]) * 60 + int(u[17:19]) + int(age_s)
    except (ValueError, IndexError, TypeError, KeyError):
        return None
    d += secs // 86400
    while d > DAYS_IN_MONTH[m - 1]:
        d -= DAYS_IN_MONTH[m - 1]
        m = m % 12 + 1
        if m == 1:
            y += 1
    return "%04d-%02d-%02d" % (y, m, d)


def christmas_on(board, age_s, now):
    """Show Christmas mode now? On 25 December (unless switched off this year),
    or while a preview is running."""
    if xmas["preview"] is not None:
        if time.ticks_diff(now, xmas["preview"]["start"]) < XMAS_PREVIEW_MINUTES * 60000:
            return True
        xmas["preview"] = None
    if not CHRISTMAS_DAY or board is None:
        return False
    date = board_date(board, age_s)
    return bool(date) and date[5:] == "12-25" and xmas["off"] != date[:4]


def save_xmas():
    try:
        with open(XMAS_FILE, "w") as f:
            json.dump({"url": xmas["url"], "off": xmas["off"]}, f)
    except OSError as e:
        print("couldn't save", XMAS_FILE, e)


def csv_rows(text):
    """Rows of a CSV file as lists of strings (handles "quoted, cells")."""
    row, cell, quoted, i, n = [], [], False, 0, len(text)
    while i < n:
        c = text[i]
        if quoted:
            if c == '"':
                if i + 1 < n and text[i + 1] == '"':
                    cell.append('"')
                    i += 1
                else:
                    quoted = False
            else:
                cell.append(c)
        elif c == '"':
            quoted = True
        elif c == ",":
            row.append("".join(cell))
            cell = []
        elif c == "\n":
            row.append("".join(cell))
            yield row
            row, cell = [], []
        elif c != "\r":
            cell.append(c)
        i += 1
    if cell or row:
        row.append("".join(cell))
        yield row


def clock_minutes(s):
    """'14:48' or '9:05' as minutes since midnight, else None."""
    s = s.strip()
    if len(s) not in (4, 5) or s[-3] != ":":
        return None
    try:
        hh, mm = int(s[:-3]), int(s[-2:])
    except ValueError:
        return None
    return hh * 60 + mm if 0 <= hh < 24 and 0 <= mm < 60 else None


def parse_timeline(text):
    """Jobs as (minute, where, task, who, helper), sorted by time."""
    cols = None
    jobs = []
    for row in csv_rows(text):
        low = [c.strip().lower() for c in row]
        if cols is None:
            if "time" in low and "task" in low:
                cols = {}
                for name in ("time", "where", "task", "who", "helper"):
                    if name in low:
                        cols[name] = low.index(name)
            continue
        cells = {}
        for name, i in cols.items():
            cells[name] = clean(row[i]) if i < len(row) else ""
        minute = clock_minutes(cells["time"])
        task = cells["task"]
        if minute is None or not task or task.lower().startswith("not needed"):
            continue
        jobs.append((minute, cells.get("where", ""), task, cells.get("who", ""), cells.get("helper", "")))
    jobs.sort(key=lambda j: j[0])
    return jobs[:80]


class _SheetRedirect(OSError):
    pass


def _sheet_header(line, headers):
    # Interrupt MicroPython requests before it follows Location with the old
    # Host header. Its OSError handler closes the socket before re-raising.
    if line[:9].lower() == b"location:":
        raise _SheetRedirect(line[9:].strip().decode())


def _sheet_request(url):
    headers = {"User-Agent": "busboard/1.0"}
    try:
        return requests.get(url, headers=headers, parse_headers=_sheet_header)
    except TypeError as e:
        # Some clients return the redirect directly without a header hook.
        if "parse_headers" not in str(e):
            raise
        return requests.get(url, headers=headers)


def get_sheet(url):
    gc.collect()
    for hop in range(6):  # initial request and at most five redirects
        try:
            r = _sheet_request(url)
        except _SheetRedirect as redirect:
            target = redirect.args[0]
        else:
            try:
                if r.status_code == 200:
                    return r.text
                if r.status_code not in (301, 302, 303, 307, 308):
                    raise OSError("HTTP " + str(r.status_code))
                target = r.headers.get("Location") or r.headers.get("location")
            finally:
                r.close()
        if not target or not target.startswith("https://"):
            raise OSError("Invalid sheet redirect")
        url = target
    raise OSError("Too many sheet redirects")


def read_sheet():
    """Fetch the timeline and keep its jobs. Returns a short note of how it went."""
    if not xmas["url"]:
        xmas["error"] = 'No sheet yet: send "xmas sheet <link>"'
        return xmas["error"]
    try:
        wifi_connect()
        body = get_sheet(xmas["url"])
        if body.lstrip()[:1] == "<":
            raise OSError("that link is a web page. Use File > Share > Publish to web, as CSV")
        jobs = parse_timeline(body)
        del body
        if jobs:
            xmas["jobs"] = jobs
            xmas["error"] = None
        else:
            xmas["error"] = "No jobs found: needs Time and Task columns"
    except Exception as e:
        xmas["error"] = "Sheet: " + (str(e) or e.__class__.__name__)
    gc.collect()
    print("christmas sheet:", xmas["error"] or len(xmas["jobs"]))
    return xmas["error"] or "%d jobs from the sheet" % len(xmas["jobs"])


def queue_due_jobs(minute):
    """Queue the jobs whose time has come (each once)."""
    for j in scheduled_jobs():
        key = "%d %s" % (j[0], j[2][:24])
        if j[0] <= minute < j[0] + XMAS_JOB_LATE and key not in xmas["shown"]:
            xmas["shown"] = (xmas["shown"] + [key])[-60:]
            xmas["queue"].append(j)


def next_jobs(minute, n):
    """The next n jobs at or after this minute."""
    jobs = scheduled_jobs()
    if minute is None:
        return jobs[:n]
    return [j for j in jobs if j[0] >= minute][:n]


def sheet_dinner():
    """When the main meal is served, from a job like "Mains served", or None."""
    # A successful sheet read replaces the list. Scan it once per refresh.
    if xmas.get("meal_jobs") is not xmas["jobs"]:
        xmas["meal_jobs"] = xmas["jobs"]
        xmas["meal"] = None
        for job in xmas["jobs"]:
            task = job[2].lower()
            if "mains served" in task or "dinner served" in task or "main course served" in task:
                xmas["meal"] = job
                break
        xmas["adjusted"] = None
    return xmas["meal"][0] if xmas["meal"] else None


def scheduled_jobs():
    """Keep cooking times intact. Move only the sheet's serving announcement."""
    jobs = xmas["jobs"]
    if xmas["preview"] or (not xmas["delay"] and xmas["served"] is None):
        return jobs
    if sheet_dinner() is None:
        return jobs
    if xmas.get("adjusted") is None:
        meal = xmas["meal"]
        adjusted = [j for j in jobs if j is not meal]
        if xmas["served"] is None:
            adjusted.append((dinner_minute(),) + meal[1:])
            adjusted.sort(key=lambda j: j[0])
        xmas["adjusted"] = adjusted
    return xmas["adjusted"]


def dinner_minute():
    if xmas["preview"]:
        return xmas["preview"]["dinner"]
    if xmas["served"] is not None:
        return xmas["served"]
    target = sheet_dinner()
    return target + xmas["delay"] if target is not None else None


def xmas_command(text, now, minute):
    """An ntfy message starting "xmas". Returns (title, text) to show as confirmation."""
    words = text.split()
    cmd = words[1].lower() if len(words) > 1 else ""
    year = (last_hour or "")[:4] or "?"
    if cmd == "sheet" and len(words) > 2:
        xmas["preview"] = None
        xmas["url"] = words[2]
        save_xmas()
        xmas["next_sheet"] = time.ticks_add(now, XMAS_SHEET_SECONDS * 1000)
        return ("Christmas sheet", "Saved. " + read_sheet())
    if cmd == "preview":
        result = read_sheet()
        xmas["preview"] = make_preview(time.ticks_ms())
        return ("15 min preview", result)
    if cmd == "stop":
        xmas["preview"] = None
        return ("Christmas", "Preview stopped.")
    if cmd in ("delay", "served", "reset"):
        if xmas["preview"]:
            return ("Preview only", "Send xmas stop before changing the real dinner time.")
        delay = 0
        served = None
        if cmd == "delay":
            target = sheet_dinner()
            if target is None:
                return ("Christmas", "No mains time in the sheet.")
            if len(words) != 3 or len(words[2]) > 4 or not words[2].isdigit():
                return ("Christmas", "Try xmas delay 15.")
            delay = int(words[2])
            if target + delay >= 1440:
                return ("Christmas", "Dinner must be before midnight.")
        if cmd == "served":
            if minute is None:
                return ("Christmas", "Waiting for the clock.")
            served = minute
        xmas.update(delay=delay, served=served, arrived=False, arrival=None, adjusted=None)
        if cmd == "served":
            return None  # go straight to the arrival animation
        if delay:
            return ("Service update", "Dinner at %s. %d min late due to roast potatoes."
                    % (hhmm(target + delay), delay))
        return ("Christmas", "Back to the sheet timetable.")
    if cmd == "off":
        xmas["off"] = year
        xmas["preview"] = None
        xmas["queue"], xmas["job"] = [], None
        save_xmas()
        return ("Christmas", "Christmas mode off for " + year + '. "xmas on" brings it back.')
    if cmd == "on":
        xmas["off"] = None
        save_xmas()
        return ("Christmas", "Christmas mode on for 25 December.")
    return ("Christmas", 'Try "xmas preview", "xmas sheet <link>", "xmas off" or "xmas on".')


def next_xmas_job(now):
    """The job to show now (taking the next from the queue when one ends), or None."""
    job = xmas["job"]
    if job and time.ticks_diff(now, job["at"]) >= XMAS_JOB_MS:
        job = xmas["job"] = None
    if xmas["arrival"] is not None:
        if time.ticks_diff(now, xmas["arrival"]) < XMAS_SCENE_MS:
            return None
        xmas["arrival"] = None
    if job is None and xmas["queue"]:
        job = xmas["job"] = {"job": xmas["queue"].pop(0), "at": now}
    return job


# -- pictures
SLEIGH = (
    "......w.........",
    ".....rr.........",
    "....rrrr........",
    "....rkkr........",
    "...rrwwrr.......",
    "g..rrrrrr....g..",
    "gSSSSSSSSSSSSSg.",
    ".gSSSSSSSSSSSg..",
    "..gggggggggggggg",
)
REINDEER = (
    (".......t.t",
     "........t.",
     "........bbR",
     "bbbbbbbbbb.",
     ".bbbbbbbb..",
     ".b.b..b.b..",
     ".b.b..b.b.."),
    (".......t.t",
     "........t.",
     "........bbR",
     "bbbbbbbbbb.",
     ".bbbbbbbb..",
     "b..b..b..b.",
     "b...b.b...b"),
)
SPRITE_COLOURS = {"w": "white", "r": "red", "k": "skin", "g": "gold", "S": "sleigh",
                  "t": "tan", "b": "brown", "R": "red"}
STARS = ((5, 3), (18, 9), (30, 2), (44, 7), (57, 3), (70, 10), (83, 4), (91, 13),
         (12, 15), (38, 14), (63, 16), (77, 1))
LIGHTS = ("red", "gold", "cyan", "green")


def sprite(rows, x, y):
    for dy, row in enumerate(rows):
        for dx, c in enumerate(row):
            if c != "." and 0 <= x + dx < W:
                g.set_pen(pens[SPRITE_COLOURS[c]])
                g.pixel(x + dx, y + dy)


def snow(t, count=22, top=0, bottom=H, level=1.0):
    """Snowflakes drifting down; each has its own speed and wobble."""
    g.set_pen(col("snow", level))
    span = bottom - top
    for k in range(count):
        speed = 5 + (k * 7) % 9                        # pixels a second
        y = top + (t * speed // 1000 + k * 13) % span
        x = (k * 29 + int(2 * math.sin(t / 900 + k))) % W
        g.pixel(x, y)


def ground(top):
    g.set_pen(col("snow", 0.55))
    g.rectangle(0, top, W, H - top)
    g.set_pen(col("snow"))
    g.line(0, top, W - 1, top)


def clock_text(clock, x, y, colour, now):
    """HH:MM with the colon blinking, like the times screen."""
    if not clock:
        return
    g.set_font("bitmap6")
    g.set_pen(pens[colour])
    g.text(clock, x, y, -1, 1)
    if (now // 1000) % 2:
        g.set_pen(pens["black"])
        g.text(":", x + text_width(clock[:2]), y, -1, 1)


def tree(cx, top, t):
    """A tree in three tiers, lights changing colour, and a twinkling star."""
    g.set_pen(pens["tree"])
    for ty, th, hw in ((top + 3, 8, 6), (top + 8, 9, 9), (top + 14, 10, 12)):
        for i in range(th):
            w = 1 + hw * i // (th - 1)
            g.rectangle(cx - w, ty + i, 2 * w + 1, 1)
    g.set_pen(pens["brown"])
    g.rectangle(cx - 2, top + 24, 5, 4)
    step = t // 500
    for k, (dx, dy) in enumerate(((-2, 6), (3, 9), (-5, 12), (1, 13), (6, 15), (-7, 18),
                                  (-2, 19), (4, 20), (9, 22), (-10, 22), (-4, 23), (1, 23))):
        g.set_pen(pens[LIGHTS[(k + step) % 4]])
        g.pixel(cx + dx, top + dy)
    g.set_pen(pens["gold"])
    g.rectangle(cx - 1, top + 1, 3, 1)
    g.rectangle(cx, top, 1, 3)
    if (t // 300) % 3 == 0:                           # the star glints
        g.set_pen(pens["white"])
        g.pixel(cx, top + 1)


def scene_tree(t, minute, clock, now):
    # Paint the far bus, tree and near bus in depth order.
    ground(40)
    dx = int(14*math.cos(t/1300))
    dy = int(5*math.sin(t/1300))
    far = -1 if math.sin(t/1300) > 0 else 1
    for side in (far, -far):
        x, y = 15 + dx*side, 31 + dy*side
        box("red" if side == 1 else "blue", x-5, y-3, 11, 6)
        for offset in (-4, -1, 2):
            box("gold", x+offset, y-2, 2, 1)
            box("cyan", x+offset, y, 2, 1)
        for offset in (-3, 3):
            box("grey_text", x+offset, y+2, 2, 2)
        if side == far:
            tree(15, 9, t)
    snow(t)
    g.set_font("bitmap8")
    g.set_pen(pens["red"])
    g.text("Merry", 34, 8, -1, 1)
    g.set_pen(pens["green"])
    g.text("Christmas", 34, 19, -1, 1)
    clock_text(clock, W - 26, 41, "black", now)


def scene_sleigh(t, minute, clock, now):
    step = t // 400
    for k, (x, y) in enumerate(STARS):
        if (k + step) % 5:
            g.set_pen(pens["white"] if (k + step) % 5 > 1 else pens["grey"])
            g.pixel(x, y)
    trip = 9000                                        # ms to fly across
    p = (t % trip) / trip
    x = int(-50 + p * (W + 52))
    y = 12 + int(4 * math.sin(p * 6.3))
    frame = (t // 200) % 2
    sprite(SLEIGH, x, y)
    g.set_pen(pens["gold"])
    g.line(x + 15, y + 6, x + 22, y + 3)               # reins
    sprite(REINDEER[frame], x + 20, y)
    sprite(REINDEER[1 - frame], x + 33, y - 1)
    ground(38)
    g.set_font("bitmap6")
    g.set_pen(pens["black"])
    g.text("No buses today!" if (t // 5000) % 2 == 0 else "Ho ho ho!", 2, 40, -1, 1)


def scene_logo(t, minute, clock, now):
    logo.draw(g, 0, 0, logo_pens, t)
    snow(t, 14)
    g.set_font("bitmap8")
    g.set_pen(pens["amber"])
    g.text("Merry", 40, 6, -1, 1)
    g.set_pen(pens["white"])
    g.text("Xmas!", 40, 16, -1, 1)
    g.set_font("bitmap6")
    g.set_pen(pens["grey"])
    g.line(40, 27, W - 2, 27)
    g.set_pen(pens["cyan"])
    g.text("Love, Bus", 40, 31, -1, 1)
    g.text("Bot", 40, 39, -1, 1)
    clock_text(clock, W - 26, 39, "white", now)


def job_label(j, width):
    """Short departure-board label. Keep the whole task for the actual alert."""
    task = j[2]
    for sep in (":", ",", ".", " (", " for ", " of the "):
        task = task.split(sep, 1)[0]
    return fit(wrap_lines(task.strip() or j[2], width)[0], width)


def job_line(j):
    when = "%02d:%02d " % (j[0] // 60, j[0] % 60)
    return when + job_label(j, W - 4 - text_width(when))


# Seven-segment clock: top, upper right, lower right, bottom, lower left,
# upper left, middle. Fixed-width digits keep the clock still as it ticks.
DIGITS = ("abcdef", "bc", "abged", "abgcd", "fgbc", "afgcd", "afgecd", "abc", "abcdefg", "abcdfg")


def dinner_clock(left):
    x = 9
    for c in "%02d:%02d:%02d" % (left//3600, left//60%60, left%60):
        if c == ":":
            box("gold", x, 10, 2, 2)
            box("gold", x, 15, 2, 2)
            x += 5
        else:
            lit = DIGITS[int(c)]
            for segment, y in (("a", 7), ("g", 12), ("d", 17)):
                if segment in lit:
                    box("gold", x+1, y, 7, 2)
            for segment, dx, y in (("f", 0, 8), ("b", 7, 8), ("e", 0, 13), ("c", 7, 13)):
                if segment in lit:
                    box("gold", x+dx, y, 2, 5)
            x += 12


def dinner_route(left, now):
    """A miniature bus approaches a steaming plate from 8am onwards."""
    span = max(1, (dinner_minute() - 480) * 60)
    x = 62 - min(62, left * 62 // span)
    box("snow", x+1, 20, 19, 1)
    box("red", x, 21, 21, 8)
    for dx in (1, 4, 7, 10, 13, 16):
        box("gold", x+dx, 22, 2, 2)
        box("cyan", x+dx, 26, 2, 2)
    box("black", x+13, 25, 8, 1)
    box("gold", x+14, 25, 4, 1)
    box("white", x+19, 28, 2, 1)
    for dx in (3, 14):
        box("black", x+dx, 28, 3, 2)
        box("white", x+dx+1, 29, 1, 1)
    for i in range(1, x, 4):
        box("green", i, 30, 2, 1)
    box("white", 84, 28, 12, 1)
    box("snow", 86, 29, 8, 1)
    box("brown", 86, 26, 8, 2)
    box("tan", 87, 25, 6, 2)
    box("gold", 88, 25, 3, 1)
    box("green", 84, 27, 2, 1)
    box("red", 94, 27, 2, 1)
    for i in range(3):
        y = 23 - (now//250+i)%3
        box("grey_text", 87+i*3, y, 1, 2)
        box("white", 88+i*3, y-1, 1, 1)


def timed_header(when, label):
    g.set_font("bitmap6")
    g.set_pen(pens["amber"])
    g.text(when, 1, 0, -1, 1)
    g.set_pen(pens["cyan"])
    g.text(fit(label, W-39), 38, 0, -1, 1)
    box("grey", 0, 8, W, 1)


def bus_stop(x, y):
    box("white", x, y+5, 1, 12)
    box("red", x-4, y, 9, 6)
    box("white", x-3, y+2, 7, 2)


def scene_arrival(t, minute, clock, now):
    timed_header(hhmm(dinner_minute()), "Platform 1")
    caption("Christmas dinner", 11, "white")
    for i in range(14):
        box(LIGHTS[i%4], (i*23+t//170)%W, 20+(t//70+i*11)%16, 1, 2)
    bus_stop(77, 19)
    decker(int(66*ease(t/4700))-24, 22, min(4700, t))
    box("grey", 0, 36, W, 1)
    if t >= 4700:
        disc("brown", 89, 31, 4)
        box("white", 86, 28, 7, 2)
        box("red", 88, 26, 2, 2)
        for i in range(3):
            step = (t-4700-i*850)//150
            if 0 <= step < 19:
                box("skin", 65+step, 29, 2, 2)
                box(LIGHTS[i], 65+step, 31, 2, 3)
                box("white", 65+step+step%2, 34, 1, 2)
        caption("Take your seats!", 39, "green")
    else:
        caption("Now arriving", 39, "gold")


def food_coma(t):
    g.set_font("bitmap8")
    g.set_pen(pens["gold"])
    g.text("Food coma", 1, 2, -1, 1)
    g.set_font("bitmap6")
    g.set_pen(pens["white"])
    g.text("Service", 1, 13, -1, 1)
    g.text("suspended", 1, 21, -1, 1)
    decker(61, 14 + int(math.sin(t/550) > .15), 0)
    for i in range(3):
        p = (t//200+4*i)%12
        g.set_pen(pens[("grey_text", "cyan", "snow")[p//4]])
        g.text("z", 76+p, 9-p*9//11, -1, 1)


def scene_countdown(t, minute, clock, now):
    """Dinner countdown and the next two jobs."""
    box("grey", 0, 30, W, 1)
    dinner = dinner_minute()
    if dinner is not None and minute is not None and minute < dinner:
        left = (dinner-minute)*60 - xmas.get("second", 0)
        heading = "Sitting down in"
        if left <= 600:
            heading = "LAST ORDERS"
        elif left <= 3600:
            heading = "Final approach"
        caption(heading, 0, "red" if left <= 600 else "green")
        dinner_clock(left)
        dinner_route(left, now)
    elif dinner is not None and minute is not None and minute < dinner + 90:
        food_coma(t)
    else:
        caption("Merry Christmas!", 3, "green")
        if clock:
            caption(clock, 15, "white")
    g.set_font("bitmap6")
    upcoming = next_jobs(minute, 2)
    if upcoming:
        for i, j in enumerate(upcoming):
            line = fit(job_line(j), W)
            g.set_pen(pens["amber"])
            g.text(line[:5], 0, 31 + i * 8, -1, 1)
            g.set_pen(pens["white"])
            g.text(line[5:], text_width(line[:5]), 31 + i * 8, -1, 1)
    elif xmas["error"]:
        g.set_pen(pens["grey_text"])
        g.text(xmas["error"][:60], 0, 31, W, 1)
    else:
        g.set_pen(pens["grey_text"])
        g.text("No more jobs!", 0, 31, -1, 1)


# Little Christmas films. The bottom nine pixels are the destination blind.
def box(colour, x, y, w, h):
    g.set_pen(pens[colour])
    g.rectangle(x, y, w, h)


def disc(colour, x, y, radius):
    g.set_pen(pens[colour])
    for dy in range(-radius, radius + 1):
        dx = int(math.sqrt(radius * radius - dy * dy))
        g.rectangle(x - dx, y + dy, 2 * dx + 1, 1)


def caption(text, y=40, colour="amber"):
    g.set_font("bitmap6")
    g.set_pen(pens[colour])
    g.text(text, (W - text_width(text)) // 2, y, -1, 1)


def decker(x, y, t, paint="red"):
    # 24 x 14, facing right. Lit saloons, destination blind and wheel hubs.
    box(paint, x, y + 1, 24, 11)
    box("snow", x + 1, y, 21, 1)
    box("black", x + 15, y + 6, 9, 5)
    box("gold", x + 16, y + 6, 5, 1)
    box("cyan", x + 21, y + 7, 3, 3)
    for i in range(5):
        box("blue", x + 1 + 4*i, y + 2, 3, 3)
        box("gold", x + 1 + 4*i, y + 2, 3, 2)
        if i < 3:
            box("black", x + 1 + 4*i, y + 7, 3, 3)
            box("cyan", x + 1 + 4*i, y + 7, 2, 2)
    box("white", x + 22, y + 10, 2, 1)
    for axle in (5, 18):
        disc("black", x + axle, y + 12, 2)
        box("grey_text", x + axle, y + 12, 1 + t // 110 % 2, 1)


def winter_road(t):
    snow(t, 17, 0, 34)
    box("snow", 0, 36, W, 2)
    for i in range(7):
        box("grey", i * 16 - t // 50 % 16, 38, 6, 1)


def scene_plaza(t, minute, clock, now):
    winter_road(t)
    for i in range(3):
        x = 57 + i * 10
        y = 8 + abs(i - 1) * 5
        box("blue", x, y, 10, 36-y)
        for floor in range(6):
            if t > floor * 400 + i * 150:
                box("gold", x+2, 32 - floor*3, 6, 1)
    box("black", 68, 9, 6, 27)
    box("cyan", 69, 10 + min(21, t//260), 4, 4)
    if t > 2400:
        for k in range(3):
            r = (t//75 + 6*k)%19
            if r < 15:
                for i in range(10):
                    box(LIGHTS[(k+i%2)%4], 43+k*20 + int(r*math.cos(i*.628)),
                        7 + int(r*math.sin(i*.628)) + r*r//24, 2, 2)
    decker(min(31, t // 85 - 24), 22, min(t, 4675))
    if t > 4100:
        x = min(3, (t-4100)//65-24)
        decker(x, 22, min(t, 5855), "blue")
        box("white", x, 27, 15, 2)
        box("cyan" if t//360%2 else "blue", x+9, 20, 6, 2)
    caption("X1  Nakatomi Plaza" if t < 6200 else "Lift out of order")


def scene_speed(t, minute, clock, now):
    winter_road(t * 5)
    speed = 50 + abs(t % 4800 - 2400) // 230
    caption("%d MPH" % speed, 2, "red" if speed < 53 else "green")
    box("grey", 18, 12, 60, 2)
    box("gold", 18, 12, speed - 10, 2)
    box("red", 58, 10, 1, 6)
    for i in range(4):
        box("grey_text", (i*29 - t//6) % 110 - 14, 19 + 4*i, 12, 1)
    decker(36 + int(13*math.sin(t/600)), 21 + t//120%2, t)
    caption("Do not stop" if speed > 52 else "NO BELL PLEASE")


def scene_timebus(t, minute, clock, now):
    winter_road(t)
    if t < 5500:
        caption("%d MPH" % min(88, t//60), 4, "cyan")
        decker(-24 + (t//50)**2//125, 22, t)
    else:
        for x in range(0, 90, 3):
            h = (x*7 + t//70) % 8 + 1
            box("red", x, 36-h, 3, h)
            box("gold", x, 36-h//2, 2, h//2+1)
        caption("Next bus", 5, "white")
        caption("1985", 15, "cyan")
    if 5150 <= t < 6200:
        for i in range(7):
            x, y = 77, 27
            g.set_pen(pens["cyan" if i%2 else "blue"])
            for k in range(5):
                dx = int(6*math.cos(i*.90)) + (t//120+k*7+i)%5-2
                dy = int(5*math.sin(i*.90)) + (t//120+k*3+i)%5-2
                y2 = min(37, y+dy)
                g.line(x, y, x+dx, y2)
                x, y = x+dx, y2
    caption("Time diversion")


def scene_cliff(t, minute, clock, now):
    snow(t, 16, 0, 38)
    box("brown", 0, 26, 72, 12)
    box("snow", 0, 25, 72, 2)
    for i, colour in enumerate(("red", "white", "blue")):
        x = min(t//55 - 24, 59) - i*27
        decker(x, 11, min(t, 4565), colour)
    if t > 4800:
        caption("!", 2 + t//300%2, "gold")
        for i in range(3):
            box("tan", 73+i*3, 26 + (t//85 + i*5)%12, 2, 2)
    caption("The Bristol Job" if t < 4900 else "End of the line")


def scene_rail(t, minute, clock, now):
    winter_road(t)
    if t < 5000:
        x = t//40 - 23
        box("tree", x, 19, 11, 13)
        box("gold", x+2, 21, 6, 5)
        box("green_dim", x+11, 24, 15, 8)
        box("red", x+21, 19, 4, 6)
        box("red", x+19, 18, 8, 2)
        for i in range(4):
            disc("grey_text", x+4+i*6, 33, 3)
            disc("snow", x+22-i*6, 15-i*3-t//150%3, i+1)
        caption("Polar service")
    else:
        decker(min(36, (t-5000)//40-24), 22, min(t, 7400))
        caption("Rail replacement")


def scene_rescue(t, minute, clock, now):
    winter_road(t)
    sprite(SLEIGH, 6, 26)
    box("black", 9, 26, 6, 5)
    for i in range(3):
        disc("grey", 8+i*3, 23-(t//180+5*i)%14, 1+i)
    bus_stop(79, 19)
    x = min(39, (t-2100)//55-24) + max(0, t-7200)//40
    decker(x, 22, min(t, 5565)+max(0, t-7200))
    if t < 6600:
        sx = min(66, 22+t//45) - max(0, t-5600)//90
        watch = 2100<t<5500 and t//850%2
        sprite(SLEIGH[:5], sx-5, 23 + int(watch))
        box("red", sx-1, 28, 6, 6)
        box("white", sx-1, 32, 6, 1)
        box("red", sx-4, 29, 4, 2)
        box("gold", sx-5, 27 if watch else 30, 2, 2)
        for dx in (-1, 3):
            box("grey_text", sx+dx, 34, 2, 2)
    else:
        sprite(SLEIGH[:5], x+12, 23)
    caption("Sleigh failure" if t < 4000 else "N25  North Pole")
    caption("BUS STOP" if t < 4000 else "Last one tonight", 4, "white")


def scene_miracle(t, minute, clock, now):
    winter_road(t)
    for i in range(3):
        decker(min(65, t//47-24) - 28*i, 22, min(t, 4183))
    if t > 4300:
        caption("All on time", 5, "green")
    caption("Due  Due  Due" if t < 4300 else "A Bristol miracle")


def scene_clifton(t, minute, clock, now):
    snow(t, 12, 0, 38)
    y = max(16, 49-t//155)
    disc("brown", 48, y, 14)
    for i in range(-2, 3):
        disc("white", 48+i*4, y-8+abs(i), 5)
    for i in (-1, 1):
        box("tree", 48+i*4-3, y-15, 7, 3)
        disc("red", 48+i*2, y-13, 2)
    bx = t//80 - 12
    by = 7 + int(3*math.sin(t/650))
    disc("red", bx, by, 5)
    box("gold", bx-1, by-5, 3, 11)
    box("tan", bx-1, by+7, 3, 2)
    for x in range(0, W, 3):
        top = 18 - (x-48)**2//64 if 17 <= x <= 79 else 21-min(x,95-x)
        box("grey", x, top, 1, 31-top)
        box("white" if (x+t//230)%7 == 0 else "gold", x, top, 2, 1)
    for x in (14, 76):
        box("tan", x, 4, 6, 34)
        box("snow", x-1, 3, 8, 2)
        box("black", x+2, 9, 2, 19)
    box("white", 0, 31, W, 1)
    box("black", 20, 32, 56, 7)
    for i in range(14):
        box("amber_dim" if i%4 == 0 else "blue", 20+i*4, 33+(i*7+t//260)%5, 3, 1)
    decker(t//84-24, 17, t)
    box("black", 0, 38, W, 10)
    caption("Clifton" if t < 4200 else "Pudding rising")


def scene_sprouts(t, minute, clock, now):
    winter_road(t*2)
    x = int(7*math.sin(t/550))
    for i in range(3):
        cx = 45 - i*20 + x
        cy = 28 - int(17*abs(math.sin(t/430+i)))
        disc("tree", cx, cy, 8)
        disc("green", cx-2, cy-2, 5)
        for dx in (1, 5):
            box("white", cx+dx, cy-3, 2, 4)
            box("black", cx+dx+1, cy-2, 1, 2)
        box("black", cx+2, cy+3, 3, 1)
        g.set_pen(pens["black"])
        g.line(cx, cy-5, cx+3, cy-3)
        g.line(cx+4, cy-3, cx+7, cy-5)
    dash = max(0, t-6500)//100
    decker(65+x+dash*dash//27, 21+t//110%2, t)
    caption("Sprouts in pursuit")


def scene_gravy(t, minute, clock, now):
    winter_road(t)
    decker(min(38, t//60-24), 22, min(t, 3720))
    for x in range(0, W, 3):
        y = max(23, 37-t//500) + int(2*math.sin(x/7+t/350))
        box("brown", x, y, 3, 39-y)
        box("tan", x, y, 3, 1)
    caption("Gravy warning" if t < 4200 else "Via roasties")
    if t > 4200:
        caption("DIVERTED", 6, "red")


def scene_flight(t, minute, clock, now):
    disc("snow", 68, 15, 13)
    disc("grey_text", 73, 10, 3)
    snow(t, 17, 0, 38)
    for i in range(11):
        box("blue", (10*i-t//130)%110-10, 30+i%5, 8, 5)
    x = t//68-24
    y = 14 + int(6*math.sin(t/1200))
    decker(x, y, t)
    g.set_pen(pens["red"])
    g.line(x-12, y+6, x, y+9)
    disc("white", x-18, y+7, 6)
    disc("white", x-18, y, 4)
    box("amber", x-15, y, 4, 1)
    box("black", x-17, y-2, 1, 1)
    box("red", x-22, y+3, 9, 2)
    caption("Flying tonight" if t < 4500 else "Single or return?")


def scene_disruption(t, minute, clock, now):
    route, delay, a, b, c = (("X1", 0, "North Pole", "Cancelled", "Reindeer strike"),
                              ("M1", 0, "Cribbs", "Diverted via", "Bethlehem"),
                              ("N25", 1500, "Severe delays", "Excessive", "merriment"))[t//3400%3]
    post_header({"line": route, "delay": delay})
    caption(a, 13, "white")
    caption(b, 24, "red")
    caption(c, 35)
    box("cyan", 0, 47, W - t%3400*W//3400, 1)


def scene_abduction(t, minute, clock, now):
    winter_road(t)
    y = max(6, 22-max(0, t-3500)//210)
    if 2700 < t < 7500:
        for i in range(7):
            box("green_dim", 36+i*4, 10, 2, 25)
    if t < 7500:
        decker(min(36, t//45-24), y, min(t, 2700))
    x = min(48, t//42-12) + max(0, t-7500)//30
    disc("cyan", x, 7, 6)
    box("grey_text", x-17, 6, 34, 5)
    for i in range(7):
        box(LIGHTS[(i+t//150)%4], x-14+i*4, 9, 2, 2)
    caption("Beam me up" if t < 6000 else "Fare evasion")


XMAS_SCENES = (scene_tree, scene_sleigh, scene_logo, scene_plaza, scene_speed,
               scene_cliff, scene_rail, scene_rescue, scene_miracle, scene_clifton,
               scene_sprouts, scene_gravy, scene_flight, scene_disruption)
XMAS_RARE = (scene_timebus, scene_abduction)


def next_scene(slot):
    # Shuffle without repeats, but keep the timetable every fourth scene.
    import random
    if slot % 4 == 0:
        return scene_countdown
    if random.getrandbits(12) < 2:
        return XMAS_RARE[random.getrandbits(1)]
    if not xmas.get("films"):
        xmas["films"] = list(XMAS_SCENES)
    films = xmas["films"]
    return films.pop(random.getrandbits(16) % len(films))


def make_preview(now):
    """Build a 90-slot rehearsal. Leave the real reminder queue untouched."""
    dinner = sheet_dinner()
    if dinner is None:
        dinner = 15*60 + 20
    jobs = xmas["jobs"]
    before = [j for j in jobs if j[0] < dinner]
    after = [j for j in jobs if j[0] >= dinner]
    start = max(0, min(8*60, dinner-60, before[0][0] if before else dinner))
    end = min(1439, max(dinner+120, after[-1][0] if after else dinner))
    plan = []
    films = XMAS_SCENES + XMAS_RARE

    def section(rows, count, first, last, film):
        # Space reminders through the run, filling gaps with films and clocks.
        # Sample unusually busy sheets so every film still gets a turn.
        n = min(len(rows), count//2)
        marks = {}
        for i in range(n):
            marks[(i+1)*count//(n+1)] = rows[i*(len(rows)-1)//max(1, n-1)]
        anchor = -1
        seconds = first
        gap = 0 if not plan else 1
        for slot in range(count):
            if slot in marks:
                job = marks[slot]
                seconds = job[0]*60
                anchor = slot
                plan.append((seconds, job))
            else:
                ahead = slot+1
                while ahead < count and ahead not in marks:
                    ahead += 1
                target = marks[ahead][0]*60 if ahead < count else last
                at = seconds + (target-seconds)*(slot-anchor)//(ahead-anchor)
                if gap % 2 == 0:
                    scene = scene_countdown
                else:
                    scene = films[film % len(films)]
                    film += 1
                gap += 1
                plan.append((at, scene))
        return film

    meal = dinner*60
    film = section(before, 72, start*60, max(0, meal-60), 0)
    plan.extend(((max(0, meal-60), scene_countdown), (max(0, meal-10), scene_countdown),
                 (meal, scene_arrival), (meal, scene_countdown)))
    section(after, 14, meal, end*60, film)
    return {"start": now, "dinner": dinner, "plan": plan, "slot": -1}


def draw_preview(now):
    preview = xmas["preview"]
    elapsed = time.ticks_diff(now, preview["start"])
    slot, t = divmod(elapsed, XMAS_SCENE_MS)
    plan = preview["plan"]
    at, scene = plan[slot]
    if isinstance(scene, tuple):
        if preview["slot"] != slot:
            preview["job"] = {"job": scene}
            preview["slot"] = slot
        draw_job(preview["job"], t, XMAS_SCENE_MS)
        return
    # Let the last ten seconds run in real time.
    if slot+1 < len(plan):
        at += (plan[slot+1][0]-at)*t//XMAS_SCENE_MS
    xmas["second"] = at % 60
    g.set_pen(pens["black"])
    g.clear()
    scene(t, at//60, hhmm(at//60), now)
    i75.update()


def draw_xmas(board, age_s, now):
    if xmas["preview"]:
        draw_preview(now)
        return
    seconds = server_seconds(board, age_s) if board else None
    minute = seconds//60 if seconds is not None else None
    clock = hhmm(minute) if minute is not None else None
    xmas["second"] = seconds%60 if seconds is not None else 0
    g.set_pen(pens["black"])
    g.clear()
    slot = now // XMAS_SCENE_MS
    if xmas.get("slot") != slot:
        xmas["slot"] = slot
        xmas["scene"] = next_scene(slot)
    scene = xmas["scene"]
    dinner = dinner_minute()
    if seconds is not None and dinner is not None:
        left = dinner*60 - seconds
        if 0 < left <= 60 or (0 < left <= 3600 and slot%2 == 0):
            scene = scene_countdown
    if xmas["arrival"] is not None:
        scene_arrival(time.ticks_diff(now, xmas["arrival"]), minute, clock, now)
    else:
        scene(now % XMAS_SCENE_MS, minute, clock, now)
    i75.update()


def twinkle_border(t):
    """Coloured lights chasing round the edge."""
    shift = t // 120
    i = 0
    for x in range(W):
        g.set_pen(pens[LIGHTS[((i + shift) // 3) % 4]])
        if (i + shift) % 3 == 0:
            g.pixel(x, H - 1)
        i += 1
    for y in range(H - 2, -1, -1):
        if (i + shift) % 3 == 0:
            g.set_pen(pens[LIGHTS[((i + shift) // 3) % 4]])
            g.pixel(0, y)
            g.pixel(W - 1, y)
        i += 1


def cooking_pages(j):
    """Keep the sheet wording. A short dish name before a colon gets its own line."""
    task = j[2]
    g.set_font("bitmap8")
    title = job_label(j, W-2)
    if title.endswith(" with"):
        title = title[:-5]
    parts = task.split(":", 1)
    if len(parts) == 2 and parts[0] == title and parts[1].strip():
        task = parts[1].strip()
    people = " + ".join([name for name in j[3:5] if name])
    g.set_font("bitmap6")
    lines = []
    if people:
        lines.extend(wrap_lines(people, W-2))
    first = task.split(". ", 1)
    if len(first) == 2 and any(c.isdigit() for c in first[0]) and text_width(first[0]+".") <= W-2:
        lines.append(first[0]+".")
        task = first[1]
    for line in wrap_lines(task, W-2):
        # A long unbroken word must not disappear off the edge of the panel.
        while text_width(line) > W-2:
            chunk = fit(line, W-2)
            lines.append(chunk)
            line = line[len(chunk):]
        lines.append(line)
    return title, [lines[i:i+4] for i in range(0, len(lines), 4)]


def draw_job(job, t, duration=XMAS_JOB_MS):
    """A job from the timeline: its time and who, big, then the details in pages."""
    j = job["job"]
    g.set_pen(pens["black"])
    g.clear()
    intro = min(XMAS_JOB_INTRO_MS, duration//5)
    if t < intro:
        g.set_font("bitmap8")
        when = "%02d:%02d" % (j[0] // 60, j[0] % 60)
        flash = (t // 400) % 2 == 0
        g.set_pen(pens["gold"] if flash else pens["red"])
        g.text(when, (W - text_width(when)) // 2, 5, -1, 1)
        who = fit(j[3], W - 4) if j[3] else job_label(j, W - 4)
        g.set_pen(pens["green"])
        g.text(who, (W - text_width(who)) // 2, 17, -1, 1)
        g.set_font("bitmap6")
        where = fit(j[1], W - 4)
        g.set_pen(pens["white"])
        g.text(where, (W - text_width(where)) // 2, 30, -1, 1)
        twinkle_border(t)
        i75.update()
        return
    timed_header(hhmm(j[0]), j[1])
    if "pages" not in job:
        job["title"], job["pages"] = cooking_pages(j)
    g.set_font("bitmap8")
    g.set_pen(pens["white"])
    g.text(job["title"], (W-text_width(job["title"]))//2, 9, -1, 1)
    pages = job["pages"]
    page = min(len(pages)-1, (t-intro)*len(pages)//(duration-intro))
    lines = pages[page]
    for i, line in enumerate(lines):
        colour = "gold" if any(c.isdigit() for c in line) else "green" if i == len(lines)-1 else "white"
        caption(line, 18+i*7 if len(lines) == 4 else 20+i*9, colour)
    left = max(0, W - W * t // duration)
    g.set_pen(pen(255, 190, 0, 0.35))
    g.line(0, H - 1, W - 1, H - 1)
    if left:
        g.set_pen(pens["gold"])
        g.rectangle(0, H - 1, left, 1)
    i75.update()


# ---------------------------------------------------------------- buttons
def check_buttons():
    """Returns "A" or "B" once per press, else None. A also cycles brightness."""
    global brightness
    if i75.switch_pressed(SWITCH_A):
        idx = 0
        for i, b in enumerate(BRIGHT_STEPS):
            if abs(b - brightness) < 0.01:
                idx = i + 1
        brightness = BRIGHT_STEPS[idx % len(BRIGHT_STEPS)]
        make_pens()
        while i75.switch_pressed(SWITCH_A):
            time.sleep(0.05)
        return "A"
    if i75.switch_pressed(SWITCH_B):
        held = time.ticks_ms()
        while i75.switch_pressed(SWITCH_B):
            time.sleep(0.05)
        return "B3" if time.ticks_diff(time.ticks_ms(), held) >= 3000 else "B"
    return None


# ---------------------------------------------------------------- demo mode
DEMO_BOARD = {"name": "Temple Meads Station", "updated": "2026-09-25 18:09:00 BST", "rows": [
    (0, "72", "University of the West of England", True, None, "Temple Meads Station"),
    (4, "M1", "Cribbs Causeway Bus Station", True, None, "Broadmead"),
    (9, "2", "Stockwood", False, "18:18", None),
    (15, "8", "Clifton Village", True, None, "Redcliffe Hill"),
    (26, "76", "Hengrove Leisure Park", False, "18:35", None),
]}
DEMO_POST = {"line": "X11", "delay": 1506, "text": clean(
    "At 17:40, the inbound X11 was 25 minutes late at Queens Road East. Spending about "
    "£190 million on First Bus electrification for a 26% zero-emission UK bus fleet by "
    "March 2026 is grand, but passengers at the stop would settle for a bus that actually turns up.")}


def demo():
    """Loops through every screen with made-up data. No WiFi needed. RST to leave."""
    scenes = [
        ("start-up", 5000), ("board", 20000), ("message", 10000), ("post", MESSAGE_SECONDS * 1000),
        ("error", 6000), ("sleep", 20000), ("morning", MORNING_SECONDS * 1000),
    ]
    while True:
        for name, length in scenes:
            start = time.ticks_ms()
            note = ["Dinner", "Tea's ready, come downstairs!", start]
            post = dict(DEMO_POST)
            while True:
                t = time.ticks_diff(time.ticks_ms(), start)
                if t >= length or check_buttons() == "B":      # B skips to the next scene
                    break
                if name == "start-up":
                    splash("Joining WiFi", t)
                elif name == "board":
                    draw(DEMO_BOARD, 0, False, False, time.ticks_ms())
                elif name == "message":
                    draw_note(note, time.ticks_ms())
                elif name == "post":
                    draw_post(post, t)
                elif name == "error":
                    error_screen("Oops", "No WiFi (-2)", t)
                elif name == "sleep":
                    sleep_screen(t, length)
                elif name == "morning":
                    morning_screen(t)
                time.sleep(0.03)


# ---------------------------------------------------------------- reports and updates
def status(event, board, fetched_at, last_error, urgent=False):
    age = time.ticks_diff(time.ticks_ms(), fetched_at) // 60000 if board else None
    updates("report", event, BOARD_ID, VERSION,
            {"last good times": None if age is None else "%d min ago" % age,
             "last error": last_error}, urgent)


def check_for_update():
    """Install a newer signed release if there is one (the board then restarts)."""
    start = time.ticks_ms()

    def progress(pct):
        splash("Updating %d%%" % pct, time.ticks_diff(time.ticks_ms(), start))
    return updates("check", VERSION, progress) or "update check failed"


# ---------------------------------------------------------------- main loop
def main():
    global last_hour
    boot = time.ticks_ms()
    splash("Joining WiFi", 0)
    for i in range(30):                       # 3 s: let WiFi settle; hold A for demo mode
        if i75.switch_pressed(SWITCH_A):
            demo()
        splash("Joining WiFi", i * 100)
        time.sleep(0.1)
    if getattr(config, "DEMO_MODE", False):
        demo()

    board = None
    fetched_at = 0
    next_fetch = 0
    next_posts = 0
    offline = False
    last_error = None
    note = None                # [title, text, shown_at] while an ntfy message is up
    next_note_check = 0
    post = None                # (post, shown_at) while a bot post is up
    post_queue = []
    night_since = None         # when the night started, or None in the day
    morning_since = None       # when the morning screen started, or None
    started_reported = False   # the start-up status report has gone
    healthy = False            # ran long enough to count as a good version

    def waiting(t):            # animate while joining WiFi
        if board is None:
            splash("Joining WiFi", time.ticks_diff(time.ticks_ms(), boot))

    while True:
        now = time.ticks_ms()

        # buttons
        pressed = check_buttons()
        if pressed == "B3":
            result = check_for_update()       # only returns if nothing was installed
            status("checked: " + result, board, fetched_at, last_error)
            note = ["Update check", result, time.ticks_ms()]
        elif pressed == "B":
            if note:
                note = None                       # dismiss a message
            elif post:
                post = None                       # dismiss a bot post
            elif xmas["job"]:
                xmas["job"] = None                # dismiss a Christmas job
            else:
                next_fetch = now                  # refresh the times

        # bus times (and bot posts)
        if time.ticks_diff(now, next_fetch) >= 0:
            i75.set_led(0, 0, 40)
            wait_s = REFRESH_SECONDS
            try:
                wifi_connect(waiting)
                board = fetch_board()
                fetched_at = time.ticks_ms()
                last_hour = board["updated"][:13] or last_hour
                offline = False
                last_error = None
                i75.set_led(0, 0, 0)
                if not started_reported:
                    started_reported = True
                    news = updates("take_pending")     # e.g. "rolled back from v4..."
                    status(news or "started", board, fetched_at, None,
                           urgent=bool(news) and "updated" not in news)
                    check_for_update()
            except Exception as e:
                last_error = str(e) or e.__class__.__name__
                print("fetch failed:", last_error)
                offline = True
                i75.set_led(40, 0, 0)
                wait_s = retry_after(board, last_error)
            next_fetch = time.ticks_add(time.ticks_ms(), wait_s * 1000)

        # bot posts, on their own slower timer
        if SHOW_BOT_POSTS and not offline and time.ticks_diff(now, next_posts) >= 0:
            try:
                fresh = fetch_new_posts()
                if night_since is None:           # bot posts don't wake it up
                    post_queue = (post_queue + fresh)[-3:]
            except Exception as e:
                print("bot posts failed:", e)
            next_posts = time.ticks_add(time.ticks_ms(), POSTS_CHECK_SECONDS * 1000)

        # ntfy messages
        if NTFY_TOPIC and time.ticks_diff(now, next_note_check) >= 0:
            try:
                wifi_connect()
                got = check_ntfy()
                if got and got[1].lower().startswith("xmas"):
                    age_s = time.ticks_diff(time.ticks_ms(), fetched_at) // 1000
                    got = xmas_command(got[1], time.ticks_ms(),
                                       server_clock(board, age_s)[0] if board else None)
                if got and (got[0] or got[1]):
                    note = [got[0], got[1], time.ticks_ms()]
            except Exception as e:
                print("ntfy check failed:", e)
            next_note_check = time.ticks_add(time.ticks_ms(), NTFY_CHECK_SECONDS * 1000)

        # day or night?
        now = time.ticks_ms()
        age_s = time.ticks_diff(now, fetched_at) // 1000
        minute = server_clock(board, age_s)[0] if board else None
        if is_night(minute):
            if night_since is None:
                night_since = now
                post, post_queue = None, []
        elif night_since is not None:
            night_since = None
            morning_since = now
            status("good morning", board, fetched_at, last_error)    # the daily report
            check_for_update()

        # Christmas Day: read the timeline now and then, and queue jobs as they come due
        christmas = christmas_on(board, age_s, now)
        if christmas and not xmas["preview"]:
            if time.ticks_diff(now, xmas["next_sheet"]) >= 0:
                read_sheet()
                xmas["next_sheet"] = time.ticks_add(time.ticks_ms(), XMAS_SHEET_SECONDS * 1000)
                now = time.ticks_ms()
            if minute is not None and night_since is None:
                queue_due_jobs(minute)
                dinner = dinner_minute()
                if (dinner is not None and dinner <= minute < dinner + 2
                        and not xmas["arrived"] and not xmas["job"] and not note):
                    xmas["arrival"] = now
                    xmas["arrived"] = True

        # what to show, most important first
        note_ms = 5000 if note and note[0] == "15 min preview" else MESSAGE_SECONDS * 1000
        if note and time.ticks_diff(now, note[2]) < note_ms:
            draw_note(note, now)                               # messages even wake it up
        elif xmas["preview"]:
            note = None
            draw_xmas(board, age_s, now)
        elif night_since is not None:
            note = None
            t = time.ticks_diff(now, night_since)
            total = SLEEP_ANIMATION_MINUTES * 60000
            if t < total:
                sleep_screen(t, total)
            else:
                blank()
                time.sleep(0.2)                                # nothing moving: go easy
        elif morning_since is not None and time.ticks_diff(now, morning_since) < MORNING_SECONDS * 1000:
            note = None
            morning_screen(time.ticks_diff(now, morning_since))
        elif christmas:
            note = None
            post, post_queue = None, []                        # no bus news today
            job = next_xmas_job(now)
            if job:
                draw_job(job, time.ticks_diff(now, job["at"]))
            else:
                draw_xmas(board, age_s, now)
        else:
            note = None
            if post and time.ticks_diff(now, post[1]) >= MESSAGE_SECONDS * 1000:
                post = None
            if post is None and post_queue:
                post = (post_queue.pop(0), now)
            if post:
                draw_post(post[0], time.ticks_diff(now, post[1]))
            elif board is None:
                if last_error:
                    error_screen("Oops", last_error, time.ticks_diff(now, boot))
                else:
                    splash("Joining WiFi", time.ticks_diff(now, boot))
            elif age_s > 180:
                error_screen("Oops", "Times out of date", now)
            else:
                draw(board, age_s, stale=age_s > 90, offline=offline, now=now)

        if not healthy and time.ticks_diff(now, boot) >= HEALTHY_AFTER_S * 1000:
            healthy = True
            updates("mark_healthy", VERSION)

        time.sleep(0.03)       # about 30 frames a second, for smooth scrolling


try:
    main()
except KeyboardInterrupt:
    blank()
except Exception as e:
    # Report it, show the error with the burning bus for a minute, then restart.
    print("crashed:", e)
    updates("note_crash")
    updates("crash_report", BOARD_ID, VERSION, str(e) or e.__class__.__name__, last_hour)
    try:
        start = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), start) < 60000:
            error_screen("Crashed", str(e), time.ticks_diff(time.ticks_ms(), start))
            time.sleep(0.05)
    except Exception:
        time.sleep(60)
    machine.reset()
