"""Step 1 of station-wise mode without the window: fill every radio song slot with its spoken slot number.

usage: python -I headless_markers.py <game_dir> <backup_dir> <progress_file>
Same work as the app's "1. Fill radio with spoken numbers" button.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gui  # noqa: E402  (reuses its helpers; no window is created)
import awc_patch as P  # noqa: E402
import radioswap as R  # noqa: E402


def main():
    game_dir, backup_dir, progress = sys.argv[1:4]
    out = open(progress, "w", encoding="utf-8", buffering=1)

    def say(msg):
        out.write("%s  %s\n" % (time.strftime("%H:%M:%S"), msg))

    arc = gui.find_audio_rpf(game_dir)
    ffmpeg = gui.find_ffmpeg()
    if not arc or not ffmpeg:
        say("ERROR: audio.rpf or ffmpeg not found")
        sys.exit(1)
    P.FFMPEG = ffmpeg
    bak = os.path.join(backup_dir, "audio.rpf.original")
    if not os.path.isfile(bak) or os.path.getsize(bak) != os.path.getsize(arc):
        say("ERROR: backup missing or different size - not writing anything")
        sys.exit(1)
    say("game audio: %s" % arc)
    say("backup OK (%d bytes)" % os.path.getsize(bak))

    say("scanning for song slots...")
    slots, gaps = R.find_song_slots(arc, progress=lambda a, b, l: None, with_gaps=True)
    say("found %d slots" % len(slots))

    os.makedirs(gui.MARKERS, exist_ok=True)
    ps1 = os.path.join(gui.MARKERS, "speak.ps1")
    open(ps1, "w", encoding="utf-8").write(gui.TTS_SCRIPT)
    say("recording spoken numbers (Windows voice)...")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1, gui.MARKERS,
                    "1", str(len(slots))], capture_output=True, stdin=subprocess.DEVNULL,
                   creationflags=gui.NO_WINDOW)
    missing = [n for n in range(1, len(slots) + 1)
               if not os.path.isfile(os.path.join(gui.MARKERS, "slot3_%d.wav" % n))]
    if missing:
        say("ERROR: %d spoken numbers missing" % len(missing))
        sys.exit(1)
    say("spoken numbers ready")

    # save station data for the app (same file the app uses)
    sp = os.path.join(backup_dir, "stations.json")
    try:
        data = json.load(open(sp, encoding="utf-8"))
    except Exception:
        data = {}
    data.update({"rpf_size": os.path.getsize(arc), "slots": slots, "gaps": gaps})
    json.dump(data, open(sp, "w", encoding="utf-8"), indent=1)

    def job(i, off):
        d = P.read_bank(arc, off)
        with tempfile.TemporaryDirectory() as tmp:
            new, _ = P.build_bank(d, os.path.join(gui.MARKERS, "slot3_%d.wav" % (i + 1)), tmp,
                                  normalize=True, loop=True)
            check = P.verify_bank(new, tmp)
        if not check.startswith("ok"):
            raise RuntimeError(check)
        return new

    workers = max(2, min(8, (os.cpu_count() or 4) // 2))
    done = skipped = 0
    t0 = time.time()
    with ThreadPoolExecutor(workers) as ex, open(arc, "r+b") as f, \
            open(os.path.join(backup_dir, "station_finder_log.txt"), "w", encoding="utf-8") as log:
        log.write("slot\toffset\tresult\n")
        futs = [(i, off, ex.submit(job, i, off)) for i, off in enumerate(slots)]
        for n, (i, off, fu) in enumerate(futs, 1):
            try:
                f.seek(off)
                f.write(fu.result())
                done += 1
                log.write("%d\t%d\tspoken\n" % (i + 1, off))
            except Exception as e:
                skipped += 1
                log.write("%d\t%d\tskipped: %s\n" % (i + 1, off, e))
            if n % 25 == 0 or n == len(futs):
                say("written %d/%d (skipped %d), %.0f min elapsed" % (n, len(futs), skipped, (time.time() - t0) / 60))
    say("FINISHED: %d slots now speak their number, %d skipped" % (done, skipped))


if __name__ == "__main__":
    main()
