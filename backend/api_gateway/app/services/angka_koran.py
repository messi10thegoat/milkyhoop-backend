"""Angka rekening koran sesi rekonsiliasi menurut `decimal_separator` konfigurasi impor (4 Des 2026; ditemukan lewat fixture berkas nyata).

Dulu rute impor MENGABAIKAN decimal_separator yang dikirim FE: koma selalu dibuang ('1500000,50' -> 150000050, 100x) dan pandas membaca '1.500' sebagai
1,5 — diam-diam, sementara pratinjau FE (parseNum) menampilkan angka benar. Hanya berlaku bila decimal_separator == ','; selain itu perilaku lama."""
import re
from typing import Optional

_ID = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?$")       # 1.500.000,50 · 1.500 · 1500000,50 · 250000


_KURUNG = re.compile(r"^\(\s*([^()]+?)\s*\)$")


def normalisasi(nilai, pemisah):
    """nilai sel -> teks angka mesin bila pemisah ',' dan bentuknya id-ID; selain itu `nilai` apa adanya (pembersihan lama menyusul).
    B0f: '(500.000)' = NEGATIF (akuntansi; paritas Accurate/Excel) untuk SEMUA pemisah."""
    if isinstance(nilai, str):
        k = _KURUNG.match(nilai.strip())
        if k:
            nilai = "-" + k.group(1).lstrip("+-").strip()
    if pemisah != "," or not isinstance(nilai, str):
        return nilai
    t = re.sub(r"\s", "", nilai)
    if _ID.match(t):
        return t.replace(".", "").replace(",", ".")
    return nilai                                                  # mis. 1500000.50 / 1,500,000.00: jalur lama; teks rusak -> galat baris


def dtype_teks(pemisah, *kolom):
    """dtype untuk pandas.read_csv: kolom angka dibaca sebagai TEKS (pemisah ','), supaya '1.500' tak menjadi 1.5 sebelum dinormalkan."""
    if pemisah != ",":
        return None
    return {k: str for k in kolom if k} or None


def dtype_asli(pemisah, *kolom):
    """dtype untuk pandas.read_excel: pertahankan tipe sel asli (angka tetap angka, TEKS tetap teks) -- tanpa ini pandas mengubah teks '-1.500' menjadi -1.5."""
    if pemisah != ",":
        return None
    return {k: object for k in kolom if k} or None


_EN_TANDA = re.compile(r"\.\d{1,2}$|^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")          # 1500000.50 · 1,500,000.00 · 1,500,000 (bentuk en-US yang tegas)
_ID_TANDA = re.compile(r",\d{1,2}$|^[+-]?\d{1,3}(\.\d{3})+(,\d+)?$")           # 1500000,50 · 1.500.000,50 · 1.500 · -2.500 (bentuk id-ID yang tegas)


def deteksi_pemisah(nilai) -> Optional[str]:
    """decimal_separator TIDAK dikirim: tentukan dari ISI sel teks kolom angka. ',' bila ada bentuk id-ID tegas dan TIDAK ada bentuk en-US tegas; selain itu None
    (perilaku lama). 10 Des: dulu tanpa pemisah '1500000,50' -> 150.000.050 dan '-2.500' -> 2,5 diam-diam. Titik+3 digit tanpa koma ('2.500') = ribuan id-ID."""
    id_, en = 0, 0
    for v in nilai:
        if not isinstance(v, str):
            continue
        t = re.sub(r"\s", "", v)
        if not t:
            continue
        if _EN_TANDA.search(t):
            en += 1
        elif _ID_TANDA.search(t):
            id_ += 1
    return "," if id_ and not en else None
