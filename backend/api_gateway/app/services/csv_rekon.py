"""B0f (BE5, 10 Des): pemeriksaan BENTUK berkas CSV impor rekonsiliasi SEBELUM pandas — murni, tanpa DB.
Dulu: titik-koma tak dikenali (1 kolom), baris lebih pendek dari judul -> sel kosong -> Jumlah NaN -> 0 -> dianggap penanda saldo (baris transaksi HILANG diam),
baris lebih panjang menggeser kolom (pandas memakai kolom pertama sebagai indeks). Kini: pemisah dideteksi, baris pendek dilaporkan per baris, baris panjang ditolak."""
import csv
import io
from typing import Optional

PEMISAH = (";", ",", "\t")


def baca_teks(isi: bytes) -> str:
    for sandi in ("utf-8-sig", "latin-1"):
        try:
            return isi.decode(sandi)
        except UnicodeDecodeError:
            continue
    return isi.decode("latin-1", errors="replace")


def _di_luar_kutip(baris: str, ch: str) -> int:
    n, dalam = 0, False
    for c in baris:
        if c == '"':
            dalam = not dalam
        elif c == ch and not dalam:
            n += 1
    return n


def deteksi_pemisah(teks: str, skip_rows: int = 0) -> str:
    """Pemisah kolom dari baris judul (baris tak kosong pertama sesudah skip_rows): yang paling sering muncul DI LUAR kutip; seri/kosong -> ','."""
    garis = teks.splitlines()[skip_rows:]
    judul = next((g for g in garis if g.strip()), "")
    hitung = {p: _di_luar_kutip(judul, p) for p in PEMISAH}
    terbaik = max(PEMISAH, key=lambda p: (hitung[p], p == ","))
    return terbaik if hitung[terbaik] > 0 else ","


def periksa_bentuk(teks: str, pemisah: str, skip_rows: int, kolom_wajib: list) -> Optional[dict]:
    """-> {judul, pendek: {indeks_baris_data(0-based): kolom_hilang}, panjang: [(indeks, n_kolom)]} atau None bila skip_rows bukan bilangan bulat / berkas tak terbaca sebagai csv.
    Baris data = rekaman csv tak kosong sesudah judul (kosong penuh dilewati pandas juga). 'pendek' HANYA bila kolom WAJIB (tanggal/jumlah/debit/kredit) tak ada."""
    if not isinstance(skip_rows, int) or isinstance(skip_rows, bool):
        return None
    garis = teks.splitlines(keepends=True)[skip_rows:]
    try:
        rek = [r for r in csv.reader(io.StringIO("".join(garis)), delimiter=pemisah) if r]
    except (csv.Error, ValueError):   # berkas biner/rusak (mis. xlsx berlabel csv): serahkan ke pandas -> galat 400 lama, BUKAN 500
        return None
    if not rek:
        return {"judul": [], "pendek": {}, "panjang": []}
    judul = [c.strip() for c in rek[0]]
    wajib = [judul.index(k) for k in kolom_wajib if k in judul]
    pendek, panjang = {}, []
    for i, r in enumerate(rek[1:]):
        if len(r) > len(judul) and any(c.strip() for c in r[len(judul):]):
            panjang.append((i, len(r)))
        hilang = [judul[j] for j in wajib if j >= len(r)]
        if hilang:
            pendek[i] = hilang
    return {"judul": judul, "pendek": pendek, "panjang": panjang}
