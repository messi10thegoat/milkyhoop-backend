"""Impor karyawan: validasi per baris, tanpa duplikat, kode otomatis tak bertabrakan, cakupan grup gaji, templat terbaca ulang, izin."""
import asyncio
import io
import inspect
import uuid
from datetime import date

import pytest
from openpyxl import load_workbook

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import employees as R
from app.services import karyawan_impor as KI

G = uuid.uuid4()


class _K:
    def __init__(self, ada=(), grup=True):
        self.ada, self.grup = list(ada), grup

    async def fetch(self, sql, *a):
        return self.ada

    async def fetchrow(self, sql, *a):
        return {"id": G} if self.grup else None


def _r(baris, ada=(), grup=G, cakupan=None, grup_ada=True):
    return asyncio.run(KI.rencana(_K(ada, grup_ada), "t", baris, grup, cakupan))


def _kode(h):
    return [[b["code"] for b in x["blocks"]] for x in h["baris"]]


ADA = [{"employee_code": "EMP0002", "name": "Ani Lama", "pay_group_id": G}]


def test_sah_dan_kode_otomatis_tak_bertabrakan():
    h = _r([{"nama": "Budi", "ptkp": "k/1", "tanggal_masuk": "31/01/2026"}, {"nama": "Cici", "kode": "EMP0003"}], ADA)
    assert h["ok"] and [x["rencana"]["kode"] for x in h["baris"]] == ["EMP0004", "EMP0003"]
    d = h["baris"][0]["_data"]
    assert (d.ptkp_status, d.join_date, d.employee_type) == ("K1", date(2026, 1, 31), "tetap")


@pytest.mark.parametrize("baris,kode", [({"nama": ""}, "NAMA_WAJIB"), ({"nama": "X", "jenis": "magang"}, "JENIS_TIDAK_SAH"), ({"nama": "X", "ptkp": "TK9"}, "NILAI_TIDAK_SAH"),
                                        ({"nama": "X", "tanggal_masuk": "kemarin"}, "TANGGAL_TIDAK_SAH"), ({"nama": "X", "kode": "emp0002"}, "KODE_SUDAH_DIPAKAI"),
                                        ({"nama": "ani  lama"}, "KARYAWAN_SUDAH_ADA"), ({"nama": "X", "cara_bayar": "giro"}, "CARA_BAYAR_TIDAK_SAH")])
def test_baris_salah(baris, kode):
    h = _r([baris], ADA)
    assert not h["ok"] and kode in _kode(h)[0]


def test_ganda_di_berkas_dan_batas():
    assert _kode(_r([{"nama": "X"}, {"nama": "x"}]))[1] == ["NAMA_GANDA_DI_BERKAS"]
    assert _r([{"nama": "x"}] * 201)["blocks"][0]["code"] == "TERLALU_BANYAK" and _r([])["blocks"][0]["code"] == "TANPA_BARIS"


def test_cakupan_grup_gaji():
    assert _r([{"nama": "X"}], grup=None)["blocks"][0]["code"] == "GRUP_GAJI_WAJIB"
    assert _r([{"nama": "X"}], grup=uuid.uuid4(), cakupan={str(G)})["blocks"][0]["code"] == "GRUP_GAJI_WAJIB"
    assert _r([{"nama": "X"}], grup_ada=False)["blocks"][0]["code"] == "GRUP_GAJI_TIDAK_DITEMUKAN"
    luar = [{"employee_code": "A", "name": "Rahasia", "pay_group_id": uuid.uuid4()}]
    assert _r([{"nama": "Rahasia"}], luar, cakupan={str(G)})["ok"]          # nama di luar cakupan tak dibocorkan


def test_templat_terbaca_ulang_rekening_nol_di_depan():
    wb = load_workbook(io.BytesIO(KI.templat_xlsx()))
    ws = wb.active
    ws.append(["", "Dedi", "", "", "", "", "", "BCA", "0012", "Tunai"])
    ws["B2"], ws["I2"] = "Eka", "0099"
    buf = io.BytesIO()
    wb.save(buf)
    b = KI.baca_xlsx(buf.getvalue())["baris"]
    assert b[0]["nama"] == "Eka" and b[0]["rekening"] == "0099"


def test_izin_dan_urutan():
    for j in ("/api/employees/impor", "/api/employees/impor/baca", "/api/employees/impor/pratinjau"):
        assert izin_untuk_jalur(j, "POST") == ("employee", "C")
    assert izin_untuk_jalur("/api/employees/impor/templat", "GET") == ("employee", "R")
    s = inspect.getsource(R.impor_karyawan)
    assert s.index("_siap_impor(") < s.index("idem_buat.mulai_aksi(") < s.index("KI.tulis(")
    assert "readonly=True" in inspect.getsource(R.pratinjau_impor_karyawan)
