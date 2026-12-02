"""Ekspor Neraca Saldo xlsx/csv (antrean Akuntansi AMAN butir 1): berkas == layar (loader neraca_saldo), flag gelap, izin ekspor yang sudah ada."""
import io
import pathlib
import re

from app.services import ekspor_laporan_akuntansi as ELA
from app.services import ekspor_laporan_persediaan as ELP

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _ns():
    return {"accounts": [{"account_code": "1-10100", "account_name": "Kas", "debit_tampil": "1.500.000", "kredit_tampil": ""},
                         {"account_code": "3-10000", "account_name": "Modal", "debit_tampil": "", "kredit_tampil": "1.500.000"}],
            "total_debit_tampil": "1.500.000", "total_kredit_tampil": "1.500.000", "status_text": "Seimbang", "per_text": "Per 2 Desember 2026"}


def test_tabel_neraca_saldo_memakai_teks_layar():
    kolom, baris, bawah = ELA.tabel_neraca_saldo(_ns())
    assert kolom == ["Kode", "Akun", "Debit", "Kredit"]
    assert baris == [["1-10100", "Kas", "1.500.000", ""], ["3-10000", "Modal", "", "1.500.000"]]
    assert ["", "Total", "1.500.000", "1.500.000"] in bawah and ["Seimbang"] in bawah and ["Per 2 Desember 2026"] in bawah


def test_berkas_csv_dan_xlsx_terbangun():
    k, b, w = ELA.tabel_neraca_saldo(_ns())
    csv = ELP.bangun_csv(k, b, w).decode("utf-8")
    assert "Kode,Akun,Debit,Kredit" in csv and "1-10100,Kas,1.500.000," in csv
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(ELP.bangun_xlsx("neraca-saldo", k, b, w))).active
    assert ws.title == "neraca-saldo" and ws["B2"].value == "Kas"


def test_rute_flag_gelap_loader_sama_dan_izin_ekspor_ada():
    r = (APP / "routers" / "reports.py").read_text()
    i = r.index('@router.get("/trial-balance/export")')
    blok = r[i:r.index("@router.get", i + 10)]
    assert "ELA.FLAG" in blok and "FITUR_BELUM_AKTIF" in blok
    assert "NS.neraca_saldo(conn, tid, as_of or hari, presisi)" in blok and '_ekspor_laporan(request, format, "neraca-saldo", muat)' in blok
    assert ELA.FLAG == "ekspor_laporan_akuntansi_v1"
    pm = (APP / "middleware" / "permission_middleware.py").read_text()
    assert '(r"^/api/reports/.*/export$", ["GET", "POST"], "reports", "E")' in pm
    assert re.match(r"^/api/reports/.*/export$", "/api/reports/trial-balance/export")
