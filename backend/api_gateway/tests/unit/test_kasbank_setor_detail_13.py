"""#13 setoran (FE4): detail + aksi_tersedia + teks + item bertanggal; POST /{id}/void/preview READ ONLY; penentu batal TUNGGAL (KS.rencana_batal)."""
import asyncio
import inspect
import re
from datetime import date
from uuid import uuid4

import pytest

from app.middleware import permission_middleware as PM
from app.routers import bank_deposits as R
from app.services import kasbank_setor as KS
from app.services.bayar_keluar_rencana import Blok
from app.services.galat_berkode import GalatBerkode

BID, BT = uuid4(), uuid4()


class _KT:
    def __init__(self, blok=None):
        self.blok, self.dipanggil = blok, []

    async def kunci_void_manual(self, conn, tx):
        self.dipanggil.append("kunci")

    async def rencana_void_manual(self, conn, tid, tx, alasan, bl, kunci=False):
        self.dipanggil.append(("rencana", tx, kunci))
        if self.blok:
            bl.galat(self.blok, 400, "Mutasi yang sudah direkonsiliasi tidak bisa dibatalkan.")
        return {"blocks": bl.daftar, "baris": [(None, 0, 100, "balik")], "saldo": []}


class _C:
    def __init__(self, batch):
        self.batch, self.sql = batch, []

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        return self.batch


def run(x):
    return asyncio.run(x)


def _b(status="posted", bt="POSTED"):
    return {"id": BID, "status": status, "bt_status": bt, "bank_transaction_id": BT}


def test_pratinjau_tak_ada_dan_sudah_batal_jadi_blok_tanpa_kunci():
    r = run(KS.rencana_batal(_C(None), "t1", BID, "x", Blok(True), _KT()))
    assert [b["code"] for b in r["blocks"]] == ["SETORAN_TIDAK_DITEMUKAN"]
    kt = _KT()
    c = _C(_b("void"))
    r = run(KS.rencana_batal(c, "t1", BID, "x", Blok(True), kt))
    assert [b["code"] for b in r["blocks"]] == ["SETORAN_SUDAH_DIBATALKAN"] and kt.dipanggil == []
    assert all("FOR UPDATE" not in s for s in c.sql)


def test_pratinjau_meneruskan_penentu_void_mutasi_read_only():
    kt = _KT("TEREKONSILIASI")
    r = run(KS.rencana_batal(_C(_b()), "t1", BID, "x", Blok(True), kt))
    assert kt.dipanggil == [("rencana", BT, False)] and r["baris"] and r["blocks"][0]["code"] == "TEREKONSILIASI"
    assert KS.aksi_tersedia(r) == {"batal": {"boleh": False, "kode": "TEREKONSILIASI", "pesan": "Mutasi yang sudah direkonsiliasi tidak bisa dibatalkan."}}
    assert KS.aksi_tersedia(run(KS.rencana_batal(_C(_b()), "t1", BID, "x", Blok(True), _KT()))) == {"batal": {"boleh": True, "kode": None, "pesan": None}}


def test_tulis_melempar_berkode_dan_mengunci():
    with pytest.raises(GalatBerkode) as e:
        run(KS.rencana_batal(_C(_b(bt="VOIDED")), "t1", BID, "x", Blok(False), _KT(), kunci=True))
    assert (e.value.status_code, e.value.code) == (409, "SETORAN_SUDAH_DIBATALKAN")
    kt = _KT()
    c = _C(_b())
    run(KS.rencana_batal(c, "t1", BID, "x", Blok(False), kt, kunci=True))
    assert kt.dipanggil[0] == "kunci" and kt.dipanggil[1] == ("rencana", BT, True) and "FOR UPDATE" in c.sql[0]


def test_batal_dan_pratinjau_memakai_penentu_yang_sama():
    assert "rencana_batal(" in inspect.getsource(KS.batal)
    src = inspect.getsource(R.pratinjau_batal)
    assert "KS.rencana_batal(" in src and "Blok(True)" in src and "KT.pratinjau(" in src
    det = inspect.getsource(R.rincian)
    assert "KS.rencana_batal(" in det and "readonly=True" in det and "aksi_tersedia" in det


def test_teks_detail_dan_item():
    b = {"deposit_date": date(2026, 12, 11), "bank_nama": "BCA", "penampung_nama": "Kas penampung"}
    assert KS.teks_detail(b) == {"deposit_date_text": "11 Des 2026", "bank_nama": "BCA", "penampung_nama": "Kas penampung"}
    i = KS.item_detail({"journal_line_id": uuid4(), "amount": 1250000, "source_type": "receive_payment", "memo": "RCV-1", "tanggal": date(2026, 12, 10)})
    assert (i["jumlah"], i["jumlah_text"], i["tanggal"], i["tanggal_text"], i["nomor"]) == (1250000, "1.250.000", "2026-12-10", "10 Des 2026", "RCV-1")
    assert KS.item_detail({"journal_line_id": uuid4(), "amount": 1, "source_type": None, "memo": None, "tanggal": None})["tanggal_text"] == ""


def test_sql_detail_per_tenant_dan_izin_preview_salinan_void():
    assert "b.tenant_id = $2" in KS.SQL_DETAIL and "ba.tenant_id = b.tenant_id" in KS.SQL_DETAIL and "FOR UPDATE" not in KS.SQL_DETAIL
    assert "i.tenant_id = $2" in KS.SQL_DETAIL_ITEM and "je.tenant_id = i.tenant_id" in KS.SQL_DETAIL_ITEM
    void = [m for m in PM.ROUTE_PERMISSIONS if m[0] == r"^/api/bank-deposits/[^/]+/void$"] if hasattr(PM, "ROUTE_PERMISSIONS") else None
    src = inspect.getsource(PM)
    assert '(r"^/api/bank-deposits/[^/]+/void/preview$", ["POST"], "kas_bank", "V")' in src
    assert re.search(r'\(r"\^/api/bank-deposits/\[\^/\]\+/void\$", \["POST"\], "kas_bank", "V"\)', src)
