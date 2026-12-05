"""BUG-526 (5 Des 2026): PUT /api/journals/{id} untuk jurnal MANUAL DRAF (FE lama memanggilnya, rute tak pernah ada) + riwayat/dokumen/alasan balik."""
import asyncio
import os
import uuid
from datetime import date
from decimal import Decimal as D

import pytest
from fastapi import HTTPException

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.schemas.journals import CreateJournalRequest as CJ
from app.services import jurnal_draf as JDR
from app.services import jurnal_daftar as JD

T, J, A, B = "t-uji", uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CTX = {"tenant_id": T, "user_id": uuid.uuid4()}


def badan(tgl=date(2026, 12, 5), j=700):
    return CJ(entry_date=tgl, description="baru", lines=[{"account_id": str(A), "debit": j}, {"account_id": str(B), "credit": j}])


class K:
    def __init__(self, status="DRAFT", sumber="MANUAL", pembalik=None, ada=True, tutup=(), akun=2, ap=None):
        self.row = {"id": J, "journal_number": "JV-1", "journal_date": date(2026, 11, 1), "status": status, "source_type": sumber, "reversal_of_id": pembalik} if ada else None
        self.tutup, self.akun, self.ap, self.tulis = tutup, akun, ap, []

    async def execute(self, sql, *a):
        if not sql.startswith("SELECT pg_advisory"):
            self.tulis.append((sql, a))

    async def fetchrow(self, sql, *a):
        if sql == JDR.SQL_KUNCI:
            assert a == (J, T)
            return self.row
        if sql == JDR.SQL_PERIODE:
            return {"id": uuid.uuid4(), "status": "CLOSED" if a[1] in self.tutup else "OPEN"}
        if sql == JDR.SQL_APPROVAL:
            return self.ap
        raise AssertionError(sql[:60])

    async def fetchval(self, sql, *a):
        assert sql == JDR.SQL_AKUN_SAH and a[0] == T
        return self.akun


@pytest.fixture(autouse=True)
def _pagar(monkeypatch):
    jejak = []
    async def pagar(conn, tid, ids): jejak.append(("pagar", tid, len(ids)))
    async def catat(conn, tid, et, eid, no, ev, uid, ringkas, **k): jejak.append(("audit", et, ev, no))
    monkeypatch.setattr(JDR, "pagar_akun_modul", pagar); monkeypatch.setattr(JDR, "catat_riwayat", catat)
    return jejak


def galat(k, b=None):
    with pytest.raises(HTTPException) as e:
        asyncio.run(JDR.ubah(k, CTX, J, b or badan()))
    assert not k.tulis, "ditolak = nol tulisan"
    d = e.value.detail
    return e.value.status_code, d.get("code") if isinstance(d, dict) else d


def test_draf_manual_diubah_tetap_draf_nomor_tetap(_pagar):
    k = K()
    asyncio.run(JDR.ubah(k, CTX, J, badan()))
    sql = [s for s, _ in k.tulis]
    assert sql == [JDR.SQL_HAPUS_BARIS, JDR.SQL_BARIS, JDR.SQL_BARIS, JDR.SQL_UBAH]
    assert "status = 'DRAFT'" in JDR.SQL_UBAH and "journal_number" not in JDR.SQL_UBAH and "SET status" not in JDR.SQL_UBAH
    u = k.tulis[-1][1]
    assert u[:2] == (J, T) and u[3] == "baru" and u[4] == D(700) == u[5]
    assert ("pagar", T, 2) in _pagar and ("audit", "journal_entry", "JOURNAL_DRAFT_UBAH", "JV-1") in _pagar


def test_posted_bukan_manual_pembalik_dan_asing_ditolak():
    assert galat(K(status="POSTED")) == (409, "JURNAL_BUKAN_DRAF")
    assert galat(K(sumber="INVOICE")) == (409, "JURNAL_BUKAN_MANUAL")
    assert galat(K(pembalik=uuid.uuid4())) == (409, "JURNAL_BUKAN_MANUAL")
    assert galat(K(ada=False)) == (404, "JURNAL_TIDAK_ADA")


def test_periode_tanggal_lama_maupun_baru_tertutup_ditolak():
    assert galat(K(tutup=(date(2026, 11, 1),)))[0] == 403
    assert galat(K(tutup=(date(2026, 12, 5),)))[0] == 403


def test_akun_tenant_lain_ditolak():
    assert galat(K(akun=1)) == (422, "AKUN_TIDAK_SAH")


def test_persetujuan_menunggu_ditolak_disetujui_gugur():
    assert galat(K(ap={"id": 1, "status": "pending"})) == (409, "JURNAL_MENUNGGU_PERSETUJUAN")
    k = K(ap={"id": 9, "status": "approved"})
    asyncio.run(JDR.ubah(k, CTX, J, badan()))
    assert k.tulis[0][0] == JDR.SQL_GUGUR and k.tulis[0][1][0] == 9


def test_aksi_tersedia_ubah_sama_dengan_penentu_put():
    dasar = {"status": "DRAFT", "source_type": "MANUAL", "reversal_of_id": None, "reversed_by_id": None, "baris_debit": 1, "baris_kredit": 1, "total_debit": 1, "total_credit": 1}
    assert JD.aksi_tersedia(dasar)["ubah"] == {"tersedia": True, "alasan": None}
    assert not JD.aksi_tersedia({**dasar, "status": "POSTED"})["ubah"]["tersedia"]
    assert not JD.aksi_tersedia({**dasar, "source_type": "INVOICE"})["ubah"]["tersedia"]


def test_riwayat_memuat_peristiwa_ubah_draf():
    from datetime import datetime, timezone
    from app.services import jurnal_riwayat as JRW
    class KB:
        async def fetchrow(self, sql, *a):
            d = {x: None for x in ("source_id", "reversed_at", "reversed_by_id", "reversal_of_id", "reversal_reason", "pembalik_nomor", "pembalik_tanggal", "pembalik_total", "pembalik_oleh", "pembalik_alasan", "asal_nomor", "asal_tanggal", "asal_total", "created_by", "created_at")}
            d.update(id=J, journal_number="JV-1", journal_date=date(2026, 11, 1), description="x", status="DRAFT", source_type="MANUAL", total_debit=D(700))
            return d
        async def fetch(self, sql, *a):
            return [{"at": datetime(2026, 12, 5, tzinfo=timezone.utc), "oleh": None}] if sql == JRW.SQL_AUDIT_UBAH else []
        async def fetchval(self, sql, *a):
            return None
    r = asyncio.run(JRW.riwayat(KB(), T, J))
    assert [e["jenis"] for e in r["events"]] == ["JURNAL_DRAF_DIUBAH"]
    assert "'journal_entry'" in JRW.SQL_AUDIT_UBAH and "tenant_id = $1" in JRW.SQL_AUDIT_UBAH and JDR.PERISTIWA_UBAH in JRW.SQL_AUDIT_UBAH


def test_izin_dan_rute_put_menyalin_buat():
    import pathlib
    app = pathlib.Path(JDR.__file__).resolve().parents[1]
    pm = (app / "middleware" / "permission_middleware.py").read_text()
    assert '(r"^/api/journals/[^/]+$", ["PUT"], "journal", "C")' in pm
    from app.routers import journals as RJ
    rute = {(m, r.path) for r in RJ.router.routes for m in r.methods}
    assert {("PUT", "/{journal_id}"), ("GET", "/{journal_id}/history"), ("GET", "/{journal_id}/documents")} <= rute
