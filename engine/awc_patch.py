"""Replace the audio of a stereo Opus song bank (RPF9 AWC) in place, keeping its exact byte layout.

The bank's headers, block directories and sample tables are left untouched. Only the Opus packets
inside each 2 KB block are swapped for packets of a new song, encoded so that every block keeps the
same packet count (so all sample positions stay valid) and still fits in 2048 bytes.

usage:
  python -I awc_patch.py patch   <archive.rpf> <offset> <song_file> [--dry-run <out_bank.bin>]
  python -I awc_patch.py restore <archive.rpf> <backup.rpf> <offset>
  python -I awc_patch.py verify  <archive.rpf> <offset>
"""
import mmap
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from awc_index import parse as index_parse  # noqa: E402
from awc_extract import awc_tracks, opus_samples  # noqa: E402

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FRAME = 960          # 20 ms at 48 kHz
BLOCK = 0x800
SUPER = 0x80000
NORMAL_K = 6         # packets per block in normal 128 kbps CBR blocks
FULL_BYTES = 320     # 128 kbps CBR packet size


def read_bank(arc, off):
    size = os.path.getsize(arc)
    with open(arc, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        info = index_parse(mm[off:off + 1024 * 1024], size - off)
        if not info:
            raise SystemExit("no AWC bank at offset %d" % off)
        return bytearray(mm[off:off + info["size"]])


def bank_layout(d):
    """Return (data_offset, blocks) where blocks = [(abs_offset_in_bank, packet_count, used_bytes)]."""
    if d[:4] != b"ADAT":
        raise ValueError("not a little-endian AWC")
    flags, n, hlen = struct.unpack_from("<III", d, 4)
    pos = 16
    if flags & 0x00400000: pos += 4
    if flags & 0x00010000: pos += n * 2
    if flags & 0x00200000: pos += (n + 1) * 4
    infos = struct.unpack_from("<%dI" % n, d, pos)
    p = pos + n * 4
    tags = {}
    for _ in range((infos[0] >> 29) & 7):
        raw = struct.unpack_from("<Q", d, p)[0]; p += 8
        tags.setdefault(raw >> 56, (raw & 0x0FFFFFFF, (raw >> 28) & 0x0FFFFFFF))
    if 0x48 not in tags or 0x55 not in tags:
        raise ValueError("bank has no multichannel stream format / data chunk")
    fo = tags[0x48][0]
    bc, bsz, cc = struct.unpack_from("<III", d, fo)
    codec, ch = d[fo + 12 + 12], d[fo + 12 + 13]
    if cc != 1 or ch != 2 or codec != 11 or bsz != SUPER:
        raise ValueError("unsupported layout: tracks=%d channels=%d codec=%d blocksize=%x" % (cc, ch, codec, bsz))
    doff, dsz = tags[0x55]
    blocks = []
    for sb in range(doff, doff + dsz, SUPER):
        if struct.unpack_from("<I", d, sb)[0] != 0xFFFFFFFF:
            raise ValueError("bad superblock marker at %x" % sb)
        nb = struct.unpack_from("<I", d, sb + 4)[0]
        dirblk = max(1, (24 + nb * 4 + BLOCK - 1) // BLOCK)
        for b in range(nb):
            q0 = sb + (dirblk + b) * BLOCK
            q, k = q0, 0
            while q + 2 <= q0 + BLOCK:
                L = d[q] | (d[q + 1] << 8)
                if L == 0 or q + 2 + L > q0 + BLOCK:
                    break
                k += 1; q += 2 + L
            blocks.append((q0, k, q - q0))
    return doff, blocks


def ogg_packets(path):
    data = open(path, "rb").read()
    pkts, cur, p = [], b"", 0
    while p < len(data):
        if data[p:p + 4] != b"OggS":
            raise ValueError("bad ogg page")
        nseg = data[p + 26]
        lac = data[p + 27:p + 27 + nseg]
        q = p + 27 + nseg
        for L in lac:
            cur += data[q:q + L]; q += L
            if L < 255:
                pkts.append(cur); cur = b""
        p = q
    return pkts[2:]  # drop OpusHead / OpusTags


def make_pcm(song, total_frames, lead_frames, tail_frames, out_pcm, normalize=True, loop=False):
    body = (total_frames - lead_frames - tail_frames) * FRAME
    fade = min(3 * 48000, body // 4)
    af = (("loudnorm=I=-14:TP=-1.5:LRA=11," if normalize else "") + "aresample=48000,"
          "atrim=end_sample=%d,apad=whole_len=%d,afade=t=out:start_sample=%d:nb_samples=%d,"
          "afade=t=in:nb_samples=480" % (body, body, body - fade, fade))
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y"] + (["-stream_loop", "-1"] if loop else []) + ["-i", song, "-vn", "-ac", "2",
                    "-af", af, "-f", "s16le", "-ar", "48000", "-acodec", "pcm_s16le", out_pcm], check=True)
    raw = open(out_pcm, "rb").read()
    raw = raw[:body * 4].ljust(body * 4, b"\0")
    open(out_pcm, "wb").write(b"\0" * (lead_frames * FRAME * 4) + raw + b"\0" * (tail_frames * FRAME * 4))
    # report how much of the song fit
    probe = subprocess.run([FFMPEG, "-hide_banner", "-i", song], capture_output=True, text=True).stderr
    dur = None
    for line in probe.splitlines():
        if "Duration:" in line:
            h, m, s = line.split("Duration:")[1].split(",")[0].strip().split(":")
            dur = int(h) * 3600 + int(m) * 60 + float(s)
    return dur, body / 48000


def encode(pcm, nbytes, out_ogg):
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y", "-f", "s16le", "-ar", "48000", "-ac", "2",
                    "-i", pcm, "-c:a", "libopus", "-application", "lowdelay", "-frame_duration", "20",
                    "-vbr", "off", "-cutoff", "20000", "-b:a", str(nbytes * 400), out_ogg], check=True)
    return ogg_packets(out_ogg)


