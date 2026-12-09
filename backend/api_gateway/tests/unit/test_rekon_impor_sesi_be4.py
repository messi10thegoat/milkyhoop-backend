"""BE4 10 Des (#8 + #4/#5/#6 dari WORKSPACE): impor rekening koran SESI REKONSILIASI lewat RUTE asli dengan fixture berkas.
Fixture: bca_feb2026.csv (BCA, ekspor nyata teranonimkan), klikbca_okt2026.csv (KlikBCA nyata teranonimkan, golden-bankfeed-anon). TIDAK ADA .xlsx/.ofx rekening koran
NYATA di repo -> xlsx & ofx dirakit dari ISI baris BCA nyata di atas (isi nyata, pembungkus sintetis; jujur dicatat). Semua selisih terukur 10 Des (6) KINI DIPERBAIKI (GO MASTER); uji bernama sesuai perilaku benar."""
import asyncio
import io
import json
import os
import pathlib
import uuid
from datetime import date, datetime
from decimal import Decimal as D

import pytest
from fastapi import HTTPException

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app.routers import bank_reconciliation as BR

FIX = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "rekening_koran"
BCA = (FIX / "bca_feb2026.csv").read_bytes()
KLIK = (FIX / "klikbca_okt2026.csv").read_bytes()
CFG_BCA = dict(amount_column="Jumlah", balance_column="Saldo")


class Kon:
    def __init__(self):
        self.baris = []

    async def execute(self, sql, *a):
        if "INSERT INTO bank_statement_lines_v2" in sql:
            self.baris.append((a[3], a[4], D(str(a[6])), a[7]))     # tanggal, deskripsi, jumlah, jenis (urutan sama utk CSV/XLSX/OFX)

    async def fetchrow(self, sql, *a):
        if "COUNT(*)" in sql:
            return {"total": 0, "matched": 0, "unmatched": 0}
        return {"id": a[0] if a else uuid.uuid4(), "tenant_id": "t", "status": "in_progress", "account_id": uuid.uuid4(), "statement_date": date(2026, 11, 30),
                "statement_beginning_balance": 0, "statement_ending_balance": 0}

    async def fetch(self, sql, *a):
        return []

    async def fetchval(self, sql, *a):
        return 0

    def transaction(self):
        class T:
            async def __aenter__(s): return s
            async def __aexit__(s, *x): return False
        return T()


def impor(monkeypatch, nama, isi, config=None, **cfg):
    k = Kon()

    class P:
        def acquire(self):
            class C:
                async def __aenter__(s): return k
                async def __aexit__(s, *x): return False
            return C()

    async def gp(): return P()
    async def stat(*a, **kw): return None
    monkeypatch.setattr(BR, "get_pool", gp)
    monkeypatch.setattr(BR, "update_reconciliation_session_stats", stat)
    r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""})
    r.state.user = {"tenant_id": "t", "user_id": str(uuid.uuid4())}
    conf = config if config is not None else json.dumps({"format": "auto", "date_column": "Tanggal", "description_column": "Keterangan", "date_format": "DD/MM/YYYY", **cfg})
    h = asyncio.run(BR.import_statement(r, uuid.uuid4(), UploadFile(io.BytesIO(isi), filename=nama), conf))
    return h, k.baris


def kode(h):
    return sorted({(e.reason or "") for e in h.errors})


# ---------------------------------------------------------------- CSV BCA nyata
def test_csv_bca_nyata_arah_nominal_dan_kaki_saldo(monkeypatch):
    h, b = impor(monkeypatch, "bca.csv", BCA, **CFG_BCA)
    assert h.lines_imported == 13
    assert b[0][2:] == (D("5500000.00"), "debit") and b[1][2:] == (D("8750000.00"), "credit")        # negatif = debit, positif = kredit
    kredit = sum(x[2] for x in b if x[3] == "credit"); debit = sum(x[2] for x in b if x[3] == "debit")
    assert D("25000000") + kredit - debit == D("31048500")                                          # kaki: saldo awal + mutasi = saldo akhir berkas


def test_csv_bca_saldo_awal_bukan_galat_melainkan_penanda_saldo(monkeypatch):
    h, _ = impor(monkeypatch, "bca.csv", BCA, **CFG_BCA)
    assert h.errors_total == 0


def test_csv_tanpa_pemetaan_jumlah_422_jelas(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "bca.csv", BCA)
    assert e.value.status_code == 422 and "amount_column" in str(e.value.detail)


