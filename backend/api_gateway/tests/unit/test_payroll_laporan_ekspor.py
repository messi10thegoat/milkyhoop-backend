"""Ekspor rekap tahunan + pembayaran gaji: angka mesin, izin = laporannya, flag dulu, data lewat handler yang sama."""
import inspect

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import payroll_config as R
from app.services import payroll_laporan_ekspor as LE
from app.services import payroll_laporan_tahunan as LT
from app.services.ekspor_laporan_persediaan import bangun_csv


def test_tabel_rekap_dan_pembayaran():
    d = LT.susun_rekap([{"employee_id": "e", "name": "=Ani", "employee_code": "K1", "jumlah_run": 2, "pendapatan": 3000000, "potongan": 100000, "pph21": 0,
                         "bpjs_karyawan": 100000, "bpjs_perusahaan": 5, "pph21_perusahaan": 0}], 2026)
    isi = bangun_csv(*LE.tabel_rekap(d)).decode("utf-8-sig").splitlines()
    assert isi[1] == "'=Ani,K1,2,3000000,100000,0,100000,5,0,2900000"
    k, b, bawah = LE.tabel_pembayaran([{"payment_date": "2026-01-31", "payment_type": "salary", "payroll_number": "P1", "period_start": "2026-01-01",
                                        "period_end": "2026-01-31", "bank_nama": "BCA", "amount": 10, "amount_text": "10", "reference_number": None, "notes": None}], "10")
    assert b[0][1] == "Gaji" and bawah[1][-1] == "10"


def test_izin_flag_dan_handler_sama():
    for nama in ("rekap-tahunan", "pembayaran-gaji"):
        assert izin_untuk_jalur(f"/api/payroll-config/reports/{nama}/export", "GET") == ("payroll", "R")
    for f, sumber in ((R.rekap_tahunan_export, "await rekap_tahunan("), (R.pembayaran_gaji_export, "await pembayaran_gaji(")):
        s = inspect.getsource(f)
        assert s.index("_wajib_ekspor_laporan(") < s.index(sumber)
