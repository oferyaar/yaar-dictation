# -*- coding: utf-8 -*-
"""
Yaar Dictation - push-to-talk dictation for Windows (Hebrew + English, auto-detect).

Runs in the background (tray icon). Hold the hotkey, speak, release:
the text is pasted into whatever text field has the cursor.
Speech recognition: Groq Whisper large-v3 (free tier).

v2: no global keyboard hook. The hotkey is read by polling the physical key
state (GetAsyncKeyState), and the paste waits until all hotkey keys are
released, so keys can't get "stuck" and Ctrl+V is never mixed with Alt/Win.
"""
import configparser
import ctypes
import io
import os
import re
import sys
import threading
import time
import wave

import numpy as np
import pyperclip
import requests
import sounddevice as sd
import winsound
from PIL import Image, ImageDraw
import pystray

VERSION = 11
REPO = "oferyaar/yaar-dictation"

APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
CONFIG_PATH = os.path.join(APP_DIR, "config.ini")
LOG_PATH = os.path.join(APP_DIR, "dictation.log")

SAMPLE_RATE = 16000
API_URL = "https://api.groq.com/openai/v1/audio/transcriptions"

user32 = ctypes.windll.user32


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


# ---------------- keys ----------------
VK = {
    "ctrl": [0x11], "control": [0x11], "lctrl": [0xA2], "left ctrl": [0xA2],
    "rctrl": [0xA3], "right ctrl": [0xA3],
    "alt": [0x12], "lalt": [0xA4], "ralt": [0xA5], "right alt": [0xA5],
    "shift": [0x10], "lshift": [0xA0], "rshift": [0xA1], "right shift": [0xA1],
    "win": [0x5B, 0x5C], "windows": [0x5B, 0x5C], "lwin": [0x5B], "rwin": [0x5C],
    "space": [0x20], "tab": [0x09], "capslock": [0x14], "caps lock": [0x14],
    "insert": [0x2D], "pause": [0x13], "scrolllock": [0x91], "scroll lock": [0x91],
}
for i in range(1, 25):
    VK["f%d" % i] = [0x6F + i]
for c in "abcdefghijklmnopqrstuvwxyz":
    VK[c] = [ord(c.upper())]
for d in "0123456789":
    VK[d] = [ord(d)]


def parse_hotkey(s):
    keys = []
    for part in s.split("+"):
        part = part.strip().lower()
        if part not in VK:
            raise ValueError("unknown key in hotkey: " + part)
        keys.append(VK[part])
    return keys


def down(vks):
    return any(user32.GetAsyncKeyState(v) & 0x8000 for v in vks)


def combo_down(keys):
    return all(down(k) for k in keys)


def any_down(keys):
    return any(down(k) for k in keys)


# SendInput-free paste via keybd_event (simple and reliable)
KEYEVENTF_KEYUP = 0x0002


