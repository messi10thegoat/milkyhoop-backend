"""BUG-508 draf Uang Masuk/Keluar (flag kasbank_draf_v1): tanpa jurnal sampai diposting; terpisah dari daftar pengajuan; ambang persetujuan tetap berlaku."""
import asyncio
import json
import os
import uuid
from datetime import date
from decimal import Decimal as D

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.schemas.bank_accounts import CreateManualTransactionRequest as MReq
from app.services import kasbank_draf as KD
from app.services import kasbank_persetujuan as KP
from app.services.galat_berkode import GalatBerkode

T, BA = "t-uji", uuid.uuid4()
CTX = {"tenant_id": T, "user_id": str(uuid.uuid4())}


def body(j=5000):
    return MReq(direction="in", amount=j, transaction_date=date(2026, 12, 4), description="UJI draf", contra_account_id=str(uuid.uuid4()))


class K:
    def __init__(self, flag=True, row=None, rek=True, level=True):
        self.flag, self.row, self.rek, self.level, self.sql = flag, row, rek, level, []

    async def fetchval(self, sql, *a):
        if sql == KD.SQL_FLAG:
            return self.flag if a[1] == KD.FLAG else False
        if sql == KP.SQL_LEVEL:
            return 1 if self.level else None
        if sql == KP.SQL_BUAT:
            self.sql.append((sql, a)); return uuid.uuid4()
        return None

    async def fetchrow(self, sql, *a):
        if sql == KD.SQL_REKENING:
            return {"id": BA, "is_active": True} if self.rek else None
        if sql == KD.SQL_AMBIL:
            self.sql.append((sql, a)); return self.row
        return None

    async def execute(self, sql, *a):
        self.sql.append((sql, a))


@pytest.fixture(autouse=True)
def _tanpa_akses(monkeypatch):
    async def wajib(*a, **k): return None
    monkeypatch.setattr(KD.AR, "wajib", wajib)


def baris(status="menunggu"):
    p = {**body().model_dump(mode="json"), "_draf": True}
    return {"id": uuid.uuid4(), "nomor": "DFT-1", "bank_account_id": BA, "direction": "in", "amount": D(5000), "payload": json.dumps(p), "status": status}


def kode(coro):
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(coro)
    return e.value.status_code, e.value.code


def test_flag_mati_semua_pintu_ditolak_tanpa_tulis():
    for panggil in (lambda k: KD.simpan(k, CTX, BA, body()), lambda k: KD.daftar(k, T, BA), lambda k: KD.posting(k, CTX, BA, uuid.uuid4()), lambda k: KD.buang(k, CTX, BA, uuid.uuid4())):
        k = K(flag=False, row=baris())
        assert kode(panggil(k)) == (403, "DRAF_NONAKTIF")
        assert not [s for s, _ in k.sql if s.lstrip().startswith(("INSERT", "UPDATE"))]


def test_rekening_asing_404():
    assert kode(KD.simpan(K(rek=False), CTX, BA, body())) == (404, "REKENING_TIDAK_DITEMUKAN")


def test_akses_rekening_diperiksa(monkeypatch):
    async def wajib(conn, tid, ids, *a):
        assert tid == T and ids == [BA]
        raise GalatBerkode(403, "REKENING_TANPA_AKSES", "x")
    monkeypatch.setattr(KD.AR, "wajib", wajib)
    assert kode(KD.simpan(K(), CTX, BA, body())) == (403, "REKENING_TANPA_AKSES")


def test_simpan_hanya_baris_tertahan_berpenanda_tanpa_jurnal():
    k = K()
    d = asyncio.run(KD.simpan(k, CTX, BA, body(7000)))
    assert d["status"] == "draf" and d["nomor"].startswith("DFT-") and d["amount"] == 7000.0
    assert [s for s, _ in k.sql] == [KP.SQL_TUNDA_BUAT]
    assert json.loads(k.sql[0][1][7])["_draf"] is True


def _tiru_penulis(monkeypatch, wf=None):
    jejak = []
    async def kunci(*a): jejak.append("kunci")
    async def rencana(conn, tid, ba, b, pratinjau):
        assert pratinjau is False; jejak.append("rencana"); return {"jumlah": D(b.amount)}
    async def tulis(conn, ctx, ba, b, r, **kw):
        assert not kw.get("lewat_persetujuan"), "draf tak boleh melewati pagar persetujuan"
        jejak.append("tulis"); return {"bank_txn_id": uuid.uuid4(), "journal_id": uuid.uuid4(), "journal_number": "J-1"}
    async def butuh(conn, tid, nilai, tipe): assert tipe == KP.TIPE_TX; return wf
    monkeypatch.setattr(KD.KT, "kunci_tx_manual", kunci); monkeypatch.setattr(KD.KT, "rencana_tx_manual", rencana)
    monkeypatch.setattr(KD.KT, "tulis_tx_manual", tulis); monkeypatch.setattr(KD.KP, "butuh", butuh)
    return jejak


def test_posting_lewat_penulis_sama_lalu_ditandai(monkeypatch):
    jejak = _tiru_penulis(monkeypatch)
    k = K(row=baris())
    h = asyncio.run(KD.posting(k, CTX, BA, k.row["id"]))
    assert h["status"] == "diposting" and jejak == ["kunci", "rencana", "tulis"]
    assert k.sql[-1][0] == KP.SQL_TUNDA_POSTED
    assert k.sql[0][1][2] == BA, "draf diambil bersaring rekening"


def test_posting_di_atas_ambang_menjadi_pengajuan_tanpa_jurnal(monkeypatch):
    jejak = _tiru_penulis(monkeypatch, wf={"id": uuid.uuid4(), "name": "W"})
    k = K(row=baris())
    h = asyncio.run(KD.posting(k, CTX, BA, k.row["id"]))
    assert h["status"] == "menunggu_persetujuan" and "tulis" not in jejak
    urut = [s for s, _ in k.sql]
    assert KD.SQL_LEPAS_DRAF in urut and KP.SQL_BUAT in urut and KP.SQL_TUNDA_POSTED not in urut


def test_workflow_tanpa_penyetuju_ditolak(monkeypatch):
    _tiru_penulis(monkeypatch, wf={"id": uuid.uuid4(), "name": "W"})
    k = K(row=baris(), level=False)
    assert kode(KD.posting(k, CTX, BA, k.row["id"])) == (400, "WORKFLOW_TANPA_PENYETUJU")
    assert KD.SQL_LEPAS_DRAF not in [s for s, _ in k.sql]


def test_selesai_atau_tak_ada(monkeypatch):
    _tiru_penulis(monkeypatch)
    for st in ("diposting", "dibuang"):
        assert kode(KD.posting(K(row=baris(st)), CTX, BA, uuid.uuid4())) == (409, "DRAF_SUDAH_SELESAI")
        assert kode(KD.buang(K(row=baris(st)), CTX, BA, uuid.uuid4())) == (409, "DRAF_SUDAH_SELESAI")
    assert kode(KD.buang(K(row=None), CTX, BA, uuid.uuid4())) == (404, "DRAF_TIDAK_ADA")


def test_sql_memisahkan_draf_dan_pengajuan():
    assert "NOT (p.payload ? '_draf')" in KP.SQL_TUNDA_DAFTAR
    for s in (KD.SQL_DAFTAR, KD.SQL_AMBIL):
        assert "payload ? '_draf'" in s and "tenant_id = " in s
