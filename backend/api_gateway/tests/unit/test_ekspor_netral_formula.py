"""Injeksi formula di ekspor bersama (persediaan, Kas&Bank, kasbon) + CSV rekonsiliasi: sel TEKS dinetralkan; angka (termasuk negatif) tak berubah."""
import csv
import io
from datetime import date
from decimal import Decimal as D

import pytest
from openpyxl import load_workbook

from app.services import ekspor_kasbank as EK
from app.services import kasbank_rekon_laporan as KRL
from app.services.ekspor_laporan_persediaan import A, bangun_csv, bangun_xlsx, netral

JAHAT = ["=HYPERLINK(\"x\")", "+cmd|' /C calc'!A0", "-2+3", "@SUM(A1)", "\t=1", "\r=1"]
ANGKA_TEKS = ["-5.000", "-Rp 1.250,50", "Rp -7", "+62", "-", "-12,5 %"]


@pytest.mark.parametrize("t", JAHAT)
def test_teks_jahat_diberi_kutip(t):
    assert netral(t) == "'" + t


@pytest.mark.parametrize("v", ANGKA_TEKS + ["Budi", "", None, -5000, D("-1.5"), -2.5, date(2026, 1, 1)])
def test_angka_dan_teks_biasa_apa_adanya(v):
    assert netral(v) == v and type(netral(v)) is type(v)


@pytest.mark.parametrize("jalan", ["csv", "xlsx"])
def test_pembangun_bersama_teks_dinetralkan_angka_negatif_tetap_angka(jalan):
    kolom, baris, bawah = ["Nama", "Jumlah", "Sisa"], [["=1+1", A("-Rp 5.000", -5000), D("-2.5")]], [["@x", "-1.000"]]
    if jalan == "csv":
        r = list(csv.reader(io.StringIO(bangun_csv(kolom, baris, bawah).decode("utf-8-sig"))))
        assert r[1] == ["'=1+1", "-5000", "-2.5"]
    else:
        ws = load_workbook(io.BytesIO(bangun_xlsx("t", kolom, baris, bawah))).active
        assert (ws["A2"].value, ws["A2"].data_type, ws["B2"].value, ws["C2"].value) == ("'=1+1", "s", -5000, -2.5)
        assert ws["A3"].value == "'@x" and ws["B3"].value == "-1.000"


def test_pemakai_kasbank_dan_kasbon_lewat_pembangun_yang_sama():
    from pathlib import Path
    app = Path(__file__).resolve().parents[2] / "app"
    assert EK.bangun_csv is bangun_csv and EK.bangun_xlsx is bangun_xlsx
    assert "respons_ekspor(" in (app / "routers" / "employee_advances.py").read_text()       # kasbon
    r = EK.respons_ekspor("csv", "t", "t", ["K"], [["=A1"]], [])
    assert "'=A1" in r.body.decode("utf-8-sig")


def test_csv_rekonsiliasi_dinetralkan_angka_negatif_tetap():
    lap = {"sisi": "jurnal", "baris": [{"tanggal": "2026-01-01", "keterangan": "=cmd", "referensi": "@r", "jumlah_text": "-5.000", "status": "cocok",
                                        "pasangan": {"tanggal": "2026-01-01", "keterangan": "+jahat"}}], "total_cocok_text": "-5.000", "total_belum_text": "0"}
    r = list(csv.reader(io.StringIO(KRL.csv_sisi(lap, "=Rek"))))
    assert r[0][1] == "'=Rek" and r[2] == ["2026-01-01", "'=cmd", "'@r", "-5.000", "cocok", "2026-01-01", "'+jahat"] and r[4] == ["Total cocok", "-5.000"]


def test_satu_penetral_dipakai_semua_penulis():
    from pathlib import Path
    from app.services import bulk, ekspor_barang as EB, gaji_transfer as GT
    app = Path(__file__).resolve().parents[2] / "app"
    for f in ("routers/tax_reports.py", "routers/consolidation.py", "routers/items.py", "services/ekspor_barang.py", "services/kasbank_rekon_laporan.py"):
        s = (app / f).read_text()
        assert "PenulisCsv(" in s and "csv.writer(" not in s, f
    assert bulk._sel("=1+1") == "'=1+1" and bulk._sel(D("-5")) == "-5" and bulk._sel("-5.000") == "-5.000"
    assert GT.aman(" @x ") == "'@x"


def test_ekspor_barang_csv_dan_xlsx():
    from app.services import ekspor_barang as EB
    baris = [["=jahat", -3.0, None, "@m"]]
    r = list(csv.reader(io.StringIO(EB.bangun_csv(baris).decode("utf-8-sig"))))
    assert r[1] == ["'=jahat", "-3", "", "'@m"]
    ws = load_workbook(io.BytesIO(EB.bangun_xlsx(baris, 1, 0))).active
    assert (ws["A2"].value, ws["B2"].value, ws["D2"].value) == ("'=jahat", -3, "'@m")