def build_bank(d, song, work, normalize=True, loop=False):
    doff, blocks = bank_layout(d)
    total = sum(k for _, k, _ in blocks)
    lead = blocks[0][1] if blocks[0][1] > NORMAL_K else 0
    tail = blocks[-1][1] if blocks[-1][1] > NORMAL_K and len(blocks) > 1 else 0
    pcm = os.path.join(work, "song.pcm")
    song_dur, slot_dur = make_pcm(song, total, lead, tail, pcm, normalize, loop)

    sizes = {}
    for _, k, _ in blocks:
        sizes[k] = min(FULL_BYTES, (BLOCK - 2 * k) // k)
    variants = {}
    for s in sorted(set(sizes.values())):
        pk = encode(pcm, s, os.path.join(work, "v%d.ogg" % s))
        if len(pk) < total:
            raise RuntimeError("encoder produced %d packets, need %d" % (len(pk), total))
        variants[s] = pk

    out = bytearray(d)
    g = 0
    low_blocks = 0
    for q0, k, _ in blocks:
        s = sizes[k]
        pk = variants[s][g:g + k]
        if any(len(x) > s or x[0] & 3 for x in pk):
            # fall back to the smallest variant that fits
            raise RuntimeError("packet over budget / multi-frame packet at block %x" % q0)
        blob = b"".join(struct.pack("<H", len(x)) + x for x in pk)
        if len(blob) > BLOCK:
            raise RuntimeError("block overflow at %x" % q0)
        out[q0:q0 + BLOCK] = blob.ljust(BLOCK, b"\0")
        if s < FULL_BYTES:
            low_blocks += 1
        g += k
    return out, {"packets": total, "lead_s": lead * 0.02, "tail_s": tail * 0.02, "song_s": song_dur,
                 "slot_s": slot_dur, "reduced_blocks": low_blocks, "blocks": len(blocks),
                 "bitrate_variants": sorted(s * 400 for s in variants)}


def verify_bank(d, work):
    tracks = list(awc_tracks(bytes(d)))
    if len(tracks) != 1:
        return "expected 1 track, got %d" % len(tracks)
    _, pk, ch = tracks[0]
    from awc_extract import build_ogg
    p = os.path.join(work, "verify.opus")
    open(p, "wb").write(build_ogg(pk, ch))
    r = subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-i", p, "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True)
    r2 = subprocess.run([FFMPEG, "-hide_banner", "-i", p, "-af", "volumedetect", "-f", "null", "-"],
                        capture_output=True, text=True)
    vol = " ".join(l.split("] ")[1] for l in r2.stderr.splitlines() if "mean_volume" in l or "max_volume" in l)
    return "ok: %d packets, %.1fs, decode errors: %s, %s" % (
        len(pk), sum(opus_samples(x) for x in pk) / 48000, "none" if not r.stderr.strip() else r.stderr.strip()[:200], vol)


def main():
    cmd = sys.argv[1]
    if cmd == "patch":
        arc, off, song = sys.argv[2], int(sys.argv[3]), sys.argv[4]
        dry = sys.argv[6] if len(sys.argv) > 6 and sys.argv[5] == "--dry-run" else None
        d = read_bank(arc, off)
        with tempfile.TemporaryDirectory() as work:
            new, info = build_bank(d, song, work)
            assert len(new) == len(d)
            check = verify_bank(new, work)
        print("offset=%d song=%s" % (off, os.path.basename(song)))
        print("  slot %.1fs, song %.1fs -> %s" % (info["slot_s"], info["song_s"] or -1,
              "trimmed with fade-out" if (info["song_s"] or 0) > info["slot_s"] else "padded with silence"))
        print("  blocks %d (reduced-bitrate %d), variants %s" % (info["blocks"], info["reduced_blocks"], info["bitrate_variants"]))
        print("  verify:", check)
        if not check.startswith("ok"):
            raise SystemExit("verification failed, nothing written")
        if dry:
            open(dry, "wb").write(new)
            print("  dry run: wrote bank to", dry)
            return
        with open(arc, "r+b") as f:
            f.seek(off); f.write(new)
        print("  written to archive")
    elif cmd == "restore":
        arc, bak, off = sys.argv[2], sys.argv[3], int(sys.argv[4])
        d = read_bank(bak, off)
        with open(arc, "r+b") as f:
            f.seek(off); f.write(d)
        print("restored %d bytes at %d from backup" % (len(d), off))
    elif cmd == "verify":
        arc, off = sys.argv[2], int(sys.argv[3])
        with tempfile.TemporaryDirectory() as work:
            print(verify_bank(read_bank(arc, off), work))


if __name__ == "__main__":
    main()