def send_ctrl_v():
    user32.keybd_event(0x11, 0, 0, 0)            # Ctrl down
    user32.keybd_event(0x56, 0, 0, 0)            # V down
    user32.keybd_event(0x56, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(0x11, 0, KEYEVENTF_KEYUP, 0)


# ---------------- voice commands ----------------
# spoken phrases (separated by |)  ->  what to type. "newline" = new line.
DEFAULT_COMMANDS = {
    "הוסף נקודה | תוסיף נקודה | הוסיפי נקודה | add full stop | add a full stop"
    " | add period | add a period": ".",
    "הוסף שורה חדשה | תוסיף שורה חדשה | הוסיפי שורה חדשה | add new line"
    " | add a new line | add newline": "newline",
    "הוסף פסיק | תוסיף פסיק | הוסיפי פסיק | add comma | add a comma": ",",
    "הוסף סימן שאלה | תוסיף סימן שאלה | הוסיפי סימן שאלה | add question mark"
    " | add a question mark": "?",
    "הוסף סימן קריאה | תוסיף סימן קריאה | הוסיפי סימן קריאה | add exclamation point"
    " | add an exclamation point | add exclamation mark | add an exclamation mark": "!",
}

PUNCT = r"[ \t,.;:!?،\-–]*"


def build_commands(cmds):
    out = []
    for phrases, result in cmds.items():
        alts = [p.strip() for p in phrases.split("|") if p.strip()]
        if not alts:
            continue
        alts.sort(key=len, reverse=True)
        body = "|".join(r"\s+".join(re.escape(w) for w in a.split()) for a in alts)
        rx = re.compile(PUNCT + r"(?<!\w)(?:" + body + r")(?!\w)" + PUNCT, re.IGNORECASE)
        repl = "\r\n" if result.lower() in ("newline", "new line", "enter") else result + " "
        out.append((rx, repl))
    return out


def strip_auto_punct(text):
    """Remove punctuation the engine added by itself (keeps 3.5, 1,000 etc.)."""
    return re.sub(r"(?<!\d)[.,?!;:]|[.,?!;:](?!\d)", "", text)


# Starting with "הכתבה" / "dictation" / "dictate" tells a voice assistant in a
# call to ignore what follows. The word itself is never typed.
_LEAD = re.compile(r"^[\s\"'.,:;!?-]*(?:הכתבה|dictation|dictate)(?!\w)[\s,.:;!?-]*", re.IGNORECASE)


def strip_dictation_word(text):
    return _LEAD.sub("", text, count=1)


def apply_commands(text):
    if CFG.get("punctuation") == "commands":
        text = strip_auto_punct(text)
    for rx, repl in CFG["commands"]:
        text = rx.sub(lambda m: repl, text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\r\n *", "\r\n", text)
    return text.lstrip(" ")


# ---------------- config ----------------
def load_config():
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    s = cfg["settings"] if "settings" in cfg else {}
    yes = ("1", "yes", "true", "on")
    c = {
        "api_key": s.get("groq_api_key", "").strip(),
        "hotkey": s.get("hotkey", "right ctrl").strip().lower(),
        "mode": s.get("mode", "hold").strip().lower(),  # hold | toggle
        "model": s.get("model", "whisper-large-v3").strip(),
        "prompt": s.get("prompt", "").strip(),
        "beeps": s.get("beeps", "yes").strip().lower() in yes,
        "max_seconds": int(s.get("max_seconds", "300")),
        "add_space": s.get("add_trailing_space", "yes").strip().lower() in yes,
        "sensitivity": s.get("background_filter", "low").strip().lower(),
        # auto = engine adds punctuation, spoken commands never duplicate it
        # commands = only the punctuation you say out loud
        "punctuation": s.get("punctuation", "auto").strip().lower(),
        "mute": s.get("mute", "yes").strip().lower() in yes,
    }
    # The old default used Space, which would also type a space now that keys
    # are not suppressed - switch it to the safe default.
    # Old defaults: Ctrl+Alt+Space typed a space, Ctrl+Win sometimes opened the
    # Start menu. New default: hold Right Ctrl alone.
    if c["hotkey"] in ("ctrl+alt+space", "ctrl+win"):
        c["hotkey"] = "right ctrl"
    try:
        c["keys"] = parse_hotkey(c["hotkey"])
    except ValueError as e:
        log("config: %s - using right ctrl" % e)
        c["hotkey"] = "right ctrl"
        c["keys"] = parse_hotkey("right ctrl")
    c["hold_delay"] = float(s.get("hold_delay", "0.25"))
    # voice commands: [commands] section overrides the defaults
    cmds = dict(DEFAULT_COMMANDS)
    if "commands" in cfg:
        cmds = {}
        for phrases, out in cfg["commands"].items():
            cmds[phrases] = out.strip()
    c["commands"] = build_commands(cmds)
    return c


CFG = load_config()


def beep(kind):
    if not CFG["beeps"]:
        return
    try:
        if kind == "start":
            winsound.Beep(880, 90)
        elif kind == "stop":
            winsound.Beep(660, 90)
        elif kind == "error":
            winsound.Beep(300, 250)
    except Exception:
        pass


# ---------------- tray icon ----------------
def make_icon(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=color)
    d.rounded_rectangle((24, 14, 40, 38), radius=8, fill="white")
    d.arc((18, 24, 46, 46), start=0, end=180, fill="white", width=3)
    d.line((32, 46, 32, 52), fill="white", width=3)
    return img


ICON_IDLE = make_icon((40, 90, 160))
ICON_REC = make_icon((200, 30, 30))
ICON_BUSY = make_icon((220, 150, 20))
tray = None


def set_state(state):
    if tray is None:
        return
    try:
        tray.icon = {"idle": ICON_IDLE, "rec": ICON_REC, "busy": ICON_BUSY}[state]
        tray.title = {"idle": "Dictation - ready (" + CFG["hotkey"] + ")",
                      "rec": "Dictation - recording...",
                      "busy": "Dictation - transcribing..."}[state]
    except Exception:
        pass


# ---------------- recording ----------------
class Recorder:
    def __init__(self):
        self.frames = []
        self.stream = None
        self.recording = False
        self.started_at = 0

    def _cb(self, indata, frames, t, status):
        if self.recording:
            self.frames.append(indata.copy())

    def start(self):
        self.frames = []
        self.recording = True
        self.started_at = time.time()
        self.stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                                     dtype="int16", callback=self._cb)
        self.stream.start()

    def stop(self):
        self.recording = False
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if not self.frames:
            return None, 0
        audio = np.concatenate(self.frames, axis=0)
        return audio, len(audio) / SAMPLE_RATE


rec = Recorder()


def to_wav_bytes(audio):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(audio.tobytes())
    return buf.getvalue()


ALLOWED = {"hebrew": "he", "he": "he", "english": "en", "en": "en"}


def _call(wav_bytes, language=None):
    data = {"model": CFG["model"], "response_format": "verbose_json", "temperature": "0"}
    if language:
        data["language"] = language
    if CFG["prompt"]:
        data["prompt"] = CFG["prompt"]
    r = requests.post(
        API_URL,
        headers={"Authorization": "Bearer " + CFG["api_key"]},
        files={"file": ("audio.wav", wav_bytes, "audio/wav")},
        data=data,
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError("Groq %s: %s" % (r.status_code, r.text[:300]))
    j = r.json()
    segs = j.get("segments") or []
    score = (sum(s.get("avg_logprob", -5) for s in segs) / len(segs)) if segs else -5
    return j.get("text", "").strip(), str(j.get("language", "")).lower(), score


def transcribe(wav_bytes):
    """Only Hebrew or English. If Whisper detects any other language,
    transcribe again as Hebrew and as English and keep the more confident one."""
    text, lang, _ = _call(wav_bytes)
    if lang in ALLOWED:
        return text
    log("detected '%s' - retrying as Hebrew and English" % lang)
    results = {}

    def run(code):
        try:
            results[code] = _call(wav_bytes, code)
        except Exception as e:
            log("retry %s error: %r" % (code, e))

    threads = [threading.Thread(target=run, args=(c,)) for c in ("he", "en")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if not results:
        return ""
    best = max(results.values(), key=lambda x: x[2])
    return best[0]


# Whisper sometimes "hears" these on silence
HALLUCINATIONS = {"", "תודה.", "תודה רבה.", "thank you.", "thanks for watching!",
                  "תודה שצפיתם.", "you", "."}


def paste_text(text):
    """Paste at the cursor via the clipboard (works with Hebrew in any app)."""
    # wait until the user has let go of every hotkey key (max 3 s)
    t0 = time.time()
    while any_down(CFG["keys"]) and time.time() - t0 < 3:
        time.sleep(0.02)
    time.sleep(0.05)
    try:
        old = pyperclip.paste()
    except Exception:
        old = None
    pyperclip.copy(text)
    time.sleep(0.05)
    send_ctrl_v()
    time.sleep(0.6)  # give the target app time to read the clipboard
    if old is not None:
        try:
            pyperclip.copy(old)
        except Exception:
            pass


# Background filter: drop quiet parts (people talking further away).
# Value = minimum loudness (RMS) of a 30 ms slice that is kept.
FILTER_LEVELS = {"off": 0, "low": 250, "medium": 600, "high": 1200}


def gate(audio):
    thr = FILTER_LEVELS.get(CFG["sensitivity"], 250)
    n = int(SAMPLE_RATE * 0.03)
    frames = len(audio) // n
    if frames == 0:
        return audio, 0.0, 0.0
    a = audio[:frames * n].reshape(frames, n).astype(np.float32)
    rms = np.sqrt((a ** 2).mean(axis=1))
    loud = float(np.percentile(rms, 90))
    if thr <= 0:
        return audio, loud, 100.0
    keep = rms >= thr
    # keep a little around each loud slice so words aren't chopped
    k = keep.copy()
    for shift in range(1, 8):  # ~240 ms after / before
        k[shift:] |= keep[:-shift]
        k[:-shift] |= keep[shift:]
    kept = a[k].astype(np.int16).reshape(-1, 1)
    return kept, loud, 100.0 * k.mean()


def process(audio, seconds):
    try:
        if audio is None or seconds < 0.4:
            log("skipped: too short (%.2fs)" % seconds)
            return
        audio, loud, pct = gate(audio)
        if len(audio) < SAMPLE_RATE * 0.3:
            log("skipped: nothing above background filter '%s' (your loudness %.0f)"
                % (CFG["sensitivity"], loud))
            return
        level = loud
        set_state("busy")
        text = transcribe(to_wav_bytes(audio))
        log("text (%.1fs, level %.0f): %s" % (seconds, level, text))
        if text.strip().lower() in HALLUCINATIONS:
            return
        text = strip_dictation_word(text)
        text = apply_commands(text)
        if not text.strip(" "):
            return
        if CFG["add_space"] and not text.endswith("\n"):
            text = text.rstrip(" ") + " "
        paste_text(text)
    except Exception as e:
        log("error: %r" % e)
        beep("error")
    finally:
        set_state("idle")


def mask_win_key():
    """If the hotkey uses the Windows key, tap an unassigned key (vkE8) while
    Win is held, so releasing Win does NOT open the Start menu."""
    if any(v in (0x5B, 0x5C) for k in CFG["keys"] for v in k):
        user32.keybd_event(0xE8, 0, 0, 0)
        user32.keybd_event(0xE8, 0, KEYEVENTF_KEYUP, 0)


# ---------------- mute speakers while recording ----------------
_muted_by_us = False


def _speakers():
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    dev = AudioUtilities.GetSpeakers()
    ev = getattr(dev, "EndpointVolume", None)  # newer pycaw
    if ev is None:                              # older pycaw
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        ev = iface.QueryInterface(IAudioEndpointVolume)
    return ev


def mute_speakers():
    """Mute the speakers, unless they were already muted by the user."""
    global _muted_by_us
    if not CFG.get("mute"):
        return
    try:
        ev = _speakers()
        if not ev.GetMute():
            ev.SetMute(1, None)
            _muted_by_us = True
    except Exception as e:
        log("mute error: %r" % e)


def unmute_speakers():
    global _muted_by_us
    if not _muted_by_us:
        return
    try:
        _speakers().SetMute(0, None)
    except Exception as e:
        log("unmute error: %r" % e)
    _muted_by_us = False


def start_recording():
    mask_win_key()
    if not CFG["api_key"]:
        beep("error")
        log("no API key in config.ini")
        return False
    try:
        rec.start()
    except Exception as e:
        log("mic error: %r" % e)
        beep("error")
        return False
    beep("start")      # beep first, then mute
    mute_speakers()
    set_state("rec")
    return True


def stop_recording():
    mask_win_key()
    audio, seconds = rec.stop()
    unmute_speakers()  # unmute first, then beep
    beep("stop")
    threading.Thread(target=process, args=(audio, seconds), daemon=True).start()


running = True


# keys that never count as "another key" (mouse buttons, generic modifiers, our mask key)
IGNORE_VK = {0x01, 0x02, 0x04, 0x05, 0x06, 0x10, 0x11, 0x12, 0xE8, 0xFF}


def other_key_down(keys):
    mine = {v for k in keys for v in k}
    for vk in range(0x08, 0xFF):
        if vk in IGNORE_VK or vk in mine:
            continue
        if user32.GetAsyncKeyState(vk) & 0x8000:
            return True
    return False


def cancel_recording():
    rec.stop()
    unmute_speakers()
    log("cancelled: another key was pressed with the hotkey (a normal shortcut)")
    set_state("idle")


def hotkey_loop():
    """Poll the physical key state - no hooks, nothing can get stuck.
    The hotkey must be held ALONE for hold_delay seconds before recording starts,
    so normal shortcuts that use the same key (e.g. Ctrl+C) are ignored."""
    was_down = False
    since = None       # when the combo started being held alone
    used = False       # combo was part of another shortcut this press
    while running:
        try:
            keys = CFG["keys"]
            now_down = combo_down(keys)
            other = now_down and other_key_down(keys)
            if not now_down:
                since, used = None, False
            elif other:
                used = True
            elif since is None:
                since = time.time()
            ready = (now_down and not used and since is not None
                     and time.time() - since >= CFG["hold_delay"])

            if CFG["mode"] == "toggle":
                if ready and not was_down:
                    if rec.recording:
                        stop_recording()
                    else:
                        start_recording()
                was_down = ready if now_down else False
            else:  # hold
                if ready and not rec.recording:
                    start_recording()
                elif rec.recording and other:
                    cancel_recording()
                elif rec.recording and not now_down:
                    stop_recording()
            if rec.recording and time.time() - rec.started_at > CFG["max_seconds"]:
                stop_recording()
                used = True  # don't restart until the key is released
        except Exception as e:
            log("loop error: %r" % e)
            time.sleep(0.5)
        time.sleep(0.02)


# ---------------- tray menu ----------------
def open_config(icon, item):
    os.startfile(CONFIG_PATH)


def open_log(icon, item):
    if not os.path.exists(LOG_PATH):
        log("log opened")
    os.startfile(LOG_PATH)


def reload_config(icon, item):
    global CFG
    CFG = load_config()
    log("settings reloaded, hotkey=%s mode=%s" % (CFG["hotkey"], CFG["mode"]))
    set_state("idle")
    beep("stop")


STARTUP_LNK = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup",
                           "Yaar Dictation.lnk")


def autostart_on(item=None):
    return os.path.exists(STARTUP_LNK)


def toggle_autostart(icon, item):
    import subprocess
    try:
        if autostart_on():
            os.remove(STARTUP_LNK)
            log("autostart off")
        else:
            exe = sys.executable
            if exe.lower().endswith("python.exe"):
                exe = exe[:-10] + "pythonw.exe"
            script = os.path.abspath(sys.argv[0])
            ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
                  "$s.TargetPath='%s';$s.Arguments='\"%s\"';$s.WorkingDirectory='%s';$s.Save()"
                  % (STARTUP_LNK, exe, script, APP_DIR))
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           creationflags=0x08000000, timeout=20)
            log("autostart on")
    except Exception as e:
        log("autostart error: %r" % e)
        beep("error")
    icon.update_menu()


