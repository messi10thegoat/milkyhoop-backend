"""Angka rekening koran sesi rekonsiliasi menurut `decimal_separator` konfigurasi impor (4 Des 2026; ditemukan lewat fixture berkas nyata).

Dulu rute impor MENGABAIKAN decimal_separator yang dikirim FE: koma selalu dibuang ('1500000,50' -> 150000050, 100x) dan pandas membaca '1.500' sebagai
1,5 — diam-diam, sementara pratinjau FE (parseNum) menampilkan angka benar. Hanya berlaku bila decimal_separator == ','; selain itu perilaku lama."""
import re

_ID = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?$")       # 1.500.000,50 · 1.500 · 1500000,50 · 250000


def normalisasi(nilai, pemisah):
    """nilai sel -> teks angka mesin bila pemisah ',' dan bentuknya id-ID; selain itu `nilai` apa adanya (pembersihan lama menyusul)."""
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
