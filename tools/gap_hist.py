# -*- coding: utf-8 -*-
# gap_hist.py — полная гистограмма gap-ов fragmented mp4 + locate stalls.
# Парсинг trun/tfdt — как в trun_pacing.py (проверенный).
import struct, sys

def find_boxes(buf, start, end, typ):
    res = []
    p = start
    while p + 8 <= end:
        size, = struct.unpack(">I", buf[p:p+4]); t = buf[p+4:p+8]; hdr = 8
        if size == 1: size, = struct.unpack(">Q", buf[p+8:p+16]); hdr = 16
        elif size == 0: size = end - p
        if size < hdr or p+size > end: break
        if t == typ: res.append((p+hdr, p+size))
        if t in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf", b"mvex"):
            res += find_boxes(buf, p+hdr, p+size, typ)
        p += size
    return res

def frame_times(path):
    buf = open(path, "rb").read()
    ts = None
    for s, e in find_boxes(buf, 0, len(buf), b"mdhd"):
        ver = buf[s]
        ts = struct.unpack(">I", buf[s+20:s+24] if ver==1 else buf[s+12:s+16])[0]
        break
    frames = []
    for (ts_, te), (rn, re_) in zip(find_boxes(buf,0,len(buf),b"tfdt"), find_boxes(buf,0,len(buf),b"trun")):
        ver = buf[ts_]
        base = struct.unpack(">Q", buf[ts_+4:ts_+12])[0] if ver==1 else struct.unpack(">I", buf[ts_+4:ts_+8])[0]
        flags = struct.unpack(">I", b"\x00"+buf[rn+1:rn+4])[0]
        cnt, = struct.unpack(">I", buf[rn+4:rn+8])
        q = rn + 8
        if flags & 0x001: q += 4
        if flags & 0x004: q += 4
        decode_t = base
        for _ in range(cnt):
            dur = cts = None
            if flags & 0x100: dur, = struct.unpack(">i", buf[q:q+4]); q += 4
            if flags & 0x200: q += 4
            if flags & 0x400: q += 4
            if flags & 0x800: cts, = struct.unpack(">i", buf[q:q+4]); q += 4
            pres = decode_t + (cts if cts is not None else 0)
            frames.append((pres, dur if dur is not None else 0))
            decode_t += (dur if dur is not None else 0)
    frames.sort(key=lambda x: x[0])
    return ts, [(p/ts*1000, d/ts*1000) for p, d in frames]

def main(path):
    ts, ft = frame_times(path)
    times = [t for t, d in ft]
    durs = [d for t, d in ft]
    gaps = [times[i+1]-times[i] for i in range(len(times)-1)]
    n = len(times)
    print(f"кадров: {n}, длительность: {times[-1]+durs[-1]:.1f} мс, ср. fps: {(n-1)/((times[-1]+durs[-1])/1000):.1f}")
    buckets = [(0,10),(10,20),(20,28),(28,38),(38,48),(48,60),(60,100),(100,100000)]
    print("\nгистограмма gap (мс):")
    for lo, hi in buckets:
        c = sum(1 for g in gaps if lo <= g < hi)
        bar = "#" * (c * 60 // max(1, len(gaps)))
        print(f"  [{lo:4d},{hi:6d}): {c:4d} ({100*c/len(gaps):4.1f}%) {bar}")
    print("\nаномалии (gap <10 или >60 мс):")
    for i, g in enumerate(gaps):
        if g < 10 or g > 60:
            print(f"  gap {g:7.2f} мс на кадре {i} (t={times[i]:8.1f} мс)")
    print(f"\nпервые 6 кадров: t={[round(t,1) for t in times[:6]]}")
    print(f"                dur={[round(d,1) for d in durs[:6]]}")
    print(f"последние 6 кадров: t={[round(t,1) for t in times[-6:]]}")
    print(f"                   dur={[round(d,1) for d in durs[-6:]]}")

if __name__ == "__main__":
    main(sys.argv[1])
