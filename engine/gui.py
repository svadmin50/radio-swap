"""GTA 6 Radio Swap window app: replace the in-game radio songs with your own songs."""
import glob
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, ttk

# ffmpeg is run many times: never flash a console window, never wait on stdin
_orig_run = subprocess.run
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _quiet_run(*a, **k):
    if NO_WINDOW:
        k.setdefault("creationflags", NO_WINDOW)
    if "input" not in k:
        k.setdefault("stdin", subprocess.DEVNULL)
    return _orig_run(*a, **k)


subprocess.run = _quiet_run

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import awc_patch as P  # noqa: E402
import radioswap as R  # noqa: E402

APPDATA = os.path.join(os.environ.get("APPDATA", APP_DIR), "RadioSwap")
SETTINGS = os.path.join(APPDATA, "settings.json")
CACHE = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "RadioSwap", "cache")
MARKERS = os.path.join(CACHE, "spoken_numbers")
AUDIO_EXT = R.AUDIO_EXT
TITLE = "GTA 6 Radio Swap"
STATION_HELP = ("# One station per line:  Station name: numbers you heard\n"
                "# Example:\n"
                "# Bollywood Hits: 12, 30, 51\n"
                "# Punjabi: 140, 166\n")

TTS_SCRIPT = r"""
param([string]$outdir, [int]$first, [int]$last)
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Rate = -1
for ($n = $first; $n -le $last; $n++) {
    $p = Join-Path $outdir ("slot3_" + $n + ".wav")
    if (-not (Test-Path $p)) {
        $digits = ($n.ToString("000").ToCharArray() -join ', ')
        $tmp = $p + ".tmp.wav"
        $s.SetOutputToWaveFile($tmp)
        $s.SpeakSsml("<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='en-US'><s>Slot $digits.</s><break time='3000ms'/></speak>")
        $s.SetOutputToNull()
        Move-Item -Force $tmp $p
    }
    [Console]::Out.WriteLine($n)
    [Console]::Out.Flush()
}
"""


# ------------------------------------------------------------------ helpers

def load_settings():
    try:
        return json.load(open(SETTINGS, encoding="utf-8-sig"))
    except Exception:
        return {}


def save_settings(s):
    os.makedirs(APPDATA, exist_ok=True)
    json.dump(s, open(SETTINGS, "w", encoding="utf-8"), indent=2)


def find_audio_rpf(game_dir):
    for cand in (os.path.join(game_dir, "audio.rpf"), os.path.join(game_dir, "game", "audio.rpf")):
        if os.path.isfile(cand):
            return cand
    return None


def find_ffmpeg():
    bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "ffmpeg.exe")
    if FROZEN and os.path.isfile(bundled):
        return bundled
    pats = [os.path.join(APP_DIR, "ffmpeg.exe"), os.path.join(APP_DIR, "ffmpeg", "**", "ffmpeg.exe")]
    for pat in pats:
        hits = glob.glob(pat, recursive=True)
        if hits:
            return hits[0]
    p = shutil.which("ffmpeg")
    if p:
        return p
    hits = glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*FFmpeg*\**\bin\ffmpeg.exe"),
                     recursive=True)
    return hits[0] if hits else None


def list_songs(folder):
    if not folder or not os.path.isdir(folder):
        return []
    return sorted(n for n in os.listdir(folder)
                  if n.lower().endswith(AUDIO_EXT) and os.path.isfile(os.path.join(folder, n)))


def is_locked(path):
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True