def set_filter(name):
    def act(icon, item):
        CFG["sensitivity"] = name
        try:
            cfg = configparser.ConfigParser()
            cfg.read(CONFIG_PATH, encoding="utf-8")
            if "settings" not in cfg:
                cfg["settings"] = {}
            cfg["settings"]["background_filter"] = name
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                cfg.write(f)
        except Exception as e:
            log("save filter error: %r" % e)
        log("background filter = " + name)
        icon.update_menu()
    return act


def filter_is(name):
    return lambda item: CFG["sensitivity"] == name


def set_option(key, value):
    def act(icon, item):
        CFG[key] = value
        try:
            cfg = configparser.ConfigParser()
            cfg.read(CONFIG_PATH, encoding="utf-8")
            if "settings" not in cfg:
                cfg["settings"] = {}
            cfg["settings"][key] = value
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                cfg.write(f)
        except Exception as e:
            log("save option error: %r" % e)
        log("%s = %s" % (key, value))
        icon.update_menu()
    return act


def option_is(key, value):
    return lambda item: CFG.get(key) == value


def toggle_mute(icon, item):
    new = not CFG.get("mute")
    set_option("mute", "yes" if new else "no")(icon, item)  # saves to config.ini
    CFG["mute"] = new                                        # keep it a True/False


