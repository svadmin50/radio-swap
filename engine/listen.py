"""Listen to the PC's sound while the game plays the spoken slot numbers, and work out the stations.

The player sits in a car and presses "next station" each time the app says "Next".
Each visit to a station yields one confirmed slot number. Because the radio cycles through the
stations in a fixed order, visit i and visit i+K are the same station (K = number of stations);
K is found automatically as the smallest cycle that gives every station its own block of slots.
"""
import bisect
import os
import subprocess
import tempfile
import threading
import time
import wave

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
RATE = 16000
WINDOW_S = 4.5          # audio analysed per recognition attempt
HOP_S = 1.5             # how often a new attempt starts
VISIT_TIMEOUT_S = 30    # no number heard on a station for this long: treat it as a no-music station
ROUNDS = 3              # full rounds of the station list needed before finishing
MAX_MINUTES = 30

RECOGNIZER_PS = r"""
Add-Type -AssemblyName System.Speech
$words = @("zero","one","two","three","four","five","six","seven","eight","nine")
$map = @{}; for ($i = 0; $i -lt 10; $i++) { $map[$words[$i]] = $i }
$digits = New-Object System.Speech.Recognition.Choices
$words | ForEach-Object { $digits.Add($_) }
$gb = New-Object System.Speech.Recognition.GrammarBuilder
$gb.Append("slot"); $gb.Append($digits, 3, 3)
$e = New-Object System.Speech.Recognition.SpeechRecognitionEngine (New-Object System.Globalization.CultureInfo "en-US")
$e.LoadGrammar((New-Object System.Speech.Recognition.Grammar $gb))
[Console]::Out.WriteLine("READY"); [Console]::Out.Flush()
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($line -eq $null -or $line -eq "QUIT") { break }
    $out = "-"
    try {
        $e.SetInputToWaveFile($line)
        $r = $e.Recognize()
        if ($r -and $r.Confidence -ge 0.6) {
            $out = (($r.Words | Select-Object -Skip 1 | ForEach-Object { $map[$_.Text] }) -join "")
        }
        $e.SetInputToNull()
    } catch { $out = "-" }
    [Console]::Out.WriteLine($out); [Console]::Out.Flush()
}
"""

CUE_PS = r"""
param([string]$dir)
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile((Join-Path $dir "cue_next.wav")); $s.Speak("Next."); $s.SetOutputToNull()
$s.SetOutputToWaveFile((Join-Path $dir "cue_done.wav")); $s.Speak("All done. You can stop now."); $s.SetOutputToNull()
$s.SetOutputToWaveFile((Join-Path $dir "cue_start.wav")); $s.Speak("Listening. Press next station when you hear next."); $s.SetOutputToNull()
"""


