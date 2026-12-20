"""Extract Opus audio from AWC banks inside an RPF9 archive into playable .opus files.

Port of OpenRPF9's ParseAwcRpf9 / ExtractRpf9OpusMulti / BuildOggOpus. No decryption.

usage: python -I awc_extract.py <archive.rpf> <out_dir> <offset> [<offset> ...]
       python -I awc_extract.py <archive.rpf> <out_dir> --list <file_with_offsets>
"""
import mmap
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from awc_index import parse as index_parse  # noqa: E402

# ---------- Ogg / Opus writer ----------

def _crc_table():
    t = []
    for i in range(256):
        v = i << 24
        for _ in range(8):
            v = ((v << 1) ^ 0x04C11DB7) if v & 0x80000000 else (v << 1)
        t.append(v & 0xFFFFFFFF)
    return t

CRC = _crc_table()


def ogg_crc(b):
    c = 0
    for x in b:
        c = ((c << 8) & 0xFFFFFFFF) ^ CRC[((c >> 24) ^ x) & 0xFF]
    return c


def page(serial, seq, htype, granule, packets):
    lacing = bytearray()
    for p in packets:
        n = len(p)
        while n >= 255:
            lacing.append(255)
            n -= 255
        lacing.append(n)
    hdr = bytearray(b"OggS" + struct.pack("<BBqIII", 0, htype, granule, serial, seq, 0) + bytes([len(lacing)]) + lacing)
    body = b"".join(packets)
    c = ogg_crc(bytes(hdr) + body)
    struct.pack_into("<I", hdr, 22, c)
    return bytes(hdr) + body


def opus_samples(p):
    if not p:
        return 0
    toc = p[0]
    cfg, code = toc >> 3, toc & 3
    if cfg < 12:
        fs = (480, 960, 1920, 2880)[cfg & 3]
    elif cfg < 16:
        fs = 480 if (cfg & 1) == 0 else 960
    else:
        fs = (120, 240, 480, 960)[cfg & 3]
    if code == 0:
        n = 1
    elif code in (1, 2):
        n = 2
    else:
        if len(p) < 2:
            return 0
        n = p[1] & 0x3F
    return n * fs


def build_ogg(packets, channels, pre_skip=312):
    out = []
    seq = 0
    serial = 0x4F505553
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, channels, pre_skip, 48000, 0, 0)
    out.append(page(serial, seq, 2, 0, [head])); seq += 1
    vendor = b"awc_extract"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    out.append(page(serial, seq, 0, 0, [tags])); seq += 1
    gran = pre_skip
    i = 0
    while i < len(packets):
        chunk, segs = [], 0
        while i < len(packets) and len(chunk) < 50:
            s = len(packets[i]) // 255 + 1
            if segs + s > 255:
                break
            chunk.append(packets[i]); segs += s
            gran += opus_samples(packets[i])
            i += 1
        out.append(page(serial, seq, 4 if i >= len(packets) else 0, gran, chunk)); seq += 1
    return b"".join(out)


# ---------- AWC packet collection ----------

def collect_2k(blob, start, length, packets):
    end = min(len(blob), start + length)
    b = start
    while b < end:
        bend = min(end, b + 0x800)
        p = b
        while p + 2 <= bend:
            n = blob[p] | (blob[p + 1] << 8)
            if n == 0:
                break
            if n > 1276 or p + 2 + n > bend:
                return False
            packets.append(bytes(blob[p + 2:p + 2 + n]))
            p += 2 + n
        if any(blob[p:bend]):
            return False
        b += 0x800
    return True


def probe_superblock(blob):
    if len(blob) < 4096:
        return None
    n = tot = 0
    while (n + 1) * 24 <= min(len(blob), 2048):
        if struct.unpack_from("<I", blob, n * 24)[0] != 0xFFFFFFFF:
            break
        c = struct.unpack_from("<I", blob, n * 24 + 4)[0]
        if c == 0 or c > 255:
            break
        tot += c; n += 1
    return n if n >= 1 and tot <= 255 else None


