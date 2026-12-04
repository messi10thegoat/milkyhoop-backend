"""4 Des 2026 (diag-bankfeed-parser-r1 butir 2): ekstensi rekening koran tak didukung = 400 ramah di rute impor sesi DAN galat FORMAT_TAK_DIDUKUNG di pemanggil agen
(dulu: dijatuhkan jadi 'csv' / .xls butuh xlrd yang TAK ADA di image prod -> 500)."""
import os
import pathlib

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.services import rekon_format_berkas as FB

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def test_didukung_lolos_termasuk_huruf_besar_dan_tanpa_ekstensi():
    for n in ("mutasi.csv", "MUTASI.CSV", "a.xlsx", "x.ofx", "catatan.txt", "tanpa-ekstensi", "", None, "  b.Csv  "):
        assert FB.ditolak(n) is None, n


def test_ditolak_dengan_jalan_keluar():
    assert "xlsx" in FB.ditolak("lama.xls") and ".xls" in FB.ditolak("lama.xls")
    assert "PDF" in FB.ditolak("estatement.pdf") and "CSV" in FB.ditolak("estatement.pdf")
    for n, k in (("a.qif", "QIF"), ("a.qfx", "QFX"), ("a.zip", ".zip"), ("a.docx", ".docx"), ("tar.gz", ".gz")):
        assert k in FB.ditolak(n), n


def test_rute_impor_menolak_sebelum_pekerjaan_db():
    src = (APP / "routers" / "bank_reconciliation.py").read_text()
    awal = src.index("async def import_statement") if "async def import_statement" in src else src.index("filename = file.filename.lower()")
    potong = src[awal:]
    i_cek = potong.index("_fb.ditolak(filename)")
    i_db = potong.index("pool.acquire()", potong.index("filename = file.filename.lower()"))
    assert i_cek < i_db, "cek format harus SEBELUM kerja DB"
    assert "if _tolak_fmt:\n            raise HTTPException(status_code=400, detail=_tolak_fmt)" in potong[i_cek:i_cek + 220]


def test_pemanggil_agen_tak_lagi_jatuh_ke_csv_untuk_ekstensi_tak_dikenal():
    src = (APP / "services" / "unified_agent" / "tool_executor.py").read_text()
    i = src.index("_fmt_ditolak(nama_berkas)")
    blok = src[i - 200:i + 900]
    assert 'return _error("FORMAT_TAK_DIDUKUNG", _pesan_fmt)' in blok
    assert '".xls": "xlsx"' not in blok, ".xls tak boleh dipetakan ke xlsx (xlrd tak ada)"
