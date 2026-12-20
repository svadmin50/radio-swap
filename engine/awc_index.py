"""Index AWC audio banks stored in plain form inside an RPF9 archive.

Port of OpenRPF9's AWC carving logic (ComputeAwcEnd / ParseAwcRpf9 / BuildRpf9Multi).
It does not decrypt anything: it only reads AWC containers that sit unencrypted in the file.

usage: python -I awc_index.py <archive.rpf> <out.csv>
"""
import csv
import mmap
import os
import re
import struct
import sys
import time

RPF9_AUDIO_FLAGS = {0xFF020001, 0xFF210001, 0xFF250001, 0xFF610001}
CODECS = {0: "PCM16LE", 1: "ADPCM", 2: "PCM32F", 5: "XMA2", 11: "OPUS"}


def joaat(s):
    h = 0
    for c in s.lower().encode():
        h = (h + c) & 0xFFFFFFFF
        h = (h + (h << 10)) & 0xFFFFFFFF
        h ^= h >> 6
    h = (h + (h << 3)) & 0xFFFFFFFF
    h ^= h >> 11
    h = (h + (h << 15)) & 0xFFFFFFFF
    return h


KNOWN = {joaat(n) & 0x1FFFFFFF: n for n in ("left", "right", "l", "r", "music", "dj", "radio", "mono")}


def is_gta6(flags):
    return flags in RPF9_AUDIO_FLAGS or ((flags >> 16) & 0xFF) >= 0x21


def parse(d, available):
    """Return dict with size + stream summary, or None if not a valid AWC header."""
    if len(d) < 16:
        return None
    magic = struct.unpack_from("<I", d, 0)[0]
    if magic == 0x54414441:
        e = "<"
    elif magic == 0x41444154:
        e = ">"
    else:
        return None
    flags, n, hlen = struct.unpack_from(e + "III", d, 4)
    if n <= 0 or n > 100000 or hlen < 16:
        return None
    rpf9 = is_gta6(flags)
    if rpf9:
        if (flags & 0xFF00FFFF) != 0xFF000001 or (flags & 0x00980000):
            return None
    pos = 16
    if rpf9:
        if flags & 0x00400000: pos += 4
        if flags & 0x00010000: pos += n * 2
        if flags & 0x00200000: pos += (n + 1) * 4
    elif flags & 1:
        pos += n * 2
    if pos + n * 4 > len(d):
        return None
    infos = struct.unpack_from(e + "%dI" % n, d, pos)
    p = pos + n * 4
    total_tags = sum((i >> 29) & 7 for i in infos)
    if p + total_tags * 8 > len(d):
        return None
    end = hlen
    streams = []
    for info in infos:
        sid = info & 0x1FFFFFFF
        tags = {}
        for _ in range((info >> 29) & 7):
            raw = struct.unpack_from(e + "Q", d, p)[0]
            p += 8
            t, size, off = raw >> 56, (raw >> 28) & 0x0FFFFFFF, raw & 0x0FFFFFFF
            tags.setdefault(t, (off, size))
            if size:
                end = max(end, off + size)
        streams.append((sid, tags))
    end = max(hlen, min(end, available))

    # stream format summary
    chans = []  # (samples, rate, codec)
    sids = []
    for sid, tags in streams:
        sids.append(sid)
        if 0x48 in tags:  # multichannel
            off, _ = tags[0x48]
            if off + 12 <= len(d):
                bc, bs, cc = struct.unpack_from(e + "III", d, off)
                for c in range(min(cc, 64)):
                    co = off + 12 + c * 16
                    if co + 16 > len(d):
                        break
                    csid, samples = struct.unpack_from(e + "II", d, co)
                    rate = struct.unpack_from(e + "H", d, co + 10)[0]
                    sids.append(csid & 0x1FFFFFFF)
                    ch = d[co + 13] if 0 < d[co + 13] <= 8 else 1
                    chans.append((samples, rate, d[co + 12], ch))
            continue
        fmt = tags.get(0xFA) or tags.get(0x76)
        if fmt and fmt[0] + 20 <= len(d):
            fo = fmt[0]
            samples = struct.unpack_from(e + "I", d, fo)[0]
            rate = struct.unpack_from(e + "H", d, fo + 8)[0]
            if rpf9 and fmt[1] >= 32 and fo + 0x20 <= len(d):
                codec, ch = d[fo + 0x1C], d[fo + 0x1D]
            else:
                codec, ch = d[fo + 0x13], 1
            chans.append((samples, rate, codec, ch if 0 < ch <= 8 else 1))
    durs = [s / r / c for s, r, _, c in chans if r in (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000)]
    return {
        "size": end,
        "flags": flags,
        "streams": n,
        "encrypted": bool(flags & 2 or flags & 8) and not rpf9,
        "channels_total": sum(c[3] for c in chans),
        "codecs": ",".join(sorted({CODECS.get(c[2], "c%02X" % c[2]) for c in chans})),
        "rates": ",".join(sorted({str(c[1]) for c in chans})),
        "max_dur_s": round(max(durs), 1) if durs else 0,
        "sum_dur_s": round(sum(durs), 1) if durs else 0,
        "known_ids": ",".join(sorted({KNOWN[s] for s in sids if s in KNOWN})),
    }


def main(path, out_csv):
    fsize = os.path.getsize(path)
    t0 = time.time()
    rows = []
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        pattern = re.compile(b"ADAT|TADA")
        pos = 0
        last_report = 0
        while True:
            m = pattern.search(mm, pos)
            if not m:
                break
            hit = m.start()
            pos = hit + 1
            if hit % 16:
                continue
            block = mm[hit:hit + 1024 * 1024]
            try:
                info = parse(block, fsize - hit)
            except struct.error:
                info = None
            if not info:
                continue
            info["offset"] = hit
            rows.append(info)
            pos = (hit + info["size"] + 15) & ~15
            if hit - last_report > 1 << 30:
                last_report = hit
                print("%5.1f GB / %.1f GB  awc=%d  %.0fs" % (hit / 2**30, fsize / 2**30, len(rows), time.time() - t0), flush=True)
    cols = ["offset", "size", "flags", "streams", "channels_total", "codecs", "rates", "max_dur_s", "sum_dur_s", "encrypted", "known_ids"]
    with open(out_csv, "w", newline="") as fo:
        w = csv.DictWriter(fo, fieldnames=cols)
        w.writeheader()
        for r in rows:
            r = dict(r)
            r["flags"] = "0x%08X" % r["flags"]
            w.writerow({k: r[k] for k in cols})
    print("done: %d AWC banks in %.0fs -> %s" % (len(rows), time.time() - t0, out_csv))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
