# -*- coding: utf-8 -*-
"""mp4fix.py — постобработка fMP4-записей MediaRecorder (правка на месте).

Два фикса, оба перезаписывают значения на месте (размеры боксов и смещения не
меняются, файл побайтово той же длины):

1. Срез разогрева (trim). Если кодировщик запущен рано (rec.start в начале
   разогрева, кадры разогрева не подаются), MediaRecorder штампует первому
   сэмплу длительность, покрывающую весь разрыв от rec.start до первого
   закодированного кадра (~warmup секунд) — заморозка в начале видео.
   Фикс: duration первого сэмпла -> медиана остальных, плюс сдвиг tfdt-баз всех
   последующих фрагментов на убранные тики (иначе убранные тики превращаются в
   дыру на стыке фрагментов).

2. Ретайм на равномерную сетку (retime). MediaRecorder штампует времена кадров
   с джиттером (квант vsync) и затыками поставки (screencast-сталлы 200-600 мс).
   Все кадры получают равную длительность (total/N тиков, остаток — первым
   кадрам), tfdt-базы пересчитываются кумулятивно. Сумма длительностей сохраняется.

Порядок важен: сначала trim (убирает разогрев из суммы тиков), потом retime.

Использование:
  модуль:  from mp4fix import fix_mp4; fix_mp4(path)
  CLI:     python mp4fix.py <файл.mp4> [--no-retime] [factor]
"""
import struct
import sys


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
    каждого сэмпла или None], default_dur)."""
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
        if flags & 0x100: off = q; q += 4   # sample-duration
        if flags & 0x200: q += 4            # sample-size
        if flags & 0x400: q += 4            # sample-flags
        if flags & 0x800: q += 4            # composition-time-offset
        offs.append(off)
    return flags, count, offs, default_dur


def _timescale(buf):
    for s, e in find_boxes(buf, 0, len(buf), b"mdhd"):
        ver = buf[s+8]
        return struct.unpack(">I", buf[s+28:s+32] if ver == 1 else buf[s+20:s+24])[0]
    return None


def _parse_frags(buf):
    """Разбирает fMP4 в (timescale, [{"tfdt": off, "base_w": 4|8, "offs": [dur_off]}])."""
    ts = _timescale(buf)
    if not ts:
        raise ValueError("mdhd/timescale не найдены")
    tfdts = find_boxes(buf, 0, len(buf), b"tfdt")
    truns = find_boxes(buf, 0, len(buf), b"trun")
    if len(tfdts) != len(truns):
        raise ValueError(f"tfdt={len(tfdts)} trun={len(truns)}")
    frags = []
    for (fp, fe), (tp, te) in zip(tfdts, truns):
        ver = buf[fp+8]
        flags, count, offs, def_dur = parse_trun(buf, tp)
        for off in offs:
            if off is None:
                raise ValueError("сэмпл без явной длительности (default-режим)")
        frags.append({"tfdt": fp, "base_w": 8 if ver == 1 else 4, "offs": offs})
    return ts, frags


def _tfdt_base(buf, fp):
    ver = buf[fp+8]
    if ver == 1:
        return struct.unpack(">Q", buf[fp+12:fp+20])[0]
    return struct.unpack(">I", buf[fp+12:fp+16])[0]


def _set_tfdt(buf, fp, base, width):
    if width == 8:
        buf[fp+12:fp+20] = struct.pack(">Q", base)
    else:
        buf[fp+12:fp+16] = struct.pack(">I", base)


def _trim_warmup(buf, ts, frags, factor):
    """Срез аномальной длительности первого сэмпла + сдвиг tfdt-баз.

    Возвращает (изменено: bool, сообщение: str). Файл не пишет — только правит buf.
    """
    offs = [o for f in frags for o in f["offs"]]
    n = len(offs)
    if n < 3:
        return False, "слишком мало кадров"
    durs = [struct.unpack(">I", buf[o:o+4])[0] for o in offs]
    first = durs[0]
    rest = sorted(durs[1:])
    median = rest[len(rest)//2]
    if first <= factor * median:
        return False, (f"первый кадр не аномален: {first} тиков <= "
                       f"{factor:g}x медианы {median} ({median/ts*1000:.1f} мс)")
    excess = first - median
    # 1) режем duration первого сэмпла
    buf[offs[0]:offs[0]+4] = struct.pack(">I", median)
    # 2) сдвигаем tfdt-базы всех фрагментов после первого на -excess: первый
    # сэмпл лежит в первом фрагменте, все последующие стартуют после него.
    for f in frags[1:]:
        _set_tfdt(buf, f["tfdt"], _tfdt_base(buf, f["tfdt"]) - excess, f["base_w"])
    return True, (f"duration кадра 0 {first} -> {median} тиков "
                  f"(убрано {excess} тиков = {excess/ts*1000:.1f} мс)")


def _retime(buf, ts, frags):
    """Переразметка на равномерную сетку (total/N тиков на кадр). Возвращает сообщение."""
    offs = [o for f in frags for o in f["offs"]]
    total = sum(struct.unpack(">I", buf[o:o+4])[0] for o in offs)
    n = len(offs)
    if n == 0:
        return "кадров нет"
    d, r = divmod(total, n)
    cum = 0
    for f in frags:
        # tfdt base = presentation-время первого кадра фрагмента
        _set_tfdt(buf, f["tfdt"], cum*d + min(cum, r), f["base_w"])
        for j, off in enumerate(f["offs"]):
            buf[off:off+4] = struct.pack(">I", d + (1 if cum + j < r else 0))
        cum += len(f["offs"])
    return (f"равномерная длительность {d} тиков ({d/ts*1000:.3f} мс), "
            f"+1 тик у первых {r} кадров")


def fix_mp4(path, factor=3.0, do_retime=True, log=None):
    """Постобработка записанного fMP4: срез разогрева + равномерная сетка.

    Файл правится на месте. Возвращает (trimmed: bool, сообщение: str).
    """
    def _log(m):
        if log:
            log(m)
    buf = bytearray(open(path, "rb").read())
    try:
        ts, frags = _parse_frags(buf)
    except ValueError as e:
        return False, f"ошибка разбора: {e}"
    msgs = []
    trimmed, msg = _trim_warmup(buf, ts, frags, factor)
    msgs.append(("trim: " if trimmed else "trim без изменений — ") + msg)
    if do_retime:
        msgs.append("retime: " + _retime(buf, ts, frags))
    open(path, "wb").write(buf)
    full = "; ".join(msgs)
    _log(full)
    return trimmed, full


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    do_retime = "--no-retime" not in sys.argv
    if not args:
        print("использование: mp4fix.py <файл.mp4> [--no-retime] [factor]")
        sys.exit(1)
    factor = float(args[1]) if len(args) > 1 else 3.0
    fix_mp4(args[0], factor, do_retime, log=print)
