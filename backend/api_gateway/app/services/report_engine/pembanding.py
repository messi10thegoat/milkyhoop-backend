"""Laporan pembanding periode (Akuntansi AMAN (2), BE3 9 Des 2026; pola Accurate "bandingkan periode"): laporan PSAK periode kini vs
periode pembanding, SATU loader = GET /financial-statements (dua kali, angka == layar masing-masing). Baca saja; tanpa aturan uang baru.

bandingkan:
- bulan_lalu : kini = [1 bln as_of .. as_of], pembanding = rentang sama bulan sebelumnya (hari dipotong ke akhir bulan).
- tahun_lalu : kini = [period_start .. as_of] (bawaan 1 Jan = YTD), pembanding = tanggal sama minus 1 tahun.
Neraca memakai tanggal akhir masing-masing (posisi per tanggal).

Baris dipadankan per identitas: akun -> account_id (cadangan account_code); lainnya -> (jenis, kunci, urutan ke-n). Akun yang hanya ada di
pembanding disisipkan dengan nilai kini 0 sesudah baris terpadan sebelumnya (urutan pembanding), supaya selisih tak hilang."""
import calendar
from datetime import date
from decimal import Decimal
from typing import Optional

JENIS_BANDING = ("bulan_lalu", "tahun_lalu")
FLAG = "laporan_pembanding_v1"
NOL = Decimal("0.00")


def _geser(t: date, bulan: int) -> date:
    n = t.year * 12 + (t.month - 1) + bulan
    y, m = divmod(n, 12)
    m += 1
    return date(y, m, min(t.day, calendar.monthrange(y, m)[1]))


def rentang(bandingkan: str, as_of: str, period_start: Optional[str]):
    """-> ((mulai_kini, akhir_kini), (mulai_banding, akhir_banding)) sebagai str ISO."""
    akhir = date.fromisoformat(as_of[:10])
    if bandingkan == "bulan_lalu":
        mulai = akhir.replace(day=1)
        b_mulai, b_akhir = _geser(mulai, -1), _geser(akhir, -1)
        if akhir.day == calendar.monthrange(akhir.year, akhir.month)[1]:   # akhir bulan -> akhir bulan lalu penuh
            b_akhir = date(b_mulai.year, b_mulai.month, calendar.monthrange(b_mulai.year, b_mulai.month)[1])
    else:
        mulai = date.fromisoformat(period_start[:10]) if period_start else date(akhir.year, 1, 1)
        b_mulai, b_akhir = _geser(mulai, -12), _geser(akhir, -12)
    if mulai > akhir:
        raise ValueError("period_start sesudah as_of")
    return (mulai.isoformat(), akhir.isoformat()), (b_mulai.isoformat(), b_akhir.isoformat())


def _id(b: dict, hitung: dict):
    if b.get("jenis") == "akun":
        return ("akun", b.get("account_id") or b.get("account_code") or b.get("label"))
    k = (b.get("jenis"), b.get("kunci"))
    hitung[k] = hitung.get(k, 0) + 1
    return k + (hitung[k],)


def _d(x) -> Optional[Decimal]:
    return None if x is None else Decimal(str(x))


def gabung(kini: list, banding: list, fmt) -> list:
    """baris kini + nilai_pembanding/selisih/selisih_persen (+ _tampil lewat fmt). fmt(Decimal) -> str (SATU pemformat laporan)."""
    hk, hb = {}, {}
    id_kini = [_id(b, hk) for b in kini]
    peta_b = {}
    urut_b = []
    for b in banding:
        i = _id(b, hb)
        peta_b[i] = b
        urut_b.append(i)
    ada = set(id_kini)
    sisip = {}   # id kini terpadan sebelumnya -> [baris pembanding-saja]
    terakhir = None
    for i in urut_b:
        if i in ada:
            terakhir = i
        elif i[0] == "akun":
            sisip.setdefault(terakhir, []).append(peta_b[i])

    def satu(b, pb, hanya_banding=False):
        r = dict(b)
        if hanya_banding:
            r["nilai"], r["tanda"] = (None, 0) if b.get("nilai") is None else (str(NOL), 0)
            r["nilai_tampil"] = None if b.get("nilai") is None else fmt(NOL)
        nk, nb = _d(r.get("nilai")), _d(pb.get("nilai")) if pb else None
        if nk is None and nb is None:
            r.update(nilai_pembanding=None, nilai_pembanding_tampil=None, selisih=None, selisih_tampil=None, selisih_persen=None)
            return r
        nk, nb = nk if nk is not None else NOL, nb if nb is not None else NOL
        s = nk - nb
        r["nilai_pembanding"] = str(nb)
        r["nilai_pembanding_tampil"] = pb.get("nilai_tampil") if pb and pb.get("nilai_tampil") is not None else fmt(nb)
        r["selisih"] = str(s)
        r["selisih_tampil"] = fmt(s)
        r["selisih_persen"] = None if nb == 0 else str((s / abs(nb) * 100).quantize(Decimal("0.1")))
        return r

    out = [satu(b, None, True) for b in sisip.get(None, [])]
    for b, i in zip(kini, id_kini):
        out.append(satu(b, peta_b.get(i)))
        out.extend(satu(pb, pb, True) for pb in sisip.get(i, []))
    return out