def test_xlsx_tanpa_pemetaan_jumlah_422_jelas(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.xlsx", _xlsx_bca("tanggal"))
    assert e.value.status_code == 422


# ---------------------------------------------------------------- CSV KlikBCA nyata di jalur SESI
def test_klikbca_di_jalur_sesi_terbaca(monkeypatch):
    h, b = impor(monkeypatch, "klik.csv", KLIK)          # tanpa pemetaan apa pun: pembaca Bank Feed mengenali sendiri
    assert h.lines_imported > 400 and h.errors_total == 0
    assert all(x[0] is not None and x[2] > 0 for x in b) and {x[3] for x in b} == {"debit", "credit"}
    assert b[0][2:] == (D("1636220.00"), "debit") and b[1][2:] == (D("1420000.00"), "credit")        # DB=keluar, CR=masuk, tanggal berapostrof terbaca


def test_klikbca_dengan_config_lama_tetap_terbaca(monkeypatch):
    h, _ = impor(monkeypatch, "klik.csv", KLIK, amount_column="Jumlah", balance_column="Saldo", skip_rows=4)
    assert h.lines_imported > 400


# ---------------------------------------------------------------- desimal id-ID (#6)
ID = b'Tanggal,Keterangan,Jumlah\n03/11/2026,A,"1500000,50"\n04/11/2026,B,"-2.500"\n'


def test_desimal_id_id_dengan_pemisah_eksplisit_benar(monkeypatch):
    _, b = impor(monkeypatch, "id.csv", ID, amount_column="Jumlah", decimal_separator=",")
    assert [x[2:] for x in b] == [(D("1500000.50"), "credit"), (D("2500.00"), "debit")]


def test_desimal_id_id_tanpa_pemisah_dideteksi(monkeypatch):
    _, b = impor(monkeypatch, "id.csv", ID, amount_column="Jumlah")
    assert [x[2] for x in b] == [D("1500000.50"), D("2500.00")]


# ---------------------------------------------------------------- XLSX (isi baris BCA nyata)
def _xlsx_bca(tanggal_sebagai):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Tanggal", "Keterangan", "Jumlah", "Saldo"])
    for t, ket, jml, saldo in [("03/02/2026", "TRSF DB SUPPLIER", -5500000, 19500000), ("05/02/2026", "TRSF CR BERKAH", 8750000, 28250000), ("12/02/2026", "BIAYA ADM", -15000, 28235000)]:
        d = datetime.strptime(t, "%d/%m/%Y")
        ws.append([d if tanggal_sebagai == "tanggal" else t, ket, jml, saldo])
    ws.append([None, None, None, None])                                                              # baris kosong
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()


def test_xlsx_sel_tanggal_asli_dan_negatif(monkeypatch):
    h, b = impor(monkeypatch, "k.xlsx", _xlsx_bca("tanggal"), **CFG_BCA)
    assert h.lines_imported == 3 and [x[2:] for x in b] == [(D("5500000.00"), "debit"), (D("8750000.00"), "credit"), (D("15000.00"), "debit")]
    assert b[0][0] == date(2026, 2, 3)


def test_xlsx_sel_tanggal_teks_id_id(monkeypatch):
    h, b = impor(monkeypatch, "k.xlsx", _xlsx_bca("teks"), **CFG_BCA)
    assert h.lines_imported == 3 and b[0][0] == date(2026, 2, 3)


def test_xlsx_dengan_format_csv_pesan_galat(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.xlsx", _xlsx_bca("teks"), format="csv", **CFG_BCA)
    assert e.value.status_code == 400                                                                # perilaku nyata: 400 'Failed to parse CSV' (EN); ekstensi menang? TIDAK — format eksplisit menang


# ---------------------------------------------------------------- OFX (isi baris BCA nyata)
OFX = """OFXHEADER:100
DATA:OFXSGML
VERSION:102
CHARSET:1252

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260203120000<TRNAMT>-5500000.00<FITID>A1<MEMO>TRSF E-BANKING DB PEMBAYARAN SUPPLIER
</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260205<TRNAMT>8750000.00<FITID>A2<NAME>DARI PT BERKAH
</STMTTRN>
<STMTTRN><TRNTYPE>OTHER<DTPOSTED>20260206<TRNAMT>0<FITID>A3<MEMO>NOL
</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>BUKANTGL<TRNAMT>-100<FITID>A4<MEMO>RUSAK
</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260212<TRNAMT>-15000.50<FITID>A5<MEMO>BIAYA
</STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
""".encode()


def test_ofx_sesi_baris_nol_galat_dan_negatif(monkeypatch):
    h, b = impor(monkeypatch, "k.ofx", OFX)
    assert h.lines_imported == 3 and [x[2:] for x in b] == [(D("5500000.00"), "debit"), (D("8750000.00"), "credit"), (D("15000.50"), "debit")]
    assert h.errors_total == 1 and kode(h) == ["unparseable_date"]                                   # tanggal rusak dilewati, berkas lanjut
    assert b[1][1] == "DARI PT BERKAH"                                                               # NAME dipakai bila MEMO kosong


def test_qfx_diperlakukan_sama_dengan_ofx(monkeypatch):
    h, _ = impor(monkeypatch, "k.qfx", OFX)
    assert h.lines_imported == 3


def test_ofx_tanpa_transaksi_400(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.ofx", b"<OFX><BANKMSGSRSV1></BANKMSGSRSV1></OFX>")
    assert e.value.status_code == 400


# ---------------------------------------------------------------- QIF + konfigurasi (#4)
QIF = b"!Type:Bank\nD03/11/2026\nT-1000.00\nPTes\n^\n"


def test_qif_ekstensi_ditolak_400_dengan_jalan_keluar(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.qif", QIF)
    assert e.value.status_code == 400 and "CSV, XLSX, atau OFX" in str(e.value.detail)


def test_qif_lewat_format_eksplisit_400(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.csv", QIF, format="qif")
    assert e.value.status_code == 400 and "qif" in str(e.value.detail).lower()


def test_config_bukan_json_400(monkeypatch):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.csv", BCA, config="{bukan")
    assert e.value.status_code == 400


@pytest.mark.parametrize("conf", ["[]", "null", "123"])
def test_config_bukan_objek_422(monkeypatch, conf):
    with pytest.raises(HTTPException) as e:
        impor(monkeypatch, "k.csv", BCA, config=conf)
    assert e.value.status_code == 422 and "objek JSON" in str(e.value.detail)


def test_config_wajib_di_tanda_tangan_rute():
    """Body_import_statement: `config` Form(...) WAJIB (tanpa default) -> FE yang tak mengirim config = 422 dari FastAPI, bukan default diam-diam."""
    import inspect
    p = inspect.signature(BR.import_statement).parameters
    assert p["config"].default.is_required() and p["file"].default.is_required()


# ---------------------------------------------------------------- deteksi pemisah (unit) + tanggal xlsx cadangan
def test_deteksi_pemisah_id_tegas_en_tegas_dan_ambigu():
    from app.services.angka_koran import deteksi_pemisah as dp
    assert dp(["1.500.000,50", "250000"]) == "," and dp(["-2.500"]) == "," and dp(["1500000,50"]) == ","
    assert dp(["1500000.50", "250000"]) is None and dp(["1,500,000.00"]) is None and dp(["1,500.00", "2.500"]) is None        # en-US tegas menang
    assert dp(["250000", "300"]) is None and dp([float("nan"), 12.5, None, ""]) is None                                         # tak ada petunjuk -> perilaku lama


def test_csv_en_US_tak_berubah_karena_deteksi(monkeypatch):
    isi = b"Tanggal,Keterangan,Jumlah\n03/11/2026,A,1500000.50\n04/11/2026,B,-2500.00\n"
    _, b = impor(monkeypatch, "en.csv", isi, amount_column="Jumlah")
    assert [x[2:] for x in b] == [(D("1500000.50"), "credit"), (D("2500.00"), "debit")]


def test_csv_id_id_debit_kredit_tanpa_pemisah(monkeypatch):
    isi = b'Tanggal,Keterangan,Debit,Kredit\n03/11/2026,K,"1.250,75",\n04/11/2026,M,,2.000.000\n'
    _, b = impor(monkeypatch, "dk.csv", isi, debit_column="Debit", credit_column="Kredit")
    assert [x[2:] for x in b] == [(D("1250.75"), "debit"), (D("2000000.00"), "credit")]


def test_xlsx_tanggal_teks_format_lain_dari_config(monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Tanggal", "Keterangan", "Jumlah"]); ws.append(["2026-02-03", "ISO", 1000]); ws.append(["13/02/2026", "DDMM", -50])
    buf = io.BytesIO(); wb.save(buf)
    h, b = impor(monkeypatch, "t.xlsx", buf.getvalue(), amount_column="Jumlah")
    assert [x[0] for x in b] == [date(2026, 2, 3), date(2026, 2, 13)]            # ISO jatuh ke cadangan dayfirst tanpa tertukar; 13/02 tak mungkin bulan-dulu


def test_xlsx_sel_jumlah_teks_id_id_tanpa_pemisah(monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Tanggal", "Keterangan", "Jumlah"]); ws.append(["03/02/2026", "TEKS", "1.500.000,50"]); ws.append(["04/02/2026", "TEKS2", "-2.500"]); ws.append(["05/02/2026", "ANGKA", 1000.5])
    buf = io.BytesIO(); wb.save(buf)
    _, b = impor(monkeypatch, "t.xlsx", buf.getvalue(), amount_column="Jumlah")
    assert [x[2:] for x in b] == [(D("1500000.50"), "credit"), (D("2500.00"), "debit"), (D("1000.50"), "credit")]
