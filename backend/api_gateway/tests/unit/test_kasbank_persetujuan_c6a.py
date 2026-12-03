"""C6a persetujuan Transfer Bank (4 Des 2026): flag kasbank_persetujuan_v1; di atas ambang workflow = draf + pengajuan, posting dipagari,
persetujuan TERAKHIR memposting otomatis (savepoint; gagal pagar = approved + draf + kode), pembuat tak boleh setuju sendiri."""
import asyncio
import os
from decimal import Decimal as D
from uuid import uuid4

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

import pytest
from fastapi import HTTPException

from app.services import kasbank_persetujuan as KP
from app.services.bayar_keluar_rencana import Blok

T = "t-uji"
TID_DOK = uuid4()
WF = {"id": uuid4(), "name": "Transfer > 10 juta"}


class _Tx:
    def __init__(self, c):
        self.c = c

    async def __aenter__(self):
        self.c.log.append("SAVEPOINT")
        return self

    async def __aexit__(self, et, ev, tb):
        self.c.log.append("ROLLBACK" if et else "RELEASE")
        return False


class _C:
    def __init__(self, flag=True, wf=WF, terakhir=None, level=True):
        self.flag, self.wf, self.terakhir, self.level, self.log = flag, wf, terakhir, level, []

    def transaction(self):
        return _Tx(self)

    async def fetchval(self, sql, *a):
        if sql == KP.SQL_FLAG:
            return self.flag if a == (T, KP.FLAG) else False
        if sql == KP.SQL_LEVEL:
            return 1 if self.level else None
        if sql == KP.SQL_BUAT:
            self.log.append(("BUAT", a))
            return uuid4()
        raise AssertionError(sql[:60])

    async def fetchrow(self, sql, *a):
        if sql == KP.SQL_WORKFLOW:
            self.log.append(("WF", a))
            return self.wf
        if sql == KP.SQL_TERAKHIR:
            return self.terakhir
        raise AssertionError(sql[:60])

    async def execute(self, sql, *a):
        self.log.append((sql, a))


def run(c):
    return asyncio.run(c)


def _req(status, nilai=20_000_000, lv=1):
    return {"id": uuid4(), "status": status, "document_amount": D(nilai), "current_level": lv}


def _kode(e):
    return e.value.detail["code"]


# ---------------------------------------------------------------- butuh / pagar
def test_flag_mati_atau_tanpa_workflow_tak_butuh_persetujuan():
    assert run(KP.butuh(_C(flag=False), T, 99_000_000)) is None
    assert run(KP.butuh(_C(wf=None), T, 1)) is None
    run(KP.pagar_posting(_C(flag=False), T, TID_DOK, 99_000_000))  # lolos
    run(KP.pagar_posting(_C(wf=None), T, TID_DOK, 1))


def test_butuh_mengirim_nilai_dan_tipe_dokumen_ke_pencari_workflow():
    c = _C()
    assert run(KP.butuh(c, T, 20_000_000)) == WF
    assert c.log[0] == ("WF", (T, "bank_transfer", D("20000000")))


@pytest.mark.parametrize("status,kode", [(None, "BELUM_DIAJUKAN"), ("cancelled", "BELUM_DIAJUKAN"), ("pending", "MENUNGGU_PERSETUJUAN"),
                                         ("rejected", "PERSETUJUAN_DITOLAK")])
def test_pagar_posting_menolak_409_berkode(status, kode):
    c = _C(terakhir=_req(status) if status else None)
    with pytest.raises(HTTPException) as e:
        run(KP.pagar_posting(c, T, TID_DOK, 20_000_000))
    assert e.value.status_code == 409 and _kode(e) == kode


def test_pagar_posting_menyetujui_lolos_bila_nilai_sama():
    run(KP.pagar_posting(_C(terakhir=_req("approved")), T, TID_DOK, 20_000_000))


