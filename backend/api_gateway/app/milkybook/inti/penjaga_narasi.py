"""Penjaga narasi (MB2-G, GO MASTER 10 Des 2026): narasi agen SESUDAH kartu Tinjau tampil dipangkas ke ≤ MAKS kalimat.

Dasar ukur (mbuji.sh latensi, kaos, 11 nota): aturan prompt "MAKS 3 kalimat" ada (putaran.ATURAN_SISTEM) tetapi tak ditaati —
median 6 kalimat, maks 12, >3 di 10/11 kasus. Prompt tak menjamin; pagar ini DETERMINISTIK di server.

Yang disentuh HANYA teks naratif giliran itu. Kartu, angka kartu, dan peristiwa lain tak tersentuh. Dilewati (teks utuh) bila:
tak ada kartu di giliran, teks bertanya ('?' — agen meminta jawaban; jangan buang pertanyaannya), memuat tabel markdown, atau
sudah ≤ MAKS kalimat.
"""
from __future__ import annotations

import re
from typing import List, Tuple

MAKS = 3
# Singkatan umum yang diakhiri titik tetapi BUKAN akhir kalimat (No. OH031, Tgl. 3, Jl. Uji, PT. X, 5 kg. dst).
_SINGKATAN = {"no", "tgl", "jl", "pt", "cv", "ud", "dr", "hj", "dll", "dst", "dsb", "yth", "sdr", "sdri", "rp", "kg", "ibu", "bpk",
              "ny", "tn", "st", "gg", "rt", "rw", "kec", "kel", "kab", "prof", "ir", "drs", "mis", "dgn", "yg", "spt", "tsb", "ket"}
_PISAH = re.compile(r"(?<=[.!?])(\s+)")


def _akhir_singkatan(s: str) -> bool:
    """Kata terakhir (berdiri sendiri, bukan menempel pada angka: '24s.' = akhir kalimat) adalah singkatan atau inisial satu huruf."""
    m = re.search(r"(?:^|\s)([A-Za-z]+)\.$", s.strip())
    return bool(m) and (m.group(1).lower() in _SINGKATAN or len(m.group(1)) == 1)


def pecah(teks: str) -> List[Tuple[str, str]]:
    """-> [(kalimat, pemisah_sesudahnya)]; pemisah terakhir = ''. Titik dalam angka (1.103.747) & singkatan tak memecah."""
    bagian = _PISAH.split(teks.strip())
    kal: List[Tuple[str, str]] = []
    i = 0
    while i < len(bagian):
        s = bagian[i]
        sep = bagian[i + 1] if i + 1 < len(bagian) else ""
        while sep and i + 2 < len(bagian) and _akhir_singkatan(s):
            s, sep, i = s + sep + bagian[i + 2], (bagian[i + 3] if i + 3 < len(bagian) else ""), i + 2
        kal.append((s, sep))
        i += 2
    return kal


def hitung(teks: str) -> int:
    return len(pecah(teks)) if teks and teks.strip() else 0


# Kalimat yang memuat peringatan/selisih TIDAK boleh terbuang oleh pemangkasan (eval kacau K11 'total salah hitung': kalimat selisih ada di ekor).
_PENTING = re.compile(r"selisih|berbeda|tidak\s+(?:sama|cocok|sesuai)|peringatan|perlu\s+(?:dicek|diperiksa)|duplikat|ganda|ragu|keliru|salah", re.I)


def pangkas(teks: str, maks: int = MAKS) -> Tuple[str, bool]:
    """-> (teks_baru, dipangkas). Pertahankan kalimat pertama (status kartu), lalu kalimat PENTING (peringatan/selisih), lalu isi sisa
    dari kalimat paling awal; urutan asli dijaga, pemisah asli dipakai."""
    if not teks or not teks.strip() or "?" in teks:
        return teks, False
    if re.search(r"^\s*\|.*\|\s*$", teks, re.M):   # tabel markdown: struktur, bukan narasi
        return teks, False
    kal = pecah(teks)
    if len(kal) <= maks:
        return teks, False
    pilih = [0]
    pilih += [i for i in range(1, len(kal)) if _PENTING.search(kal[i][0])][:maks - 1]
    pilih += [i for i in range(1, len(kal)) if i not in pilih][:maks - len(pilih)]
    pilih = sorted(pilih[:maks])
    bagian = [kal[i][0] + (kal[i][1] if j < len(pilih) - 1 else "") for j, i in enumerate(pilih)]
    # pemisah antar kalimat terpilih: pakai pemisah sesudah kalimat itu (spasi/baris baru asli)
    return "".join(bagian), True
