"""Format berkas rekening koran yang didukung impor sesi rekonsiliasi (4 Des 2026; diag-bankfeed-parser-r1 butir 2).

Dulu ekstensi tak dikenal DIJATUHKAN jadi 'csv' (tool_executor) / dibaca apa adanya: .xls (biner) -> pandas butuh xlrd (TAK ADA di image prod) -> ImportError -> 500;
.pdf dibaca sebagai CSV -> UnicodeDecodeError -> 500. Kini ditolak 400 dengan kalimat yang memberi jalan keluar. Satu fungsi dipakai rute impor DAN pemanggil agen."""
import os

DIDUKUNG = (".csv", ".txt", ".xlsx", ".ofx")
PESAN_KHUSUS = {
    ".xls": "Format Excel lama (.xls) belum didukung. Simpan berkas sebagai .xlsx atau CSV lalu unggah lagi.",
    ".pdf": "Impor dari PDF belum didukung di jalur ini. Unduh mutasi dalam format CSV, XLSX, atau OFX dari bank Anda.",
    ".qif": "Format QIF belum didukung. Gunakan CSV, XLSX, atau OFX.",
    ".qfx": "Format QFX belum didukung. Gunakan berkas OFX, CSV, atau XLSX.",
}


def ditolak(nama_berkas) -> str | None:
    """Teks galat bila ekstensi berkas tak didukung; None bila boleh (termasuk tanpa ekstensi/tanpa nama: perilaku lama)."""
    ext = os.path.splitext(str(nama_berkas or "").strip().lower())[1]
    if not ext or ext in DIDUKUNG:
        return None
    return PESAN_KHUSUS.get(ext, f"Format berkas '{ext}' belum didukung. Gunakan CSV, XLSX, atau OFX.")