def test_nilai_berubah_sesudah_disetujui_gugur_dan_request_dibatalkan():
    c = _C(terakhir=_req("approved", 20_000_000))
    with pytest.raises(HTTPException) as e:
        run(KP.pagar_posting(c, T, TID_DOK, 25_000_000))
    assert _kode(e) == "PERSETUJUAN_GUGUR" and any(x[0] == KP.SQL_GUGUR for x in c.log if isinstance(x, tuple))


def test_pratinjau_mengumpulkan_blok_tanpa_menulis():
    bl = Blok(True)
    c = _C(terakhir=_req("approved", 20_000_000))
    run(KP.pagar_posting(c, T, TID_DOK, 25_000_000, bl))
    assert [b["code"] for b in bl.daftar] == ["PERSETUJUAN_GUGUR"] and not any(x[0] == KP.SQL_GUGUR for x in c.log if isinstance(x, tuple))
    bl = Blok(True)
    run(KP.pagar_posting(_C(terakhir=None), T, TID_DOK, 20_000_000, bl))
    assert [b["code"] for b in bl.daftar] == ["BELUM_DIAJUKAN"] and bl.daftar[0]["status"] == 409


# ---------------------------------------------------------------- ajukan
def test_ajukan_membuat_request_level_1_atas_nama_pembuat():
    c, uid = _C(), uuid4()
    r = run(KP.ajukan(c, {"tenant_id": T, "user_id": uid}, TID_DOK, "TRF-1", 20_000_000, WF))
    assert r["status"] == "pending" and r["level"] == 1
    sql, a = next(x for x in c.log if isinstance(x, tuple) and x[0] == "BUAT")
    assert a == (T, WF["id"], "bank_transfer", TID_DOK, "TRF-1", D("20000000"), uid)


def test_ajukan_ganda_dan_workflow_tanpa_penyetuju_ditolak():
    with pytest.raises(HTTPException) as e:
        run(KP.ajukan(_C(terakhir=_req("pending")), {"tenant_id": T, "user_id": uuid4()}, TID_DOK, "TRF-1", 1, WF))
    assert _kode(e) == "SUDAH_DIAJUKAN"
    with pytest.raises(HTTPException) as e:
        run(KP.ajukan(_C(level=False), {"tenant_id": T, "user_id": uuid4()}, TID_DOK, "TRF-1", 1, WF))
    assert e.value.status_code == 400 and _kode(e) == "WORKFLOW_TANPA_PENYETUJU"


def test_pengajuan_ulang_sesudah_ditolak_diizinkan():
    run(KP.ajukan(_C(terakhir=_req("rejected")), {"tenant_id": T, "user_id": uuid4()}, TID_DOK, "TRF-1", 1, WF))


# ---------------------------------------------------------------- setuju sendiri
def test_pembuat_tak_boleh_menyetujui_sendiri_hanya_utk_bank_transfer():
    u = uuid4()
    with pytest.raises(HTTPException) as e:
        KP.tolak_setuju_sendiri({"document_type": "bank_transfer", "requested_by": u}, {"user_id": u})
    assert e.value.status_code == 403 and _kode(e) == "SETUJU_SENDIRI"
    KP.tolak_setuju_sendiri({"document_type": "bank_transfer", "requested_by": u}, {"user_id": uuid4()})  # orang lain: lolos
    KP.tolak_setuju_sendiri({"document_type": "bill", "requested_by": u}, {"user_id": u})  # tipe lain: perilaku lama


# ---------------------------------------------------------------- posting otomatis pada persetujuan terakhir
def _ar(tipe="bank_transfer"):
    return {"id": uuid4(), "document_type": tipe, "document_id": TID_DOK}


def _ctx():
    return {"tenant_id": T, "user_id": uuid4()}