def collect_superblock(blob, nsub, idx, packets):
    saw = False
    for sb in range(0, len(blob), 0x80000):
        sblen = min(0x80000, len(blob) - sb)
        if sblen < nsub * 24:
            break
        counts, ok = [], True
        for s in range(nsub):
            if struct.unpack_from("<I", blob, sb + s * 24)[0] != 0xFFFFFFFF:
                ok = False; break
            counts.append(struct.unpack_from("<I", blob, sb + s * 24 + 4)[0])
        tot = sum(counts) if ok else 0
        if not ok or tot == 0 or tot > 256:
            continue
        saw = True
        dirblks = max(1, (nsub * 24 + tot * 4 + 2047) // 2048)
        start = dirblks + sum(counts[:idx])
        bs, be = sb + start * 2048, min(sb + (start + counts[idx]) * 2048, sb + sblen)
        if bs < be and not collect_2k(blob, bs, be - bs, packets):
            return False
    return saw and len(packets) > 0


def channels_of(packets, fallback=1):
    big = max(packets, key=len, default=None)
    if not big:
        return fallback
    return 2 if big[0] & 0x04 else 1


def awc_tracks(d):
    """Yield (label, packets, channels) for every Opus track in one AWC bank (little-endian RPF9)."""
    if d[:4] != b"ADAT":
        return
    flags, n, hlen = struct.unpack_from("<III", d, 4)
    pos = 16
    if flags & 0x00400000: pos += 4
    if flags & 0x00010000: pos += n * 2
    if flags & 0x00200000: pos += (n + 1) * 4
    infos = struct.unpack_from("<%dI" % n, d, pos)
    p = pos + n * 4
    streams = []
    for info in infos:
        tags = {}
        for _ in range((info >> 29) & 7):
            raw = struct.unpack_from("<Q", d, p)[0]; p += 8
            tags.setdefault(raw >> 56, (raw & 0x0FFFFFFF, (raw >> 28) & 0x0FFFFFFF))
        streams.append((info & 0x1FFFFFFF, tags))
    for si, (sid, tags) in enumerate(streams):
        dat = tags.get(0x55) or tags.get(0x44)
        if 0x48 in tags and dat:
            fo = tags[0x48][0]
            bc, bsz, cc = struct.unpack_from("<III", d, fo)
            codecs = [d[fo + 12 + c * 16 + 12] for c in range(cc)]
            if not codecs or codecs[0] not in (11, 0x0D):
                continue
            bsz = bsz or 0x80000
            blob = d[dat[0]:dat[0] + (bc * bsz if bc else len(d) - dat[0])]
            nsub = probe_superblock(blob)
            if nsub is None:
                continue
            for c in range(cc):
                pk = []
                if collect_superblock(blob, nsub, c, pk):
                    yield ("s%02d_c%02d" % (si, c), pk, channels_of(pk))
            continue
        fmt = tags.get(0xFA) or tags.get(0x76)
        if not fmt or not dat or fmt[1] < 32:
            continue
        if d[fmt[0] + 0x1C] != 11:
            continue
        blob = d[dat[0]:dat[0] + dat[1]]
        pk = []
        nsub = probe_superblock(blob)
        ok = collect_superblock(blob, nsub, 0, pk) if nsub == 1 else collect_2k(blob, 0, len(blob), pk)
        if ok and pk:
            yield ("s%02d" % si, pk, channels_of(pk, d[fmt[0] + 0x1D] or 1))


def main():
    arc, out_dir = sys.argv[1], sys.argv[2]
    if sys.argv[3] == "--list":
        offsets = [int(x) for x in open(sys.argv[4]).read().split()]
    else:
        offsets = [int(x) for x in sys.argv[3:]]
    os.makedirs(out_dir, exist_ok=True)
    fsize = os.path.getsize(arc)
    written = 0
    with open(arc, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for off in offsets:
            info = index_parse(mm[off:off + 1024 * 1024], fsize - off)
            if not info:
                print("skip %d: not an AWC header" % off)
                continue
            d = mm[off:off + info["size"]]
            for label, pk, ch in awc_tracks(d):
                secs = sum(opus_samples(p) for p in pk) / 48000
                if secs < 1:
                    continue
                name = "%012d_%s_%dm%02ds.opus" % (off, label, secs // 60, secs % 60)
                with open(os.path.join(out_dir, name), "wb") as fo:
                    fo.write(build_ogg(pk, ch))
                written += 1
                print("%s  ch=%d  %.1fs" % (name, ch, secs), flush=True)
    print("written=%d" % written)


if __name__ == "__main__":
    main()