def fmt_time(sec):
    sec = int(max(0, sec))
    return "%dm %02ds" % (sec // 60, sec % 60) if sec >= 60 else "%ds" % sec


def safe_folder_name(name):
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .") or "Station"


# The radio stations of the game and the slot numbers (in the order found in audio.rpf) that hold their songs.
# Worked out by listening in game; edges are estimates good to a few songs.
DEFAULT_STATIONS = [
    ("Afrobank", 1, 31), ("Back Country Radio", 32, 62), ("Circoloco", 63, 92),
    ("Unknown station (slot 106)", 93, 108), ("Cocoteo FM", 109, 124), ("Dirty South Classics", 125, 146),
    ("Emotion", 147, 177), ("Flash FM", 178, 223), ("Gloriana Blues Radio", 224, 333), ("Honey FM", 334, 407),
    ("Kaleidoscope FM", 408, 420), ("Leonida Jazz Radio", 421, 512), ("Radio La Ola", 513, 547),
    ("Stockyard FM", 548, 576), ("The Chamber", 577, 611), ("Wipe", 612, 638), ("V Rock", 639, 691),
    ("VCRR", 692, 789), ("Vice City FM", 790, 855), ("WKTT", 856, 918),
]
TOTAL_SLOTS = DEFAULT_STATIONS[-1][2]


def write_station_guide(songs_dir, rows):
    """Station Guide.txt: in-game station -> your name -> songs. rows: [(name, label, folder, [song files])]"""
    lines = ["GTA 6 Radio Swap - Station Guide", "The game shows the in-game name; the songs are yours.", ""]
    for name, label, folder, songs in rows:
        lines.append("%s%s" % (name, ("   =   " + label) if label else ""))
        lines.append("    folder: " + (folder or "(none)"))
        if songs:
            lines += ["    - " + os.path.splitext(os.path.basename(s))[0] for s in songs]
        else:
            lines.append("    (no songs: this station plays its original songs)")
        lines.append("")
    try:
        os.makedirs(songs_dir, exist_ok=True)
        open(os.path.join(songs_dir, "Station Guide.txt"), "w", encoding="utf-8").write("\n".join(lines))
    except OSError:
        pass


def parse_stations(text, nslots):
    """Parse 'Name: 1, 2, 3' lines. Returns (stations dict name->sorted numbers, errors list)."""
    stations, errors = {}, []
    for ln, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            errors.append("Line %d: use the form  Station name: 12, 30, 51" % ln)
            continue
        name, nums = line.rsplit(":", 1)
        name = name.strip()
        try:
            values = sorted({int(x) for x in re.split(r"[,\s]+", nums.strip()) if x})
        except ValueError:
            errors.append("Line %d: numbers must be separated by commas" % ln)
            continue
        bad = [v for v in values if not 1 <= v <= nslots]
        if bad:
            errors.append("Line %d: %s not between 1 and %d" % (ln, ", ".join(map(str, bad)), nslots))
            continue
        if not name or not values:
            errors.append("Line %d: needs a station name and at least one number" % ln)
            continue
        stations.setdefault(name, [])
        stations[name] = sorted(set(stations[name]) | set(values))
    return stations, errors


def best_boundary(hi, lo, gaps):
    """Last slot of the left station, given the highest slot heard on it (hi) and the lowest heard on the
    next station (lo). Snap to the archive gap with the most DJ clips / other files between the two;
    a station's songs are stored as one block, preceded by its own DJ clips and jingles."""
    if gaps:
        cands = [(g[1], g[0], s) for s in range(hi, lo) if s - 1 < len(gaps) for g in [gaps[s - 1]]]
        if cands:
            dj, other, s = max(cands)
            if dj >= 3 or other >= 5:
                return s
    return (hi + lo) // 2


def work_out_ranges(stations, nslots, gaps=None):
    """Assume each station's songs are stored together. Returns (ranges list, problems list).
    ranges: [(name, first_slot, last_slot, lowest_heard, highest_heard)] with 1-based slot numbers.
    gaps[i] = [other files, DJ clips] in the archive between slot i+1 and slot i+2 (optional)."""
    groups = sorted(((min(v), max(v), n) for n, v in stations.items()))
    problems = []
    for (lo1, hi1, n1), (lo2, hi2, n2) in zip(groups, groups[1:]):
        if lo2 <= hi1:
            problems.append("'%s' (%d-%d) and '%s' (%d-%d) overlap." % (n1, lo1, hi1, n2, lo2, hi2))
    if problems:
        return [], problems
    ranges = []
    for i, (lo, hi, name) in enumerate(groups):
        first = 1 if i == 0 else best_boundary(groups[i - 1][1], lo, gaps) + 1
        last = nslots if i == len(groups) - 1 else best_boundary(hi, groups[i + 1][0], gaps)
        ranges.append((name, first, last, lo, hi))
    return ranges, problems


class SongPicker(tk.Toplevel):
    """Modal list to choose which songs to use when there are more songs than slots."""

    def __init__(self, parent, title, songs, limit, what="slots"):
        super().__init__(parent)
        self.title(TITLE)
        self.songs, self.limit, self.result = list(songs), limit, None
        self.transient(parent)
        self.geometry("620x560")
        self.minsize(480, 380)
        ttk.Label(self, text=title, font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(12, 0))
        ttk.Label(self, text="This folder has %d songs but only %d %s are available. Choose up to %d songs "
                             "(click, Ctrl+click or Shift+click). The rest are not used this time."
                  % (len(self.songs), limit, what, limit), wraplength=580, foreground="#555").pack(anchor="w", padx=12)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=12, pady=6)
        ttk.Button(bar, text="Pick %d at random" % limit, command=self._random).pack(side="left")
        ttk.Button(bar, text="First %d" % limit, command=self._first).pack(side="left", padx=6)
        ttk.Button(bar, text="Clear", command=self._clear).pack(side="left")
        self.count = ttk.Label(bar, text="", font=("Segoe UI", 10, "bold"))
        self.count.pack(side="right")
        box = ttk.Frame(self)
        box.pack(fill="both", expand=True, padx=12)
        self.tree = ttk.Treeview(box, columns=("n",), show="tree", selectmode="extended")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.column("#0", width=560, minwidth=560, stretch=True)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.iids = []
        for s in self.songs:
            self.iids.append(self.tree.insert("", "end", text=os.path.splitext(os.path.basename(s))[0]))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._update())
        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=12, pady=10)
        self.ok = ttk.Button(btns, text="Use these songs", command=self._ok)
        self.ok.pack(side="right", ipadx=8, ipady=3)
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=8, ipadx=8, ipady=3)
        self._random()
        self.grab_set()
        self.wait_window(self)

    def _set(self, idxs):
        self.tree.selection_set([self.iids[i] for i in idxs])
        if idxs:
            self.tree.see(self.iids[idxs[0]])
        self._update()

    def _random(self):
        self._set(sorted(random.sample(range(len(self.songs)), min(self.limit, len(self.songs)))))

    def _first(self):
        self._set(list(range(min(self.limit, len(self.songs)))))

    def _clear(self):
        self._set([])

    def _chosen(self):
        sel = set(self.tree.selection())
        return [s for s, iid in zip(self.songs, self.iids) if iid in sel]

    def _update(self):
        n = len(self._chosen())
        over = n > self.limit
        self.count.config(text="%d of %d selected" % (n, self.limit), foreground="#b3261e" if over else "#1a7f37")
        self.ok.config(state="disabled" if (over or n == 0) else "normal")

    def _ok(self):
        self.result = self._chosen()
        self.destroy()


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ window

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(TITLE)
        for icon in (os.path.join(getattr(sys, "_MEIPASS", ""), "icon.ico"),
                     os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")):
            if os.path.isfile(icon):
                try:
                    self.iconbitmap(default=icon)
                except tk.TclError:
                    pass
                break
        self.geometry("900x880")
        self.minsize(700, 440)
        self.q = queue.Queue()
        self.busy = False
        self.stop_flag = threading.Event()
        s = load_settings()
        self.game_var = tk.StringVar(value=s.get("game_dir", ""))
        self.songs_var = tk.StringVar(value=s.get("songs_dir", ""))
        self.backup_var = tk.StringVar(value=s.get("backup_dir", ""))
        self._build()
        for v in (self.game_var, self.songs_var, self.backup_var):
            v.trace_add("write", lambda *_: self._refresh())
        self._refresh()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)

    # ---------- layout
    def _build(self):
        self.game_infos, self.backup_infos, self.songs_infos = [], [], []
        self.pages = ttk.Frame(self)
        self.home = self._page_home()
        self.page_all = self._page_replace_all()
        self.page_st = self._page_stations()

        self.page_rs = self._page_restore()
        self.status = ttk.Frame(self)
        bar = ttk.Frame(self.status)
        bar.pack(fill="x", padx=10, pady=(6, 0))
        self.stage_lbl = ttk.Label(bar, text="Ready.", font=("Segoe UI", 10, "bold"))
        self.stage_lbl.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="Stop", command=self._stop, state="disabled")
        self.stop_btn.pack(side="right")
        self.pbar = ttk.Progressbar(self.status, maximum=1000)
        self.pbar.pack(fill="x", padx=10, pady=4)
        self.detail_lbl = ttk.Label(self.status, text="", foreground="#333")
        self.detail_lbl.pack(anchor="w", padx=10)
        logf = ttk.Frame(self.status)
        logf.pack(fill="both", expand=True, padx=10, pady=(6, 10))
        self.log = tk.Text(logf, height=5, wrap="word", font=("Consolas", 9), state="disabled")
        sb = ttk.Scrollbar(logf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.show_page("home")

    def show_page(self, which):
        if self.busy:
            return
        for pg in (self.home, self.page_all, self.page_st, self.page_rs):
            pg.pack_forget()
        self.pages.pack_forget()
        self.status.pack_forget()
        if which != "home":
            self.status.pack(side="bottom", fill="x")
        self.pages.pack(fill="both", expand=True)
        {"home": self.home, "all": self.page_all, "st": self.page_st, "rs": self.page_rs}[which].pack(
            fill="both", expand=True)
        self.geometry({"home": "880x500", "all": "900x700", "st": "900x900", "rs": "900x560"}[which])
        self.title(TITLE)

    def _heading(self, parent, text, back=True):
        top = ttk.Frame(parent)
        top.pack(fill="x", padx=10, pady=(12, 4))
        if back:
            ttk.Button(top, text="< Back", command=lambda: self.show_page("home")).pack(side="left", padx=(0, 10))
        ttk.Label(top, text=text, font=("Segoe UI", 13, "bold")).pack(side="left")

    def _page_home(self):
        pg = ttk.Frame(self.pages)
        ttk.Label(pg, text="GTA 6 Radio Swap", font=("Segoe UI", 16, "bold")).pack(anchor="w", padx=14, pady=(16, 0))
        ttk.Label(pg, text="Put your own songs on the in-game radio. Choose how you want to do it:",
                  foreground="#555").pack(anchor="w", padx=14, pady=(0, 10))
        cards = [
            ("Replace All", "all",
             "Every radio song in the game is replaced with songs from ONE folder.\n\n"
             "Your songs play on every station and repeat if you have fewer songs than slots.\n\n"
             "The easiest way: pick the game folder and your songs folder, then click one button."),
            ("Station-wise", "st",
             "Each radio station gets its own songs, from its own folder.\n\n"
             "Leave a station without a folder and it keeps its original songs. You can also write a note name "
             "for each station.\n\n"
             "More control: pick the game folder, then choose a folder for each station."),
        ]
        row = ttk.Frame(pg)
        row.pack(fill="both", expand=True, padx=14, pady=4)
        for c, (title, key, text) in enumerate(cards):
            box = ttk.LabelFrame(row, text="  " + title + "  ", padding=12)
            box.grid(row=0, column=c, sticky="nsew", padx=6)
            row.columnconfigure(c, weight=1, uniform="cards")
            ttk.Label(box, text=text, wraplength=360, justify="left").pack(anchor="w", fill="x")
            ttk.Button(box, text="Choose " + title, command=lambda k=key: self.show_page(k)).pack(
                anchor="w", pady=(14, 0), ipadx=12, ipady=5)
        row.rowconfigure(0, weight=1)
        bot = ttk.Frame(pg)
        bot.pack(fill="x", padx=14, pady=(8, 14))
        ttk.Button(bot, text="Restore Original", command=lambda: self.show_page("rs")).pack(
            side="left", ipadx=10, ipady=3)
        ttk.Label(bot, text="Put the game's original radio songs back.  Close the game before you start; a backup "
                            "of the original audio is kept.", foreground="#555", wraplength=640).pack(
            side="left", padx=10)
        return pg

    def _page_restore(self):
        pg = ttk.Frame(self.pages)
        self._heading(pg, "Restore Original")
        ttk.Label(pg, text="Puts the game's original radio songs back from the backup (takes a few minutes). "
                           "Close the game first.", wraplength=840, foreground="#555").pack(anchor="w", padx=10)
        form = ttk.Frame(pg)
        form.pack(fill="x", padx=10, pady=4)
        form.columnconfigure(1, weight=1)
        self._form_row(form, 0, "Game folder", self.game_var, self._browse_game, self.game_infos)
        self._form_row(form, 1, "Backup folder", self.backup_var, self._browse_backup, self.backup_infos)
        self.restore3_btn = ttk.Button(pg, text="Restore Original", command=self.start_restore)
        self.restore3_btn.pack(anchor="w", padx=10, pady=(10, 0), ipadx=10, ipady=4)
        return pg

    def _form_row(self, parent, r, label, var, cmd, infos):
        ttk.Label(parent, text=label, width=13).grid(row=r * 2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(parent, textvariable=var).grid(row=r * 2, column=1, sticky="ew", pady=(6, 0))
        ttk.Button(parent, text="Browse...", command=cmd).grid(row=r * 2, column=2, padx=(6, 0), pady=(6, 0))
        lbl = ttk.Label(parent, text="", foreground="#555")
        lbl.grid(row=r * 2 + 1, column=1, sticky="w")
        infos.append(lbl)

    def _page_replace_all(self):
        pg = ttk.Frame(self.pages)
        self._heading(pg, "Replace All")
        ttk.Label(pg, text="Every radio song in the game is replaced with the songs in your songs folder. "
                           "Close the game first.", wraplength=840, foreground="#555").pack(anchor="w", padx=10)
        form = ttk.Frame(pg)
        form.pack(fill="x", padx=10, pady=4)
        form.columnconfigure(1, weight=1)
        self._form_row(form, 0, "Game folder", self.game_var, self._browse_game, self.game_infos)
        self._form_row(form, 1, "Songs folder", self.songs_var, self._browse_songs, self.songs_infos)
        self._form_row(form, 2, "Backup folder", self.backup_var, self._browse_backup, self.backup_infos)
        b1 = ttk.Frame(pg)
        b1.pack(anchor="w", padx=10, pady=(10, 0))
        self.replace_btn = ttk.Button(b1, text="Replace Songs", command=self.start_replace)
        self.replace_btn.pack(side="left", ipadx=10, ipady=4)
        self.restore_btn = ttk.Button(b1, text="Restore Original", command=self.start_restore)
        self.restore_btn.pack(side="left", padx=8, ipadx=10, ipady=4)
        return pg

    def _page_stations(self):
        pg = ttk.Frame(self.pages)
        self._heading(pg, "Station-wise")
        ttk.Label(pg, text="Pick a songs folder for EACH station (leave one empty to keep that station's original "
                           "songs). \"Your name\" is only a note for you: the game still shows its own station "
                           "names. Close the game first.", wraplength=840, foreground="#555").pack(anchor="w", padx=10)
        form = ttk.Frame(pg)
        form.pack(fill="x", padx=10, pady=4)
        form.columnconfigure(1, weight=1)
        self._form_row(form, 0, "Game folder", self.game_var, self._browse_game, self.game_infos)
        self._form_row(form, 1, "Backup folder", self.backup_var, self._browse_backup, self.backup_infos)
        qb = ttk.Frame(pg)
        qb.pack(anchor="w", padx=10, pady=(8, 4))
        self.create_btn = ttk.Button(qb, text="Make a folder for each station", command=self.make_station_folders)
        self.create_btn.pack(side="left", ipadx=6, ipady=2)
        self.clear_btn = ttk.Button(qb, text="Clear all folders", command=self.clear_folders)
        self.clear_btn.pack(side="left", padx=6, ipadx=6, ipady=2)
        tb = ttk.Frame(pg)
        tb.pack(fill="x", padx=10)
        self._build_station_table(tb)
        b2 = ttk.Frame(pg)
        b2.pack(anchor="w", padx=10, pady=(8, 0))
        self.fill_btn = ttk.Button(b2, text="Fill stations with their songs", command=self.start_station_fill)
        self.fill_btn.pack(side="left", ipadx=10, ipady=4)
        self.restore2_btn = ttk.Button(b2, text="Restore Original", command=self.start_restore)
        self.restore2_btn.pack(side="left", padx=8, ipadx=10, ipady=4)
        return pg

    # ---------- station table
    def _build_station_table(self, parent):
        saved = load_settings().get("stations", {})
        wrap = ttk.Frame(parent)
        wrap.pack(fill="x")
        hdr = ttk.Frame(wrap)
        hdr.pack(fill="x")
        for c, (txt, w) in enumerate((("Station in the game", 35), ("Your name (optional)", 17), ("Songs folder", 30))):
            ttk.Label(hdr, text=txt, width=w, font=("Segoe UI", 9, "bold")).grid(row=0, column=c, sticky="w", padx=2)
        canvas = tk.Canvas(wrap, height=400, width=760, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(-1 * (e.delta // 120), "units")
                        if str(e.widget).startswith(str(canvas)) else None)
        self.rows = []
        for r, (name, first, last) in enumerate(DEFAULT_STATIONS):
            sv = saved.get(name, {})
            folder = sv.get("folder", "")
            label_var, folder_var = tk.StringVar(value=sv.get("label", "")), tk.StringVar(value=folder)
            ttk.Label(inner, text="%s  (%d slots)" % (name, last - first + 1), width=35).grid(
                row=r, column=0, sticky="w", padx=2, pady=1)
            ttk.Entry(inner, textvariable=label_var, width=18).grid(row=r, column=1, padx=2, pady=1)
            ttk.Entry(inner, textvariable=folder_var, width=32).grid(row=r, column=2, padx=2, pady=1)
            ttk.Button(inner, text="Browse...", command=lambda v=folder_var: self._pick_folder(v)).grid(
                row=r, column=3, padx=2, pady=1)
            for v in (label_var, folder_var):
                v.trace_add("write", lambda *_: self._save_rows())
            self.rows.append({"name": name, "first": first, "last": last, "label": label_var, "folder": folder_var})

    def _pick_folder(self, var):
        start = var.get() if os.path.isdir(var.get()) else None
        d = filedialog.askdirectory(title="Songs folder for this station", initialdir=start)
        if d:
            var.set(os.path.normpath(d))

    def _save_rows(self):
        if not hasattr(self, "rows"):
            return
        s = load_settings()
        s["stations"] = {r["name"]: {"label": r["label"].get(), "folder": r["folder"].get()} for r in self.rows}
        save_settings(s)

    def make_station_folders(self):
        root = filedialog.askdirectory(title="Where should the station folders be made? (an empty folder is best)")
        if not root:
            return
        for r in self.rows:
            d = os.path.join(root, safe_folder_name(r["name"]))
            os.makedirs(d, exist_ok=True)
            r["folder"].set(os.path.normpath(d))
        messagebox.showinfo(TITLE, "A folder was made for each station inside:\n%s\n\nPut songs into the folders of "
                                   "the stations you want to change. Empty folders keep the original songs." % root)
        try:
            os.startfile(os.path.normpath(root))
        except OSError:
            pass

    def clear_folders(self):
        for r in self.rows:
            r["folder"].set("")

    # ---------- field helpers
    def _browse_game(self):
        d = filedialog.askdirectory(title="Select the game folder (the one containing audio.rpf, or its parent)")
        if d:
            self.game_var.set(os.path.normpath(d))
            if not self.backup_var.get():
                self.backup_var.set(os.path.join(os.path.normpath(d), "RadioSwap_backup"))

    def _browse_songs(self):
        d = filedialog.askdirectory(title="Select the folder with your songs")
        if d:
            self.songs_var.set(os.path.normpath(d))

    def _browse_backup(self):
        d = filedialog.askdirectory(title="Select where to keep the backup of the original audio (about 27 GB)")
        if d:
            self.backup_var.set(os.path.normpath(d))

    def _open_songs(self):
        d = self.songs_var.get()
        if d and os.path.isdir(d):
            os.startfile(d)

    def _refresh(self):
        def put(labels, text, color):
            for lb in labels:
                lb.config(text=text, foreground=color)
        arc = find_audio_rpf(self.game_var.get()) if self.game_var.get() else None
        if not self.game_var.get():
            put(self.game_infos, "Choose the game folder.", "#555")
        elif arc:
            put(self.game_infos, "Found " + arc, "#1a7f37")
        else:
            put(self.game_infos, "audio.rpf not found in this folder or its 'game' subfolder.", "#b3261e")
        n = len(list_songs(self.songs_var.get()))
        if not self.songs_var.get():
            put(self.songs_infos, "Choose the folder with your songs (MP3, M4A, WAV, FLAC...).", "#555")
        else:
            put(self.songs_infos, "%d songs found" % n, "#1a7f37" if n else "#b3261e")
        b = self.backup_var.get()
        if not b:
            put(self.backup_infos, "Where the original audio is kept (needs about 27 GB once).", "#555")
        elif os.path.isfile(os.path.join(b, "audio.rpf.original")):
            put(self.backup_infos, "Backup present.", "#1a7f37")
        else:
            put(self.backup_infos, "No backup yet: it will be made on the first run.", "#555")
        s = load_settings()
        s.update({"game_dir": self.game_var.get(), "songs_dir": self.songs_var.get(),
                  "backup_dir": self.backup_var.get()})
        save_settings(s)

    # ---------- thread <-> UI messaging
    def post(self, *msg):
        self.q.put(msg)

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1])
                elif kind == "stage":
                    self.stage_lbl.config(text=msg[1])
                    self.pbar["value"] = 0
                    self.detail_lbl.config(text="")
                    self._t0 = time.time()
                elif kind == "progress":
                    _, done, total, label = msg
                    frac = done / total if total else 1
                    self.pbar["value"] = frac * 1000
                    el = time.time() - getattr(self, "_t0", time.time())
                    left = el / frac - el if frac > 0.01 else 0
                    self.detail_lbl.config(text="%d%%   %s / %s   elapsed %s   left ~%s   %s" % (
                        frac * 100, done, total, fmt_time(el), fmt_time(left) if frac > 0.01 else "...", label))
                    self.title("%d%% - %s" % (frac * 100, TITLE))
                elif kind == "heard":
                    self.listen_lbl.config(text="Hearing slot %d ..." % msg[1])
                elif kind == "visit":
                    self.listen_lbl.config(text="Station visit %d: %s" % (
                        msg[1], "slot %d" % msg[2] if msg[2] else "no music"))
                    self.detail_lbl.config(text="%d station visits so far" % msg[1])
                    self._log("Visit %d: %s" % (msg[1], "slot %d" % msg[2] if msg[2] else "no music heard"))
                elif kind == "listened":
                    self._listened(msg[1], msg[2])
                elif kind == "scanned":
                    self._after_scan(*msg[1:])
                elif kind == "done":
                    self._finish(msg[1], msg[2])
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S  ") + text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_busy(self, busy):
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in (self.replace_btn, self.restore_btn, self.restore2_btn, self.restore3_btn, self.fill_btn, self.create_btn,
                  self.clear_btn):
            b.config(state=st)
        self.stop_btn.config(state="normal" if busy else "disabled")

    def _stop(self):
        if messagebox.askyesno(TITLE, "Stop now? Songs already written stay replaced. "
                                      "You can run it again or Restore Original later."):
            self.stop_flag.set()
            self._log("Stopping after the current songs...")

    def _on_close(self):
        if self.busy and not messagebox.askyesno(TITLE, "Work is still running. Stop and close?"):
            return
        self.stop_flag.set()
        self.destroy()

    def _finish(self, ok, text):
        self._set_busy(False)
        self.title(TITLE)
        self.stage_lbl.config(text=text.split("\n")[0])
        if ok:
            self.pbar["value"] = 1000
        self._refresh()
        (messagebox.showinfo if ok else messagebox.showwarning)(TITLE, text)

    # ---------- shared checks
    def _check_inputs(self, need_songs):
        arc = find_audio_rpf(self.game_var.get())
        if not arc:
            messagebox.showerror(TITLE, "Choose the game folder that contains audio.rpf.")
            return None
        if need_songs and not list_songs(self.songs_var.get()):
            messagebox.showerror(TITLE, "The songs folder has no songs (MP3, M4A, WAV, FLAC...).")
            return None
        if not self.backup_var.get():
            messagebox.showerror(TITLE, "Choose a backup folder.")
            return None
        if is_locked(arc):
            messagebox.showerror(TITLE, "audio.rpf is in use. Close the game and try again.")
            return None
        return arc

    def _need_ffmpeg(self):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            if messagebox.askyesno(TITLE, "FFmpeg (free audio tool) is needed and was not found.\n\n"
                                          "Install it now with winget? A console window will open."):
                _orig_run(["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--accept-source-agreements",
                           "--accept-package-agreements"])
                ffmpeg = find_ffmpeg()
            if not ffmpeg:
                messagebox.showerror(TITLE, "FFmpeg is not available. Install it and try again.")
                return None
        P.FFMPEG = ffmpeg
        return ffmpeg

    def _backup_path(self):
        return os.path.join(self.backup_var.get(), "audio.rpf.original")

    def _stations_path(self):
        return os.path.join(self.backup_var.get(), "stations.json")

    def _load_stations(self):
        try:
            return json.load(open(self._stations_path(), encoding="utf-8"))
        except Exception:
            return {}

    def _save_stations(self, data):
        os.makedirs(self.backup_var.get(), exist_ok=True)
        json.dump(data, open(self._stations_path(), "w", encoding="utf-8"), indent=1)

    def _load_station_text(self):
        data = self._load_stations()
        text = data.get("heard_text") or STATION_HELP
        self.station_text.delete("1.0", "end")
        self.station_text.insert("1.0", text)

    # ---------- start a job: checks, backup, scan (thread) then a follow-up on the UI thread
    def _start(self, mode, need_songs):
        arc = self._check_inputs(need_songs)
        if not arc or not self._need_ffmpeg():
            return
        self.stop_flag.clear()
        self._set_busy(True)
        self._log("Game audio: " + arc)
        threading.Thread(target=self._phase1, args=(arc, mode), daemon=True).start()

    def _phase1(self, arc, mode):
        try:
            bak = self._backup_path()
            os.makedirs(os.path.dirname(bak), exist_ok=True)
            if os.path.isfile(bak):
                if os.path.getsize(bak) != os.path.getsize(arc):
                    raise RuntimeError("The backup and the game's audio.rpf have different sizes (game update?). "
                                       "Restore or move the old backup first.")
                self.post("log", "Backup already present.")
            else:
                need = os.path.getsize(arc) + 2 * 2**30
                if shutil.disk_usage(os.path.dirname(bak)).free < need:
                    raise RuntimeError("Not enough free space in the backup folder (need %.0f GB)." % (need / 2**30))
                self.post("stage", "Backing up the original audio (one time only)")
                R.copy_with_progress(arc, bak, "", progress=lambda a, b, l: self.post("progress", a, b, "MB copied"))
                self.post("log", "Backup saved: " + bak)
            self.post("stage", "Checking the radio song slots")
            known = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "known_slots.json")
            slots, how = R.get_slots(arc, progress=lambda a, b, l: self.post("progress", a, b, "MB scanned"),
                                     cache_path=os.path.join(APPDATA, "slots_cache.json"), known_path=known)
            if not slots:
                raise RuntimeError("No radio song slots were found in this audio.rpf.")
            self.post("log", "%d song slots %s." % (len(slots), {"known": "recognised (no scan needed)",
                                                                "cached": "recognised from the last run",
                                                                "scanned": "found by scanning (remembered for next time)"}[how]))
            self.post("scanned", mode, arc, slots)
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Stopped: %s" % e)

    def _after_scan(self, mode, arc, slots):
        if mode == "replace":
            self._decide_replace(arc, slots)
        elif mode == "markers":
            self._decide_markers(arc, slots)
        elif mode == "stations":
            self._decide_stations(arc, slots)

    # ---------- the writer shared by every mode
    def _write_jobs(self, arc, jobs, stage, log_name):
        """jobs: list of dicts {off, kind: song|marker|restore, path, name}. Runs in a worker thread."""
        bak = self._backup_path()
        workers = max(2, min(8, (os.cpu_count() or 4) // 2))
        log_path = os.path.join(self.backup_var.get(), log_name)

        def job(j):
            if self.stop_flag.is_set():
                raise Cancelled()
            if j["kind"] == "restore":
                return P.read_bank(bak, j["off"]), None
            d = P.read_bank(arc, j["off"])
            marker = j["kind"] == "marker"
            with tempfile.TemporaryDirectory() as tmp:
                new, info = P.build_bank(d, j["path"], tmp, normalize=marker, loop=marker)
                check = P.verify_bank(new, tmp)
            if not check.startswith("ok"):
                raise RuntimeError(check)
            return new, info

        self.post("stage", stage)
        done = skipped = 0
        start = time.time()
        with ThreadPoolExecutor(workers) as ex, open(arc, "r+b") as f, open(log_path, "w", encoding="utf-8") as log:
            log.write("%s  %s\naudio.rpf: %s\n\nslot\toffset\tcontent\tresult\n" % (TITLE, time.ctime(), arc))
            futs = [(j, ex.submit(job, j)) for j in jobs]
            for n, (j, fu) in enumerate(futs, 1):
                try:
                    data, info = fu.result()
                    f.seek(j["off"])
                    f.write(data)
                    done += 1
                    log.write("%s\t%d\t%s\t%s\n" % (j.get("slot", ""), j["off"], j["name"], j["kind"]))
                    label = j["name"]
                except Cancelled:
                    continue
                except Exception as e:
                    skipped += 1
                    log.write("%s\t%d\t-\tskipped: %s\n" % (j.get("slot", ""), j["off"], e))
                    label = "skipped one slot"
                self.post("progress", n, len(jobs), label[:60])
        return done, skipped, time.time() - start, log_path

    # ================================================================ Replace All
    def start_replace(self):
        self._start("replace", need_songs=True)

    def _decide_replace(self, arc, slots):
        songs = list_songs(self.songs_var.get())
        ns, nslots = len(songs), len(slots)
        if ns > nslots:
            pick = SongPicker(self, "Choose the songs to use", songs, nslots).result
            if not pick:
                return self._finish(False, "Cancelled. Nothing was changed.")
            songs = pick
            self._log("You chose %d of %d songs." % (len(songs), ns))
            ns = len(songs)
        elif ns < nslots:
            if not messagebox.askyesno(
                    TITLE, "You have FEWER songs than slots.\n\nSongs: %d\nSlots: %d\n\n"
                           "All %d slots will still be filled: your songs will repeat, each about %d times.\n"
                           "(Add more songs to the folder for less repetition.)\n\nContinue?"
                           % (ns, nslots, nslots, round(nslots / ns))):
                return self._finish(False, "Cancelled. Nothing was changed.")
        elif not messagebox.askyesno(TITLE, "Replace all %d radio songs with your %d songs (each used once)?"
                                     % (nslots, ns)):
            return self._finish(False, "Cancelled. Nothing was changed.")
        threading.Thread(target=self._replace_worker, args=(arc, slots, songs), daemon=True).start()

    def _replace_worker(self, arc, slots, songs):
        try:
            prepared = self._prepare(songs)
            jobs = [{"off": off, "slot": i + 1, "kind": "song", "path": prepared[i % len(prepared)][1],
                     "name": prepared[i % len(prepared)][0]} for i, off in enumerate(slots)]
            done, skipped, secs, log_path = self._write_jobs(arc, jobs, "Replacing radio songs", "last_run_log.txt")
            self._report(done, skipped, secs, log_path, "radio songs replaced",
                         "Start the game, get in a car and change the radio station.")
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Stopped: %s" % e)

    def _prepare(self, songs):
        self.post("stage", "Preparing your songs (volume levelling, cached for next time)")
        prepared = R.level_songs(P.FFMPEG, songs, songs_dir=self.songs_var.get(), cache=CACHE,
                                 progress=lambda a, b, l: self.post("progress", a, b, l),
                                 warn=lambda t: self.post("log", "Warning: " + t))
        if not prepared:
            raise RuntimeError("None of the songs could be read.")
        return prepared

    def _report(self, done, skipped, secs, log_path, what, hint):
        msg = "Done: %d %s%s in %s." % (done, what, (", %d skipped" % skipped) if skipped else "", fmt_time(secs))
        if self.stop_flag.is_set():
            msg = "Stopped: %d %s before stopping." % (done, what)
        self.post("log", msg)
        self.post("log", "Details: " + log_path)
        if not self.stop_flag.is_set():
            msg += "\n\n" + hint
            self.post("log", hint)
        self.post("done", not self.stop_flag.is_set(), msg)

    # ================================================================ Station-wise
    def start_markers(self):
        self._start("markers", need_songs=False)

    def _decide_markers(self, arc, slots):
        if not messagebox.askyesno(
                TITLE, "Fill all %d radio song slots with a voice reading the slot number?\n\n"
                       "After this, every radio station plays spoken numbers instead of songs. "
                       "Play the game and write down 2-4 numbers you hear on each station.\n\n"
                       "Takes about 15-20 minutes. Continue?" % len(slots)):
            return self._finish(False, "Cancelled. Nothing was changed.")
        threading.Thread(target=self._marker_worker, args=(arc, slots), daemon=True).start()

    def _make_spoken_numbers(self, count):
        os.makedirs(MARKERS, exist_ok=True)
        self.post("stage", "Recording spoken slot numbers (Windows voice)")
        ps1 = os.path.join(MARKERS, "speak.ps1")
        open(ps1, "w", encoding="utf-8").write(TTS_SCRIPT)
        proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1,
                                 MARKERS, "1", str(count)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True, creationflags=NO_WINDOW)
        for line in proc.stdout:
            if line.strip().isdigit():
                self.post("progress", int(line), count, "slot %s" % line.strip())
            if self.stop_flag.is_set():
                proc.kill()
                raise Cancelled()
        proc.wait()
        missing = [n for n in range(1, count + 1) if not os.path.isfile(os.path.join(MARKERS, "slot3_%d.wav" % n))]
        if missing:
            raise RuntimeError("Windows speech could not record %d numbers (%s)" % (
                len(missing), (proc.stderr.read() or "").strip()[:200]))

    def _marker_worker(self, arc, slots):
        try:
            self._make_spoken_numbers(len(slots))
            jobs = [{"off": off, "slot": i + 1, "kind": "marker",
                     "path": os.path.join(MARKERS, "slot3_%d.wav" % (i + 1)), "name": "spoken number %d" % (i + 1)}
                    for i, off in enumerate(slots)]
            data = self._load_stations()
            data.update({"rpf_size": os.path.getsize(arc), "slots": slots, "gaps": getattr(self, "_gaps", None)})
            self._save_stations(data)
            done, skipped, secs, log_path = self._write_jobs(arc, jobs, "Writing spoken numbers into the radio",
                                                             "station_finder_log.txt")
            self._report(done, skipped, secs, log_path, "slots now speak their number",
                         "Now play the game: on each station write down 2-4 numbers you hear, "
                         "or let the app do it: start the game, sit in a car and click '2. Listen in game'.")
        except Cancelled:
            self.post("done", False, "Stopped.")
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Stopped: %s" % e)

    def start_listen(self):
        data = self._load_stations()
        if not data.get("slots"):
            return messagebox.showerror(TITLE, "Do step 1 first (fill the radio with spoken numbers).")
        if not messagebox.askokcancel(
                TITLE, "Before you click OK:\n\n"
                       "1. Start the game and sit in any car.\n"
                       "2. Turn the radio on, on any station.\n"
                       "3. Keep the game sound playing through your normal speakers or headphones.\n\n"
                       "After OK the app listens to your PC sound. Each time it says \"Next\", press LB once "
                       "(next station). Keep going until it says \"All done\". That takes about 3-4 rounds "
                       "of the stations, around 10 minutes.\n\n"
                       "You can switch to the game now; you do not need to look at this window."):
            return
        self.stop_flag.clear()
        self._set_busy(True)
        self.listen_lbl.config(text="Starting...")
        self.post("stage", "Listening to the game (press LB when the app says \"Next\")")
        threading.Thread(target=self._listen_worker, args=(len(data["slots"]),), daemon=True).start()

    def _listen_worker(self, nslots):
        try:
            import listen
            k, groups = listen.Listener(nslots, self.post, self.stop_flag).run()
            if not k:
                self.post("done", False, "Listening stopped before the stations were found.")
                return
            self.post("listened", k, groups)
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Listening failed: %s" % e)

    def _listened(self, k, groups):
        lines = ["# Found automatically. Stations are numbered in the order the radio switches through them,",
                 "# starting where you began. Rename them if you like (keep the numbers)."]
        music = 0
        for j, g in enumerate(groups, 1):
            nums = sorted({v for v in g if v is not None})
            if nums:
                music += 1
                lines.append("Station %d: %s" % (j, ", ".join(map(str, nums))))
            else:
                lines.append("# Station %d: no music heard (talk radio or Radio Off)" % j)
        self.station_text.delete("1.0", "end")
        self.station_text.insert("1.0", "\n".join(lines) + "\n")
        self._log("Found %d stations (%d with music)." % (k, music))
        self._finish(True, "Found %d stations (%d with music).\n\nYou can quit the game now. Rename the stations "
                           "in the box if you like, then click '3. Work out stations'." % (k, music))

    def do_ranges(self):
        data = self._load_stations()
        slots = data.get("slots")
        if not slots:
            return messagebox.showerror(TITLE, "Do step 1 first (fill the radio with spoken numbers).")
        text = self.station_text.get("1.0", "end")
        stations, errors = parse_stations(text, len(slots))
        if errors:
            return messagebox.showerror(TITLE, "Please fix these lines:\n\n" + "\n".join(errors))
        if not stations:
            return messagebox.showerror(TITLE, "Type at least one station, e.g.\n\nBollywood Hits: 12, 30, 51")
        ranges, problems = work_out_ranges(stations, len(slots), data.get("gaps"))
        if problems:
            return messagebox.showerror(
                TITLE, "These stations' numbers overlap, so their songs are not stored in separate blocks:\n\n"
                       + "\n".join(problems) + "\n\nCheck the numbers you typed. If they are right, station-wise "
                                               "filling cannot work for these stations.")
        songs_dir = self.songs_var.get()
        if not songs_dir:
            return messagebox.showerror(TITLE, "Choose a songs folder first.")
        lines = []
        for name, first, last, lo, hi in ranges:
            folder = os.path.join(songs_dir, safe_folder_name(name))
            os.makedirs(folder, exist_ok=True)
            lines.append("%s: slots %d-%d (%d songs)   folder: %s" % (name, first, last, last - first + 1,
                                                                    safe_folder_name(name)))
        data.update({"heard_text": text, "stations": stations,
                     "ranges": [[n, f, l] for n, f, l, _, _ in ranges]})
        self._save_stations(data)
        write_station_guide(songs_dir, data["ranges"])
        for ln in lines:
            self._log(ln)
        self._refresh()
        messagebox.showinfo(TITLE, "Stations worked out:\n\n" + "\n".join(lines) +
                            "\n\nA folder for each station was made in your songs folder. Put each station's "
                            "songs in its folder, then click '3. Fill stations with their songs'.\n\n"
                            "Slot boundaries between two stations are estimated half-way between the numbers "
                            "you heard. Numbers heard close to the start and end of a station make it more exact.")

    def start_station_fill(self):
        self._start("stations", need_songs=False)

    def _decide_stations(self, arc, slots):
        if len(slots) != TOTAL_SLOTS:
            return self._finish(False, "This game's audio has %d radio song slots, but the station table is made for "
                                       "%d. Use the 'Replace All' tab instead. Nothing was changed." % (len(slots), TOTAL_SLOTS))
        plan, lines, guide, empty = [], [], [], 0
        for r in self.rows:
            name, first, last = r["name"], r["first"], r["last"]
            folder = r["folder"].get().strip()
            all_songs = sorted(os.path.join(folder, s) for s in list_songs(folder)) if folder and os.path.isdir(folder) else []
            songs, n = all_songs, last - first + 1
            if not songs:
                action, empty = "original songs kept", empty + 1
            elif len(songs) > n:
                pick = SongPicker(self, "%s: choose the songs to use" % name, all_songs, n).result
                if not pick:
                    return self._finish(False, "Cancelled. Nothing was changed.")
                songs = pick
                action = "%d of %d songs chosen by you" % (len(songs), len(all_songs))
                if len(songs) < n:
                    action += ", each repeats about %d times" % round(n / len(songs))
            elif len(songs) < n:
                action = "%d songs, each repeats about %d times" % (len(songs), round(n / len(songs)))
            else:
                action = "%d songs, each used once" % len(songs)
            shown = r["label"].get().strip() or name
            plan.append((shown if shown == name else "%s (%s)" % (name, shown), first, last, songs))
            lines.append("%s (%d slots): %s" % (shown if shown == name else "%s = %s" % (name, shown), n, action))
            guide.append((name, r["label"].get().strip(), folder, all_songs))
        if empty == len(plan):
            return self._finish(False, "No station has a songs folder with songs in it yet.\n\nUse 'Make a folder for "
                                       "each station' (then add songs) or 'Use my Songs folder for every station'.")
        if not messagebox.askyesno(TITLE, "Fill the stations like this?\n\n" + "\n".join(lines) +
                                   "\n\nTakes about 15-20 minutes."):
            return self._finish(False, "Cancelled. Nothing was changed.")
        write_station_guide(APP_DIR, guide)
        self._log("Station guide saved: " + os.path.join(APP_DIR, "Station Guide.txt"))
        threading.Thread(target=self._station_worker, args=(arc, slots, plan), daemon=True).start()

    def _station_worker(self, arc, slots, plan):
        try:
            all_songs = sorted({s for _, _, _, songs in plan for s in songs})
            prepared = dict(self._prepare(all_songs)) if all_songs else {}
            jobs = []
            for name, first, last, songs in plan:
                usable = [s for s in songs if s in prepared]
                for k, slot in enumerate(range(first, last + 1)):
                    off = slots[slot - 1]
                    if usable:
                        s = usable[k % len(usable)]
                        jobs.append({"off": off, "slot": slot, "kind": "song", "path": prepared[s],
                                     "name": "%s / %s" % (name, os.path.basename(s))})
                    else:
                        jobs.append({"off": off, "slot": slot, "kind": "restore", "path": None,
                                     "name": "%s / original song" % name})
            done, skipped, secs, log_path = self._write_jobs(arc, jobs, "Filling stations", "last_run_log.txt")
            self._report(done, skipped, secs, log_path, "slots filled station by station",
                         "Start the game and tune in: each station now plays its own songs.")
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Stopped: %s" % e)

    # ================================================================ Restore
    def start_restore(self):
        arc = self._check_inputs(False)
        if not arc:
            return
        bak = self._backup_path()
        if not os.path.isfile(bak):
            messagebox.showerror(TITLE, "No backup found in:\n" + self.backup_var.get())
            return
        warn = "" if os.path.getsize(bak) == os.path.getsize(arc) else \
            "\n\nWarning: the backup size differs from the current audio.rpf (game update?)."
        if not messagebox.askyesno(TITLE, "Put the original radio songs back?\n\nThis overwrites the game's "
                                          "audio.rpf with the backup." + warn):
            return
        self.stop_flag.clear()
        self._set_busy(True)
        self.stop_btn.config(state="disabled")
        threading.Thread(target=self._restore, args=(arc, bak), daemon=True).start()

    def _restore(self, arc, bak):
        try:
            self.post("stage", "Restoring the original audio")
            R.copy_with_progress(bak, arc, "", progress=lambda a, b, l: self.post("progress", a, b, "MB copied"))
            self.post("log", "Original audio restored.")
            self.post("done", True, "Original radio songs restored.")
        except Exception as e:
            self.post("log", "ERROR: %s" % e)
            self.post("done", False, "Restore failed: %s" % e)


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()
