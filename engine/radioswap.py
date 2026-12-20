"""RadioSwap: replace the game's radio songs with your own songs, and restore the originals.

  python -I radioswap.py replace     (used by "Replace Songs.bat")
  python -I radioswap.py restore     (used by "Restore Original.bat")

Settings (optional) in ..\\settings.ini:
  audio_rpf = E:\\Grand Theft Auto VI\\game\\audio.rpf
"""
import ctypes
import glob
import json
import mmap
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

ENGINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(ENGINE)
sys.path.insert(0, ENGINE)

SONGS_DIR = os.path.join(ROOT, "Songs")
BACKUP = os.path.join(ROOT, "backup", "audio.rpf.original")
CACHE = os.path.join(ROOT, "cache")
LOG = os.path.join(ROOT, "last_run_log.txt")
AUDIO_EXT = (".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma")
MUSIC_FLAGS = 0xFF250001


# ---------------------------------------------------------------- console helpers

def set_title(text):
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(text)
    except Exception:
        pass


def fmt_time(sec):
    sec = int(max(0, sec))
    return "%dm%02ds" % (sec // 60, sec % 60) if sec >= 60 else "%ds" % sec


_last_draw = [0.0]


def bar(done, total, start, label=""):
    now = time.time()
    if done < total and now - _last_draw[0] < 0.25:
        return
    _last_draw[0] = now
    frac = done / total if total else 1
    width = 30
    fill = int(width * frac)
    elapsed = time.time() - start
    eta = elapsed / frac - elapsed if frac > 0 else 0
    line = "\r  [%s%s] %3d%%  %s/%s  elapsed %s  left ~%s  %s" % (
        "#" * fill, "-" * (width - fill), frac * 100, done, total, fmt_time(elapsed), fmt_time(eta), label)
    sys.stdout.write(line[:150].ljust(150))
    sys.stdout.flush()
    set_title("RadioSwap %d%% (%d/%d)" % (frac * 100, done, total))


def step(n, text):
    print("\n[%s] %s" % (n, text))


def fail(msg):
    print("\n  ERROR: " + msg)
    set_title("RadioSwap - error")
    sys.exit(1)


def ask_yes(question):
    ans = input("\n  %s [Y/N]: " % question).strip().lower()
    return ans in ("y", "yes")


# ---------------------------------------------------------------- setup checks

def read_settings():
    s = {}
    p = os.path.join(ROOT, "settings.ini")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if "=" in line and not line.strip().startswith(("#", ";")):
                k, v = line.split("=", 1)
                s[k.strip().lower()] = v.strip().strip('"')
    return s


def find_audio_rpf():
    s = read_settings()
    for cand in (s.get("audio_rpf"), os.path.join(os.path.dirname(ROOT), "game", "audio.rpf")):
        if cand and os.path.isfile(cand):
            return cand
    print("\n  Could not find the game's audio.rpf automatically.")
    path = input("  Paste the full path to audio.rpf: ").strip().strip('"')
    if not os.path.isfile(path):
        fail("file not found: " + path)
    with open(os.path.join(ROOT, "settings.ini"), "w", encoding="utf-8") as f:
        f.write("audio_rpf = %s\n" % path)
    return path


def find_ffmpeg():
    p = shutil.which("ffmpeg")
    if p:
        return p
    pats = [os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*FFmpeg*\**\bin\ffmpeg.exe"),
            os.path.join(ROOT, "ffmpeg", "**", "ffmpeg.exe")]
    for pat in pats:
        hits = glob.glob(pat, recursive=True)
        if hits:
            return hits[0]
    print("\n  FFmpeg (free audio tool) is needed and was not found.")
    if ask_yes("Install it now with winget?"):
        subprocess.run(["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--accept-source-agreements",
                        "--accept-package-agreements"])
        for pat in pats:
            hits = glob.glob(pat, recursive=True)
            if hits:
                return hits[0]
    fail("FFmpeg not available. Install it (winget install Gyan.FFmpeg) and run again.")


def copy_with_progress(src, dst, label, progress=None):
    total = os.path.getsize(src)
    tmp = dst + ".partial"
    start = time.time()
    done = 0
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        while True:
            buf = fi.read(64 * 1024 * 1024)
            if not buf:
                break
            fo.write(buf)
            done += len(buf)
            (progress or (lambda a, b, l: bar(a, b, start, l)))(done // 2**20, total // 2**20, "MB  " + label)
    os.replace(tmp, dst)
    print()


def ensure_backup(arc):
    os.makedirs(os.path.dirname(BACKUP), exist_ok=True)
    if os.path.exists(BACKUP):
        if os.path.getsize(BACKUP) != os.path.getsize(arc):
            fail("the backup and the game's audio.rpf have different sizes. The game may have been updated.\n"
                 "  Restore or delete the old backup folder before continuing.")
        print("  Backup already present: " + BACKUP)
        return
    free = shutil.disk_usage(os.path.dirname(BACKUP)).free
    if free < os.path.getsize(arc) + 2 * 2**30:
        fail("not enough free disk space for the backup (need %.1f GB)." % (os.path.getsize(arc) / 2**30 + 2))
    print("  No backup yet. Copying the original audio.rpf first (one time only)...")
    copy_with_progress(arc, BACKUP, "backup")


# ---------------------------------------------------------------- slot discovery

def find_song_slots(arc, progress=None, with_gaps=False):
    """Scan the archive for AWC banks and return offsets of radio-song slots."""
    import re
    from awc_index import parse
    import awc_patch as P
    size = os.path.getsize(arc)
    banks = []
    start = time.time()
    with open(arc, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        pat = re.compile(b"ADAT|TADA")
        pos = 0
        show_p = progress or (lambda a, b, l: bar(a, b, start, l))

        def next_hit(pos):
            # search in small windows and yield the CPU between them, so a window (GUI) stays responsive
            while pos < size:
                end = min(pos + (4 << 20), size)
                m = pat.search(mm, pos, end)
                if m:
                    return m.start()
                pos = end - 3 if end < size else size
                time.sleep(0.002)
                if (pos >> 20) % 64 == 0:
                    show_p(pos // 2**20, size // 2**20, "MB scanned")
            return None

        while True:
            hit = next_hit(pos)
            if hit is None:
                break
            pos = hit + 1
            if hit % 16:
                continue
            try:
                info = parse(mm[hit:hit + 1024 * 1024], size - hit)
            except Exception:
                info = None
            if not info:
                continue
            info["offset"] = hit
            banks.append(info)
            pos = (hit + info["size"] + 15) & ~15
            (progress or (lambda a, b, l: bar(a, b, start, l)))(hit // 2**20, size // 2**20, "MB scanned")
        (progress or (lambda a, b, l: bar(a, b, start, l)))(size // 2**20, size // 2**20, "MB scanned")
        print()

        # the radio music lives in one long run of music-type banks; find the largest such run
        best, cur, gap = [], [], 0
        for b in banks:
            if b["flags"] == MUSIC_FLAGS:
                cur.append(b)
                gap = 0
            else:
                gap += 1
                if gap > 20:
                    if len(cur) > len(best):
                        best = cur
                    cur, gap = [], 0
        if len(cur) > len(best):
            best = cur
        slots = []
        gaps = []            # gaps[i]: [other banks, DJ voice clips] between slot i+1 and slot i+2
        between = [0, 0]
        for b in best:
            if b["channels_total"] == 2 and 120 <= b["max_dur_s"] < 480:
                try:
                    P.bank_layout(bytearray(mm[b["offset"]:b["offset"] + b["size"]]))
                    if slots:
                        gaps.append(between)
                    slots.append(b["offset"])
                    between = [0, 0]
                    continue
                except Exception:
                    pass
            between = [between[0] + 1, between[1] + (1 if b["channels_total"] == 1 else 0)]
    return (slots, gaps) if with_gaps else slots


def verify_slots(arc, slots, size):
    """Cheap check that every remembered slot offset still holds a stereo music bank (reads ~1 MB per slot)."""
    from awc_index import parse
    if not slots or len(slots) < 100:
        return False
    try:
        with open(arc, "rb") as f:
            for off in slots:
                if off < 0 or off >= size:
                    return False
                f.seek(off)
                info = parse(f.read(1024 * 1024), size - off)
                if not info or info["flags"] != MUSIC_FLAGS or info["channels_total"] != 2 \
                        or not (120 <= info["max_dur_s"] < 480):
                    return False
        return True
    except Exception:
        return False


def get_slots(arc, progress=None, cache_path=None, known_path=None):
    """Radio-song slot offsets without scanning 28 GB: use the remembered list when it still matches this file,
    otherwise scan once and remember the result. Returns (slots, 'known'|'cached'|'scanned')."""
    size = os.path.getsize(arc)
    for label, path in (("cached", cache_path), ("known", known_path)):
        if not path or not os.path.isfile(path):
            continue
        try:
            d = json.load(open(path, encoding="utf-8"))
        except Exception:
            continue
        if d.get("size") == size and verify_slots(arc, d.get("slots"), size):
            return d["slots"], label
    slots = find_song_slots(arc, progress=progress)
    if cache_path and slots:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            json.dump({"size": size, "slots": slots}, open(cache_path, "w"))
        except OSError:
            pass
    return slots, "scanned"


# ---------------------------------------------------------------- song prep

def level_songs(ffmpeg, songs, songs_dir=None, cache=None, progress=None, warn=print):
    songs_dir = songs_dir or SONGS_DIR
    cache = cache or CACHE
    os.makedirs(cache, exist_ok=True)
    out = []
    show = progress or (lambda a, b, l: bar(a, b, start, l))
    start = time.time()
    for i, name in enumerate(songs):
        src = os.path.join(songs_dir, name)
        st = os.stat(src)
        if os.path.isabs(name):
            import hashlib
            base = "%s_%s" % (os.path.splitext(os.path.basename(name))[0],
                              hashlib.md5(os.path.abspath(name).lower().encode("utf-8")).hexdigest()[:8])
        else:
            base = os.path.splitext(name)[0].replace("\\", "__").replace("/", "__")
        key = "%s_%d_%d.flac" % (base, st.st_size, int(st.st_mtime))
        dst = os.path.join(cache, key)
        show(i, len(songs), name[:45])
        if not os.path.exists(dst):
            r = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-i", src, "-vn",
                                "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000", "-ac", "2", "-ar", "48000",
                                dst + ".tmp.flac"], capture_output=True, text=True)
            if r.returncode != 0:
                warn("could not read %s, skipping (%s)" % (name, r.stderr.strip()[:120]))
                continue
            os.replace(dst + ".tmp.flac", dst)
        out.append((name, dst))
    show(len(songs), len(songs), "done")
    if not progress:
        print()
    return out


# ---------------------------------------------------------------- commands

def cmd_replace():
    set_title("RadioSwap")
    print("=" * 70)
    print("  RadioSwap - replace the in-game radio songs with your own songs")
    print("=" * 70)

    step(1, "Checking setup")
    arc = find_audio_rpf()
    ffmpeg = find_ffmpeg()
    os.environ["FFMPEG"] = ffmpeg
    import awc_patch as P
    P.FFMPEG = ffmpeg
    print("  Game audio : " + arc)
    print("  FFmpeg     : " + ffmpeg)
    os.makedirs(SONGS_DIR, exist_ok=True)
    songs = sorted(n for n in os.listdir(SONGS_DIR) if n.lower().endswith(AUDIO_EXT))
    if not songs:
        fail("no songs found. Put MP3/M4A/WAV/FLAC files in:\n  " + SONGS_DIR)
    print("  Songs      : %d in %s" % (len(songs), SONGS_DIR))
    try:
        with open(arc, "r+b"):
            pass
    except PermissionError:
        fail("audio.rpf is locked. Close the game and try again.")

    step(2, "Backing up the original game audio")
    ensure_backup(arc)

    step(3, "Finding the radio song slots in the game audio")
    slots = find_song_slots(arc)
    if not slots:
        fail("no radio song slots found in this audio.rpf.")
    print("  Found %d song slots in the game. You have %d songs." % (len(slots), len(songs)))

    if len(songs) > len(slots):
        print("\n  You have MORE songs than the game has slots (%d songs, %d slots)." % (len(songs), len(slots)))
        print("  Only %d songs can be used." % len(slots))
        print("    R = pick %d of your songs at random and continue" % len(slots))
        print("    C = cancel, so you can keep only %d songs in the Songs folder" % len(slots))
        choice = input("\n  Your choice [R/C]: ").strip().lower()
        if choice != "r":
            print("  Cancelled. Nothing was changed. Keep at most %d songs in:\n  %s" % (len(slots), SONGS_DIR))
            return
        songs = sorted(random.sample(songs, len(slots)))
        print("  Randomly picked %d songs. The rest will not be used this time." % len(songs))
        question = "Replace all %d radio songs with these %d songs (each used once)?" % (len(slots), len(songs))
    elif len(songs) < len(slots):
        reps = len(slots) / len(songs)
        print("\n  You have FEWER songs than slots (%d songs, %d slots)." % (len(songs), len(slots)))
        print("  All %d slots will still be filled: your songs will repeat, each about %d times." % (
            len(slots), round(reps)))
        print("  (Add up to %d more songs to the Songs folder to have less repetition.)" % (len(slots) - len(songs)))
        question = "Fill all %d radio slots by repeating your %d songs?" % (len(slots), len(songs))
    else:
        question = "Replace all %d radio songs with your %d songs (each used once)?" % (len(slots), len(songs))

    if not ask_yes(question):
        print("  Cancelled. Nothing was changed.")
        return

    step(4, "Preparing your songs (volume levelling, cached for next time)")
    prepared = level_songs(ffmpeg, songs)
    if not prepared:
        fail("none of the songs could be read.")

    step(5, "Replacing songs in the game audio")
    workers = max(2, min(8, (os.cpu_count() or 4) // 2))

    def job(i, off):
        name, path = prepared[i % len(prepared)]
        d = P.read_bank(arc, off)
        with tempfile.TemporaryDirectory() as tmp:
            new, info = P.build_bank(d, path, tmp, normalize=False)
            check = P.verify_bank(new, tmp)
        if not check.startswith("ok"):
            raise RuntimeError(check)
        return name, new, info

    start = time.time()
    done = skipped = 0
    with ThreadPoolExecutor(workers) as ex, open(arc, "r+b") as f, open(LOG, "w", encoding="utf-8") as log:
        log.write("RadioSwap run %s\naudio.rpf: %s\n\noffset\tsong\tresult\n" % (time.ctime(), arc))
        futs = [(off, ex.submit(job, i, off)) for i, off in enumerate(slots)]
        for n, (off, fu) in enumerate(futs, 1):
            try:
                name, new, info = fu.result()
                f.seek(off)
                f.write(new)
                done += 1
                fit = "trimmed" if (info["song_s"] or 0) > info["slot_s"] else "padded"
                log.write("%d\t%s\t%s to %.0fs\n" % (off, name, fit, info["slot_s"]))
                label = name[:40]
            except Exception as e:
                skipped += 1
                log.write("%d\t-\tskipped: %s\n" % (off, e))
                label = "skipped one slot"
            bar(n, len(slots), start, label)
    print()

    step(6, "Done")
    print("  Replaced : %d song slots" % done)
    if skipped:
        print("  Skipped  : %d (left as original; see last_run_log.txt)" % skipped)
    print("  Time     : %s" % fmt_time(time.time() - start))
    print("  Log      : " + LOG)
    print("\n  Start the game, get in a car and change the radio station.")
    print("  To undo, run 'Restore Original.bat'.")
    set_title("RadioSwap - finished")


def cmd_restore():
    set_title("RadioSwap - restore")
    print("=" * 70)
    print("  RadioSwap - restore the original game audio")
    print("=" * 70)
    arc = find_audio_rpf()
    if not os.path.exists(BACKUP):
        fail("no backup found at " + BACKUP)
    if os.path.getsize(BACKUP) != os.path.getsize(arc):
        print("  Warning: backup size differs from the current audio.rpf (game update?).")
    if not ask_yes("Overwrite the game's audio.rpf with the original backup?"):
        print("  Cancelled. Nothing was changed.")
        return
    try:
        with open(arc, "r+b"):
            pass
    except PermissionError:
        fail("audio.rpf is locked. Close the game and try again.")
    copy_with_progress(BACKUP, arc, "restoring")
    print("\n  Original radio songs restored. The backup is kept in: " + os.path.dirname(BACKUP))
    set_title("RadioSwap - restored")


if __name__ == "__main__":
    try:
        {"replace": cmd_replace, "restore": cmd_restore}[sys.argv[1] if len(sys.argv) > 1 else "replace"]()
    except KeyboardInterrupt:
        print("\n\n  Stopped by user. Songs already written stay replaced; run again to finish, or restore.")
        sys.exit(1)