def quit_app(icon, item):
    global running
    running = False
    if rec.recording:
        rec.stop()
    unmute_speakers()
    icon.stop()


def ensure_pycaw():
    """The mute feature needs pycaw - install it quietly if it's missing."""
    try:
        import pycaw  # noqa: F401
        return
    except ImportError:
        pass
    import subprocess
    log("installing pycaw for the mute feature...")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "pycaw", "comtypes"],
                       creationflags=0x08000000, timeout=300)
        log("pycaw installed")
    except Exception as e:
        log("pycaw install error: %r" % e)


_mutex = None


def single_instance():
    """Allow only one copy to run."""
    global _mutex
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "YaarDictationSingleInstance")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


# ---------------- updates (GitHub releases) ----------------
# A release is tagged vN (e.g. v10) and carries Dictation.zip.
# The tool checks once at start and once a day, shows a notice, and installs
# ONLY when you click "Install update" in the menu. config.ini is never touched.
_update = {"version": 0, "url": None}
UPDATE_FILES = None  # None = every file in the zip except config.ini


def _latest_release():
    r = requests.get("https://api.github.com/repos/%s/releases/latest" % REPO,
                     headers={"Accept": "application/vnd.github+json"}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError("GitHub %s" % r.status_code)
    j = r.json()
    m = re.match(r"v?(\d+)", j.get("tag_name", ""))
    ver = int(m.group(1)) if m else 0
    url = None
    for a in j.get("assets", []):
        if a.get("name", "").lower().endswith(".zip"):
            url = a.get("browser_download_url")
    return ver, url


def check_updates(notify_if_none=False):
    try:
        ver, url = _latest_release()
        if ver > VERSION and url:
            _update.update(version=ver, url=url)
            log("update available: v%d" % ver)
            if tray:
                tray.update_menu()
            ask_to_update(ver)
        elif notify_if_none and tray:
            tray.notify("You have the latest version (v%d)." % VERSION, "Dictation")
    except Exception as e:
        log("update check error: %r" % e)
        if notify_if_none and tray:
            tray.notify("Could not check for updates right now.", "Dictation")


_asked = set()  # versions already offered in this run


def ask_to_update(ver):
    """Small OK / Cancel window, once per new version per run."""
    if ver in _asked:
        return
    _asked.add(ver)
    MB_OKCANCEL, MB_ICONINFO, MB_SETFOREGROUND, MB_TOPMOST = 0x1, 0x40, 0x10000, 0x40000
    answer = ctypes.windll.user32.MessageBoxW(
        None,
        "A new version of Dictation is available (v%d).\n\nWould you like to update?" % ver,
        "Yaar Dictation - update",
        MB_OKCANCEL | MB_ICONINFO | MB_SETFOREGROUND | MB_TOPMOST)
    if answer == 1 and tray:  # IDOK
        install_update(tray, None)
    else:
        log("update v%d postponed" % ver)


def check_updates_now(icon, item):
    threading.Thread(target=check_updates, args=(True,), daemon=True).start()


def update_loop():
    time.sleep(10)
    while running:
        check_updates()
        time.sleep(24 * 3600)


def install_update(icon, item):
    import subprocess
    import zipfile
    try:
        icon.notify("Downloading v%d..." % _update["version"], "Dictation update")
        r = requests.get(_update["url"], timeout=120)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        for name in z.namelist():
            base = os.path.basename(name)
            if not base or base.lower() == "config.ini":
                continue
            with open(os.path.join(APP_DIR, base), "wb") as f:
                f.write(z.read(name))
        req = os.path.join(APP_DIR, "requirements.txt")
        if os.path.exists(req):
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", req],
                           creationflags=0x08000000, timeout=600)
        log("updated to v%d - restarting" % _update["version"])
    except Exception as e:
        log("update error: %r" % e)
        beep("error")
        icon.notify("Update failed - see the log.", "Dictation update")
        return
    # restart: free the single-instance lock, start the new copy, exit
    unmute_speakers()
    if _mutex:
        ctypes.windll.kernel32.CloseHandle(_mutex)
    subprocess.Popen([sys.executable, os.path.join(APP_DIR, "dictation.py")], cwd=APP_DIR)
    icon.stop()
    os._exit(0)


