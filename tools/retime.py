# -*- coding: utf-8 -*-
# retime.py — переразметка fragmented mp4 на равномерную сетку кадров.
#
# MediaRecorder штампует времена кадров с джиттером (квант vsync: 17/33/50 мс),
# хотя содержимое — ровный поток. Переразметка: все кадры получают равную
# длительность (total/N тиков, остаток распределён по первым кадрам), tfdt-базы
# фрагментов пересчитываются кумулятивно. Пишем значения на место — размеры
# боксов и смещения не меняются, файл побайтово той же длины.
#
# Меняем только tfdt (base) и trun (sample_duration) — они управляют темпом
# воспроизведения. mdhd/mvhd duration у MediaRecorder и так заглушки.
import struct, sys

def find_boxes(buf, start, end, typ):
    res = []
    p = start
    while p + 8 <= end:
        size, = struct.unpack(">I", buf[p:p+4]); t = buf[p+4:p+8]; hdr = 8
        if size == 1: size, = struct.unpack(">Q", buf[p+8:p+16]); hdr = 16
        elif size == 0: size = end - p
        if size < hdr or p+size > end: break
        if t == typ: res.append((p, p+size))
        if t in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf", b"mvex"):
            res += find_boxes(buf, p+hdr, p+size, typ)
        p += size
    return res

def parse_trun(buf, tp):
    """tp — начало бокса trun. Возвращает (flags, count, [offset длительности
    каждого сэмпла или None, если используется default])."""
    # [size:4][type:4][version:1][flags:3][sample_count:4]...
    flags = struct.unpack(">I", b"\x00"+buf[tp+9:tp+12])[0]
    count, = struct.unpack(">I", buf[tp+12:tp+16])
    q = tp + 16
    if flags & 0x001: q += 4          # data-offset
    if flags & 0x004: q += 4          # first-sample-flags
    default_dur = None
    if flags & 0x010:
        default_dur, = struct.unpack(">I", buf[q:q+4]); q += 4
    if flags & 0x020: q += 4          # default-sample-size
    if flags & 0x040: q += 4          # default-sample-flags
    offs = []
    for _ in range(count):
        off = None
        if flags & 0x100:
            off = q; q += 4           # sample-duration
        if flags & 0x200: q += 4      # sample-size
        if flags & 0x400: q += 4      # sample-flags
        if flags & 0x800: q += 4      # composition-time-offset
        offs.append(off)
    return flags, count, offs, default_dur

def retime(path_in, path_out):
    buf = bytearray(open(path_in, "rb").read())
    # timescale из mdhd
    ts = None
    for s, e in find_boxes(buf, 0, len(buf), b"mdhd"):
        ver = buf[s+8]
        ts = struct.unpack(">I", buf[s+28:s+32] if ver==1 else buf[s+20:s+24])[0]
        break
    if not ts:
        print("ОШИБКА: mdhd/timescale не найдены"); return False
    # все tfdt+trun внутри traf
    tfdts = find_boxes(buf, 0, len(buf), b"tfdt")
    truns = find_boxes(buf, 0, len(buf), b"trun")
    if len(tfdts) != len(truns):
        print(f"ОШИБКА: tfdt={len(tfdts)} trun={len(truns)}"); return False
    frags = []
    total = 0
    for (fp, fe), (tp, te) in zip(tfdts, truns):
        ver = buf[fp+8]
        base_w = 8 if ver==1 else 4
        flags, count, offs, def_dur = parse_trun(buf, tp)
        for off in offs:
            if off is None:
                print("ОШИБКА: сэмпл без явной длительности (default-режим не поддерживается)")
                return False
            total += struct.unpack(">I", buf[off:off+4])[0]
        frags.append({"tfdt": fp, "base_w": base_w, "offs": offs, "count": count})
    n = sum(f["count"] for f in frags)
    if n == 0:
        print("ОШИБКА: кадров нет"); return False
    d, r = divmod(total, n)
    print(f"кадров: {n}, всего тиков: {total}, timescale: {ts}")
    print(f"равномерная длительность: {d} тиков ({d/ts*1000:.3f} мс), +1 тик у первых {r} кадров")
    # переразметка
    cum = 0
    for f in frags:
        # tfdt base = presentation-время первого кадра фрагмента
        base = cum*d + min(cum, r)
        if f["base_w"] == 8:
            buf[f["tfdt"]+12:f["tfdt"]+20] = struct.pack(">Q", base)
        else:
            buf[f["tfdt"]+12:f["tfdt"]+16] = struct.pack(">I", base)
        for j, off in enumerate(f["offs"]):
            i = cum + j
            dur = d + (1 if i < r else 0)
            buf[off:off+4] = struct.pack(">I", dur)
        cum += f["count"]
    assert cum == n
    open(path_out, "wb").write(buf)
    print(f"записано: {path_out} ({len(buf)} байт, вход {len(open(path_in,'rb').read())})")
    return True

if __name__ == "__main__":
    retime(sys.argv[1], sys.argv[2])
