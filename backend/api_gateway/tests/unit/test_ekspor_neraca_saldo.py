"""Ekspor Neraca Saldo xlsx/csv (antrean Akuntansi AMAN butir 1): berkas == layar (loader neraca_saldo), flag gelap, izin ekspor yang sudah ada."""
import io
import pathlib
import re

from app.services import ekspor_laporan_akuntansi as ELA
from app.services import ekspor_laporan_persediaan as ELP

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _ns():
    return {"accounts": [{"account_code": "1-10100", "account_name": "Kas", "debit_tampil": "1.500.000", "kredit_tampil": "", "debit_saldo": 1500000, "kredit_saldo": 0},
                         {"account_code": "3-10000", "account_name": "Modal", "debit_tampil": "", "kredit_tampil": "1.500.000", "debit_saldo": 0, "kredit_saldo": 1500000}],
            "total_debit_tampil": "1.500.000", "total_kredit_tampil": "1.500.000", "status_text": "Seimbang", "per_text": "Per 2 Desember 2026"}


def test_tabel_neraca_saldo_memakai_teks_layar():
    kolom, baris, bawah = ELA.tabel_neraca_saldo(_ns())
    assert kolom == ["Kode", "Akun", "Debit", "Kredit"]
    assert baris == [["1-10100", "Kas", "1.500.000", ""], ["3-10000", "Modal", "", "1.500.000"]]
    assert ["", "Total", "1.500.000", "1.500.000"] in bawah and ["Seimbang"] in bawah and ["Per 2 Desember 2026"] in bawah


def test_berkas_csv_dan_xlsx_terbangun():
    k, b, w = ELA.tabel_neraca_saldo(_ns())
    csv = ELP.bangun_csv(k, b, w).decode("utf-8")
    assert "Kode,Akun,Debit,Kredit" in csv and "1-10100,Kas,1500000,\r\n" in csv and "3-10000,Modal,,1500000" in csv   # angka mesin, nol tampil kosong
    assert "Seimbang" not in csv and "Total" not in csv                                 # CSV = tabel murni
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(ELP.bangun_xlsx("neraca-saldo", k, b, w))).active
    assert ws.title == "neraca-saldo" and ws["B2"].value == "Kas" and ws["C2"].value == 1500000 and ws["D2"].value is None
    assert any(c.value == "Seimbang" for r in ws.iter_rows() for c in r)                 # ringkasan tetap di xlsx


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


def test_tabel_psak_angka_dan_indentasi_dari_baris_layar():
    lap = {"judul": "LAPORAN LABA RUGI", "periode_text": "1 Jan – 2 Des 2026", "basis_text": "Basis akrual", "satuan_text": "(Disajikan dalam Rupiah)",
           "baris": [{"jenis": "judul", "label": "Pendapatan", "nilai": None, "nilai_tampil": None, "kedalaman": 0},
                     {"jenis": "akun", "label": "Penjualan", "account_code": "4-10000", "nilai": 1965000.0, "nilai_tampil": "1.965.000", "kedalaman": 1},
                     {"jenis": "hasil", "label": "Laba bersih", "nilai": -250000.5, "nilai_tampil": "(250.001)", "kedalaman": 0}]}
    kolom, baris, bawah = ELA.tabel_psak(lap)
    assert kolom == ["Kode", "Uraian", "Nilai"]
    assert baris == [["", "Pendapatan", ""], ["4-10000", "    Penjualan", "1.965.000"], ["", "Laba bersih", "(250.001)"]]
    assert ["LAPORAN LABA RUGI"] in bawah and ["Basis akrual"] in bawah


def test_rute_psak_ekspor_loader_sama_flag_dan_izin_sama_dgn_ekspor_lama():
    from app.middleware.permission_middleware import izin_untuk_jalur
    r = (APP / "routers" / "psak_reports.py").read_text()
    i = r.index('@router.get("/financial-statements/export")')
    blok = r[i:r.index("@router.get", i + 10)]
    assert "await get_financial_statements(request, as_of=as_of, period_start=period_start, basis=basis)" in blok
    assert "ELA.FLAG" in blok and "FITUR_BELUM_AKTIF" in blok
    assert set(ELA.JENIS_PSAK) == {"laba_rugi", "neraca", "arus_kas"}
    lama = izin_untuk_jalur("/api/reports/inventory-valuation/export", "GET")
    assert lama is not None
    for baru in ("/api/reports/trial-balance/export", "/api/reports/psak/financial-statements/export"):
        assert izin_untuk_jalur(baru, "GET") == lama   # peta izin SAMA persis dgn ekspor yang sudah ada (tanpa ubah peta)


def test_tabel_jurnal_angka_header_dan_total():
    from datetime import date
    from decimal import Decimal
    items = [{"entry_date": date(2026, 12, 2), "journal_number": "JU-2612-0001", "description": "Setoran modal", "source_type": "manual",
              "total_debit": Decimal("1500000.00"), "total_credit": Decimal("1500000.00"), "status": "posted"}]
    kolom, baris, bawah = ELA.tabel_jurnal(items, Decimal("1500000.00"), Decimal("1500000.00"), 0)
    assert kolom == ["Tanggal", "Nomor", "Keterangan", "Sumber", "Debit", "Kredit", "Status"]
    assert baris == [["2 Des 2026", "JU-2612-0001", "Setoran modal", "manual", "1.500.000", "1.500.000", "posted"]]
    assert ["", "", "Total", "", "1.500.000", "1.500.000"] in bawah


def test_izin_ekspor_jurnal_salinan_persis_dan_regex_sempit():
    from app.middleware.permission_middleware import izin_untuk_jalur
    assert izin_untuk_jalur("/api/journals/export", "GET") == izin_untuk_jalur("/api/journals", "GET") == ("journal", "R")
    pm = (APP / "middleware" / "permission_middleware.py").read_text()
    assert '(r"^/api/journals/export$", ["GET"], "journal", "R")' in pm
    import re
    assert not re.match(r"^/api/journals/export$", "/api/journals/export/x") and not re.match(r"^/api/journals/export$", "/api/journals/exporter")


def test_rute_ekspor_jurnal_sebelum_detail_dan_loader_sama():
    r = (APP / "routers" / "journals.py").read_text()
    assert r.index('@router.get("/export")') < r.index('@router.get("/{journal_id}"')   # tak tertangkap sbg journal_id
    i = r.index('@router.get("/export")')
    blok = r[i:r.index("@router.get", i + 10)]
    assert "await list_journals(request, page=1, limit=100, **f)" in blok and "with_totals=True" in blok
    assert "ELA.FLAG" in blok and "FITUR_BELUM_AKTIF" in blok
