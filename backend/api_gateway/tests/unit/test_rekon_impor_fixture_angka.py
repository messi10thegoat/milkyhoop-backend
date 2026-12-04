"""4 Des 2026: fixture BERKAS NYATA impor rekening koran sesi (CSV/XLSX) lewat RUTE asli. Menemukan: decimal_separator ',' diabaikan
('1500000,50' -> 150000050; '1.500' -> 1,5; '-250.000' -> 250) sementara pratinjau FE benar. Koneksi tiruan hanya menangkap INSERT baris."""
import asyncio
import io
import json
import os
import pathlib
import uuid
from datetime import date, datetime
from decimal import Decimal as D

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app.routers import bank_reconciliation as BR
from app.services import angka_koran as AK

FIX = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "rekening_koran"


class Kon:
    def __init__(self):
        self.baris = []

    async def execute(self, sql, *a):
        if "INSERT INTO bank_statement_lines_v2" in sql:
            self.baris.append((a[3], a[4], a[6], a[7], a[8]))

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


def impor(monkeypatch, nama, isi, **cfg):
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
    conf = {"format": "auto", "date_column": "Tanggal", "description_column": "Keterangan", "date_format": "DD/MM/YYYY", **cfg}
    h = asyncio.run(BR.import_statement(r, uuid.uuid4(), UploadFile(io.BytesIO(isi), filename=nama), json.dumps(conf)))
    return h, [(t, d, D(a), j, None if s is None else D(s)) for t, d, a, j, s in k.baris]


def test_csv_id_ID_dibaca_menurut_pemisah_desimal(monkeypatch):
    h, b = impor(monkeypatch, "id.csv", (FIX / "id_ID.csv").read_bytes(), amount_column="Jumlah", balance_column="Saldo", reference_column="Ref", decimal_separator=",")
    assert [(d, a, j) for _, d, a, j, _ in b] == [("TRF MASUK PELUNASAN", D("1500000.50"), "credit"), ("BIAYA ADM", D(2500), "debit"),
                                                  ("SETORAN", D(1500000), "credit"), ("TARIK", D(250000), "debit")]
    assert b[0][4] == D("3500000.50") and b[-1][4] == D("4748000.50")
    assert h.lines_imported == 4 and h.errors_total == 2                    # baris TOTAL tanpa tanggal + jumlah rusak = galat; saldo awal & baris kosong bukan


def test_csv_en_US_dengan_pemisah_titik_tak_berubah(monkeypatch):
    _, b = impor(monkeypatch, "us.csv", (FIX / "en_US.csv").read_bytes(), amount_column="Jumlah", balance_column="Saldo", decimal_separator=".")
    assert [(a, j, s) for _, _, a, j, s in b] == [(D("1500000.50"), "credit", D("3500000.50")), (D(2500), "debit", D("3498000.50"))]


def test_csv_pemisah_koma_tetapi_angka_polos_bertitik_desimal_tetap_benar(monkeypatch):
    isi = b"Tanggal,Keterangan,Jumlah\n03/11/2026,A,1500000.50\n"
    _, b = impor(monkeypatch, "p.csv", isi, amount_column="Jumlah", decimal_separator=",")
    assert b[0][2] == D("1500000.50")


def test_csv_debit_kredit_id_ID(monkeypatch):
    isi = b'Tanggal,Keterangan,Debit,Kredit\n03/11/2026,K,"1.250,75",\n04/11/2026,M,,2.000.000\n'
    _, b = impor(monkeypatch, "dk.csv", isi, debit_column="Debit", credit_column="Kredit", decimal_separator=",")
    assert [(a, j) for _, _, a, j, _ in b] == [(D("1250.75"), "debit"), (D(2000000), "credit")]


def test_xlsx_sel_angka_dan_sel_teks_id_ID(monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Tanggal", "Keterangan", "Jumlah", "Saldo"])
    ws.append([datetime(2026, 11, 3), "ANGKA", 1500000.5, 2000000])
    ws.append([datetime(2026, 11, 4), "TEKS", "-1.500", "1.998.500,00"])
    ws.append([datetime(2026, 11, 5), "ANGKA3", 1500.125, 2000000])
    buf = io.BytesIO(); wb.save(buf)
    _, b = impor(monkeypatch, "x.xlsx", buf.getvalue(), amount_column="Jumlah", balance_column="Saldo", decimal_separator=",")
    assert [(a, j) for _, _, a, j, _ in b][:2] == [(D("1500000.50"), "credit"), (D(1500), "debit")]
    assert b[1][4] == D("1998500") and b[2][2] < D(1501), "sel ANGKA tak boleh dianggap ribuan"


def test_normalisasi_batas():
    n = AK.normalisasi
    assert n("1.500", ",") == "1500" and n("1.500", ".") == "1.500" and n("1.500", None) == "1.500"
    assert n("1,500,000.00", ",") == "1,500,000.00" and n(1500.125, ",") == 1500.125 and n("abc", ",") == "abc"
    assert AK.dtype_teks(".", "a") is None and AK.dtype_teks(",", "a", None, "b") == {"a": str, "b": str}


def test_csv_kolom_hanya_ribuan_bertitik_tak_dibaca_pandas_sebagai_desimal(monkeypatch):
    isi = b"Tanggal,Keterangan,Jumlah\n03/11/2026,A,1.500\n04/11/2026,B,-250.000\n"      # tanpa dtype teks pandas membaca 1.5 / -250.0
    _, b = impor(monkeypatch, "r.csv", isi, amount_column="Jumlah", decimal_separator=",")
    assert [(a, j) for _, _, a, j, _ in b] == [(D(1500), "credit"), (D(250000), "debit")]