def main():
    global tray
    if not single_instance():
        return
    log("started v%d, hotkey=%s mode=%s" % (VERSION, CFG["hotkey"], CFG["mode"]))
    threading.Thread(target=ensure_pycaw, daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    threading.Thread(target=hotkey_loop, daemon=True).start()
    tray = pystray.Icon(
        "YaarDictation", ICON_IDLE, "Dictation - ready (" + CFG["hotkey"] + ")",
        menu=pystray.Menu(
            pystray.MenuItem("Yaar Dictation v%d - hold %s" % (VERSION, CFG["hotkey"]), None, enabled=False),
            pystray.MenuItem(lambda item: "Install update v%d" % _update["version"], install_update,
                             visible=lambda item: _update["version"] > VERSION),
            pystray.MenuItem("Punctuation", pystray.Menu(
                pystray.MenuItem("Automatic (no duplicates)", set_option("punctuation", "auto"),
                                 checked=option_is("punctuation", "auto"), radio=True),
                pystray.MenuItem("Only when I say it", set_option("punctuation", "commands"),
                                 checked=option_is("punctuation", "commands"), radio=True),
            )),
            pystray.MenuItem("Background filter", pystray.Menu(
                pystray.MenuItem("Off (hear everything)", set_filter("off"),
                                 checked=filter_is("off"), radio=True),
                pystray.MenuItem("Low", set_filter("low"), checked=filter_is("low"), radio=True),
                pystray.MenuItem("Medium", set_filter("medium"),
                                 checked=filter_is("medium"), radio=True),
                pystray.MenuItem("High (only loud, close voice)", set_filter("high"),
                                 checked=filter_is("high"), radio=True),
            )),
            pystray.MenuItem("Settings (config.ini)", open_config),
            pystray.MenuItem("Reload settings", reload_config),
            pystray.MenuItem("Check for updates", check_updates_now),
            pystray.MenuItem("Open log", open_log),
            pystray.MenuItem("Mute speakers while recording", toggle_mute,
                             checked=lambda item: CFG.get("mute")),
            pystray.MenuItem("Start with Windows", toggle_autostart, checked=autostart_on),
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    if not CFG["api_key"]:
        threading.Timer(1.0, lambda: (beep("error"), os.startfile(CONFIG_PATH))).start()
    tray.run()


if __name__ == "__main__":
    main()