def find_cycle(visits, nslots, rounds=ROUNDS, max_k=40):
    """visits: list of slot numbers or None (no music). Return (K, groups) or (None, None).
    groups[j] = list of numbers heard on station j (in radio order)."""
    for k in range(3, max_k + 1):
        if len(visits) < rounds * k:
            break
        groups = [visits[j::k] for j in range(k)]
        ok = True
        music = []
        for g in groups:
            nums = sorted(v for v in g if v is not None)
            if nums and len(g) - len(nums) > 1:     # a music station silent more than once: wrong cycle
                ok = False
                break
            if nums:
                if len(nums) < rounds - 1:
                    ok = False
                    break
                music.append((nums[len(nums) // 2], nums))
        if not ok or len(music) < 1:
            continue
        music.sort()
        # Sort every reading by slot number and label it with its station's rank (stations ordered by
        # their middle reading). If each station owns one block of slots, the labels read 0,0,1,1,2,...
        # The fewest readings to drop so the labels never go backwards = total - longest
        # non-decreasing subsequence. Right cycle: 0-1 strays. Wrong cycle: many.
        labelled = sorted((v, rank) for rank, (_, nums) in enumerate(music) for v in nums)
        keep = _longest_nondecreasing([rank for _, rank in labelled])
        strays = len(labelled) - len(keep)
        if strays <= len(labelled) // 20:            # no strays allowed until 20+ readings
            dropped = [labelled[i][0] for i in range(len(labelled)) if i not in keep]
            clean = []
            for g in groups:
                g2 = list(g)
                for v in dropped:
                    if v in g2:
                        g2[g2.index(v)] = None
                clean.append(g2)
            return k, clean
    return None, None


def _longest_nondecreasing(seq):
    """Indices of one longest non-decreasing subsequence of seq."""
    tails, tails_idx, prev = [], [], [-1] * len(seq)
    for i, x in enumerate(seq):
        j = bisect.bisect_right(tails, x)
        if j == len(tails):
            tails.append(x)
            tails_idx.append(i)
        else:
            tails[j] = x
            tails_idx[j] = i
        prev[i] = tails_idx[j - 1] if j > 0 else -1
    out, i = set(), tails_idx[-1] if tails_idx else -1
    while i != -1:
        out.add(i)
        i = prev[i]
    return out


class Listener:
    def __init__(self, nslots, post, stop_flag):
        self.nslots = nslots
        self.post = post            # post(kind, *args) to the UI
        self.stop_flag = stop_flag
        self.tmp = tempfile.mkdtemp(prefix="radioswap_listen_")
        self.visits = []
        self.cue_until = 0.0

    # ---- helpers
    def _ps(self, script, *args, interactive=False):
        path = os.path.join(self.tmp, "s%d.ps1" % abs(hash(script)))
        open(path, "w", encoding="utf-8").write(script)
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path] + list(args)
        if interactive:
            return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, bufsize=1, creationflags=NO_WINDOW)
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, creationflags=NO_WINDOW)

    def _cue(self, name):
        import winsound
        self.cue_until = time.time() + 2.5      # don't analyse our own voice
        winsound.PlaySound(os.path.join(self.tmp, "cue_%s.wav" % name), winsound.SND_FILENAME | winsound.SND_ASYNC)

    def _write_wav(self, samples, path):
        import numpy as np
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm.tobytes())

    # ---- main loop (runs in a worker thread)
    def run(self):
        import numpy as np
        import soundcard as sc
        self._ps(CUE_PS, self.tmp)
        rec = self._ps(RECOGNIZER_PS, interactive=True)
        if rec.stdout.readline().strip() != "READY":
            raise RuntimeError("Windows speech recognition could not start (English speech recognizer needed).")
        speaker = sc.default_speaker()
        self.post("log", "Listening to: %s" % speaker.name)
        mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)

        buf = np.zeros(0, dtype="float32")
        readings = []                 # numbers heard since the last confirmed station
        last_confirmed = None
        visit_start = time.time()
        started = time.time()
        attempt = 0
        self._cue("start")
        try:
            with mic.recorder(samplerate=RATE, channels=1) as r:
                while not self.stop_flag.is_set():
                    if time.time() - started > MAX_MINUTES * 60:
                        raise RuntimeError("Stopped after %d minutes without finishing." % MAX_MINUTES)
                    chunk = r.record(numframes=int(RATE * HOP_S))[:, 0]
                    buf = np.concatenate([buf, chunk])[-int(RATE * WINDOW_S):]
                    if len(buf) < RATE * WINDOW_S or time.time() < self.cue_until:
                        continue
                    if float(np.abs(buf).max()) < 0.01:          # silence
                        heard = None
                    else:
                        attempt += 1
                        path = os.path.join(self.tmp, "w%d.wav" % (attempt % 4))
                        self._write_wav(buf, path)
                        rec.stdin.write(path + "\n")
                        rec.stdin.flush()
                        out = rec.stdout.readline().strip()
                        heard = int(out) if out.isdigit() and 1 <= int(out) <= self.nslots else None
                    if heard is not None and heard != last_confirmed:
                        readings.append(heard)
                        self.post("heard", heard)
                    confirmed = None
                    if len(readings) >= 2 and readings[-1] == readings[-2]:
                        confirmed = readings[-1]
                    elif time.time() - visit_start > VISIT_TIMEOUT_S:
                        confirmed = "none"
                    if confirmed is None:
                        continue
                    self.visits.append(None if confirmed == "none" else confirmed)
                    last_confirmed = None if confirmed == "none" else confirmed
                    readings = []
                    self.post("visit", len(self.visits), last_confirmed)
                    k, groups = find_cycle(self.visits, self.nslots)
                    if k:
                        self._cue("done")
                        time.sleep(3)
                        return k, groups
                    self._cue("next")
                    buf = np.zeros(0, dtype="float32")
                    visit_start = time.time() + 2
        finally:
            try:
                rec.stdin.write("QUIT\n")
                rec.stdin.flush()
            except Exception:
                pass
            rec.kill()
        return None, None