def test_persetujuan_terakhir_memposting_lewat_penulis_yang_sama_di_savepoint(monkeypatch):
    from app.routers import bank_transfers as BT
    panggil = []

    async def post(conn, ctx, tid):
        panggil.append((ctx["tenant_id"], tid))
        return {"journal_id": "J1"}

    monkeypatch.setattr(BT, "_post_transfer", post)
    c = _C()
    r = run(KP.proses_setelah_setuju(c, _ctx(), _ar()))
    assert r["posted"] is True and panggil == [(T, TID_DOK)] and c.log[0] == "SAVEPOINT" and c.log[-1] == "RELEASE"


@pytest.mark.parametrize("galat,kode", [(HTTPException(400, detail={"code": "KAS_MINUS", "message": "saldo kurang"}), "KAS_MINUS"),
                                        (HTTPException(403, detail="Periode ditutup"), "POSTING_GAGAL")])
def test_gagal_pagar_saat_posting_otomatis_request_tetap_approved_dan_kode_dicatat(monkeypatch, galat, kode):
    from app.routers import bank_transfers as BT

    async def post(conn, ctx, tid):
        raise galat

    monkeypatch.setattr(BT, "_post_transfer", post)
    c = _C()
    r = run(KP.proses_setelah_setuju(c, _ctx(), _ar()))
    assert r["posted"] is False and r["code"] == kode and "ROLLBACK" in c.log  # savepoint dibatalkan, bukan seluruh persetujuan
    sql, a = next(x for x in c.log if isinstance(x, tuple) and x[0] == KP.SQL_CATAT)
    assert a[1].startswith(f"AUTO_POST_GAGAL:{kode}")


def test_tipe_lain_atau_flag_mati_tak_memposting(monkeypatch):
    from app.routers import bank_transfers as BT

    async def post(*a):
        raise AssertionError("tak boleh dipanggil")

    monkeypatch.setattr(BT, "_post_transfer", post)
    assert run(KP.proses_setelah_setuju(_C(), _ctx(), _ar("bill")))["posted"] is False
    assert run(KP.proses_setelah_setuju(_C(flag=False), _ctx(), _ar()))["posted"] is False


# ---------------------------------------------------------------- kabel rute (struktural: rute asli butuh DB lengkap)
def test_kabel_pagar_di_pintu_posting_pratinjau_create_dan_approve():
    import inspect
    from app.routers import approvals as AP
    from app.routers import bank_transfers as BT
    from app.services import kasbank_tulis as KT
    assert "KP.pagar_posting(" in inspect.getsource(BT._post_transfer)
    assert "KP.pagar_posting(" in inspect.getsource(KT.rencana_posting_transfer_id)
    cr = inspect.getsource(BT.create_bank_transfer)
    assert 'update={"auto_post": False}' in cr and "KP.ajukan(" in cr and cr.index("KP.butuh(") < cr.index("buat_transfer_core(")
    ap = inspect.getsource(AP.approve_request)
    assert "KP.tolak_setuju_sendiri(ar, ctx)" in ap and "KP.proses_setelah_setuju(conn, ctx, ar)" in ap
    assert ap.index("tolak_setuju_sendiri") < ap.index("INSERT INTO approval_actions") < ap.index("proses_setelah_setuju")
    assert any(r.path == "/{transfer_id}/submit-approval" for r in BT.router.routes)


def test_izin_submit_approval_menyalin_buat_transfer():
    import re
    from app.middleware import permission_middleware as PM
    path = "/api/bank-transfers/abc/submit-approval"
    cocok = [(m, a, rr) for (pat, m, a, rr) in PM.ROUTE_PERMISSIONS if re.match(pat, path) and "POST" in m]
    assert cocok == [(["POST"], "kas_bank", "C")] or [(tuple(x[0]), x[1], x[2]) for x in cocok] == [(("POST",), "kas_bank", "C")]
    buat = [(a, rr) for (pat, m, a, rr) in PM.ROUTE_PERMISSIONS if re.match(pat, "/api/bank-transfers") and "POST" in m]
    assert buat and buat[0] == ("kas_bank", "C")  # persis izin buat transfer (rute sejenis)
