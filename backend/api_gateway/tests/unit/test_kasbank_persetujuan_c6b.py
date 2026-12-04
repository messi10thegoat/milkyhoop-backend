"""C6b persetujuan Uang Masuk/Keluar (4 Des 2026; migrasi V526 bank_transaction_pending; GO pemilik LANGSUNG): di atas ambang workflow permintaan DITAHAN (payload,
tanpa jurnal); PAGAR SATU PINTU di KT.tulis_tx_manual (manual, Bank Feed catat, berulang, setoran tak bisa melewati); persetujuan terakhir memposting lewat penulis
yang sama di savepoint (gagal pagar = approved + permintaan tetap menunggu + kode di notes); pembuat tak boleh setuju sendiri; buang/posting ulang berpagar status."""
import asyncio
import os
import pathlib
import re
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

import pytest
from fastapi import HTTPException

from app.services import kasbank_persetujuan as KP

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
T = "t-uji"
WF = {"id": uuid4(), "name": "Uang keluar > 5 juta"}
PID = uuid4()
BA = uuid4()


class _Tx:
    def __init__(self, c): self.c = c
    async def __aenter__(self): self.c.log.append("SAVEPOINT"); return self
    async def __aexit__(self, et, ev, tb): self.c.log.append("ROLLBACK" if et else "RELEASE"); return False


class _C:
    def __init__(self, flag=True, wf=WF, terakhir=None, level=True, tunda=None):
        self.flag, self.wf, self.terakhir, self.level, self.tunda, self.log = flag, wf, terakhir, level, tunda, []
    def transaction(self): return _Tx(self)
    async def fetchval(self, sql, *a):
        if sql == KP.SQL_FLAG: return self.flag if a == (T, KP.FLAG) else False
        if sql == KP.SQL_LEVEL: return 1 if self.level else None
        if sql == KP.SQL_BUAT: self.log.append(("BUAT", a)); return uuid4()
        raise AssertionError(sql[:60])
    async def fetchrow(self, sql, *a):
        if sql == KP.SQL_WORKFLOW: self.log.append(("WF", a)); return self.wf
        if sql == KP.SQL_TERAKHIR: return self.terakhir
        if sql == KP.SQL_TUNDA_AMBIL: return self.tunda
        raise AssertionError(sql[:60])
    async def execute(self, sql, *a): self.log.append((sql, a))


class _Body:
    direction = "out"
    transaction_date = date(2026, 12, 4)
    description = "uji"
    amount = 6_000_000
    def model_dump(self, mode=None): return {"direction": "out", "amount": 6_000_000, "transaction_date": "2026-12-04", "description": "uji", "contra_account_id": str(uuid4())}


def run(c): return asyncio.run(c)
def kode(e): return e.value.detail["code"]


def test_pagar_langsung_berlaku_hanya_flag_nyala_dan_workflow_memuat_nilai():
    run(KP.pagar_langsung(_C(flag=False), T, 9_000_000))                     # flag mati = perilaku lama
    run(KP.pagar_langsung(_C(wf=None), T, 9_000_000))                        # tak ada workflow yang memuat nilai
    with pytest.raises(HTTPException) as e:
        run(KP.pagar_langsung(_C(), T, 9_000_000))
    assert e.value.status_code == 409 and kode(e) == "TX_PERLU_PERSETUJUAN"


def test_butuh_memakai_tipe_dokumen_bank_transaction():
    c = _C()
    assert run(KP.butuh(c, T, 6_000_000, KP.TIPE_TX)) == WF
    assert c.log[0][1][1] == "bank_transaction"                              # SQL_WORKFLOW (tid, tipe, nilai)
    c = _C()
    run(KP.butuh(c, T, 6_000_000))
    assert c.log[0][1][1] == "bank_transfer"                                 # bawaan C6a utuh


def test_ajukan_tx_menyimpan_payload_dan_membuat_pengajuan_tanpa_jurnal():
    c = _C()
    ap = run(KP.ajukan_tx(c, {"tenant_id": T, "user_id": "u1"}, BA, _Body(), 6_000_000, WF))
    sqls = [x[0] for x in c.log if isinstance(x, tuple) and isinstance(x[0], str)]
    assert KP.SQL_TUNDA_BUAT in sqls and any(x[0] == "BUAT" for x in c.log if isinstance(x, tuple))
    assert not any("journal_entries" in str(x) or "INSERT INTO bank_transactions" in str(x) for x in c.log)
    assert ap["status"] == "pending" and ap["nomor"].startswith("UMP-") and ap["workflow"] == WF["name"]
    tunda = next(x for x in c.log if isinstance(x, tuple) and x[0] == KP.SQL_TUNDA_BUAT)[1]
    assert tunda[1] == T and tunda[3] == BA and tunda[6] == D("6000000") and '"direction": "out"' in tunda[7]
    with pytest.raises(HTTPException) as e:
        run(KP.ajukan_tx(_C(level=False), {"tenant_id": T, "user_id": "u1"}, BA, _Body(), 6_000_000, WF))
    assert e.value.status_code == 400 and kode(e) == "WORKFLOW_TANPA_PENYETUJU"


def test_setuju_sendiri_ditolak_untuk_bank_transaction():
    ar = {"document_type": KP.TIPE_TX, "requested_by": "u1"}
    with pytest.raises(HTTPException) as e:
        KP.tolak_setuju_sendiri(ar, {"user_id": "u1"})
    assert e.value.status_code == 403 and kode(e) == "SETUJU_SENDIRI"
    KP.tolak_setuju_sendiri(ar, {"user_id": "u2"})
    KP.tolak_setuju_sendiri({"document_type": "bill", "requested_by": "u1"}, {"user_id": "u1"})   # tipe lain tak tersentuh


def test_proses_setelah_setuju_bank_transaction_posting_di_savepoint_dan_catat_kegagalan(monkeypatch):
    ar = {"id": uuid4(), "document_type": KP.TIPE_TX, "document_id": PID}
    ctx = {"tenant_id": T, "user_id": "u2"}
    async def ok(conn, ctx, pid): return {"bank_txn_id": uuid4(), "journal_id": uuid4(), "journal_number": "MT-X"}
    monkeypatch.setattr(KP, "_posting_tx", ok)
    c = _C()
    h = run(KP.proses_setelah_setuju(c, ctx, ar))
    assert h["posted"] is True and h["journal"]["journal_number"] == "MT-X" and c.log == ["SAVEPOINT", "RELEASE"]
    async def gagal(conn, ctx, pid): raise HTTPException(409, detail={"code": "KAS_MINUS", "message": "saldo kas tidak cukup"})
    monkeypatch.setattr(KP, "_posting_tx", gagal)
    c = _C()
    h = run(KP.proses_setelah_setuju(c, ctx, ar))
    assert h["posted"] is False and h["code"] == "KAS_MINUS" and "ROLLBACK" in c.log
    assert any(isinstance(x, tuple) and x[0] == KP.SQL_CATAT and "AUTO_POST_GAGAL:KAS_MINUS" in x[1][1] for x in c.log)
    h = run(KP.proses_setelah_setuju(_C(flag=False), ctx, ar))                 # flag mati: tak memposting
    assert h == {"posted": False, "auto_post": False}


def test_buang_tx_pagar_status():
    assert "FOR UPDATE" in KP.SQL_TUNDA_AMBIL           # satu permintaan tak bisa diposting/dibuang bersamaan
    ctx = {"tenant_id": T, "user_id": "u1"}
    tunda = {"id": PID, "status": "menunggu"}
    with pytest.raises(HTTPException) as e:
        run(KP.buang_tx(_C(tunda=None), ctx, PID))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        run(KP.buang_tx(_C(tunda={"id": PID, "status": "diposting"}), ctx, PID))
    assert kode(e) == "TX_TUNDA_SUDAH_SELESAI"
    with pytest.raises(HTTPException) as e:
        run(KP.buang_tx(_C(tunda=tunda, terakhir={"id": uuid4(), "status": "pending"}), ctx, PID))
    assert kode(e) == "TX_MASIH_MENUNGGU"
    c = _C(tunda=tunda, terakhir={"id": uuid4(), "status": "approved"})
    assert run(KP.buang_tx(c, ctx, PID))["status"] == "dibuang"
    sqls = [x[0] for x in c.log if isinstance(x, tuple)]
    assert KP.SQL_GUGUR in sqls and KP.SQL_TUNDA_BUANG in sqls                 # approved lama gugur + permintaan dibuang
    c = _C(tunda=tunda, terakhir={"id": uuid4(), "status": "rejected"})
    run(KP.buang_tx(c, ctx, PID))
    assert KP.SQL_GUGUR not in [x[0] for x in c.log if isinstance(x, tuple)]


def test_posting_ulang_wajib_approved(monkeypatch):
    ctx = {"tenant_id": T, "user_id": "u1"}
    for st, kd in (("pending", "MENUNGGU_PERSETUJUAN"), ("rejected", "PERSETUJUAN_DITOLAK"), ("cancelled", "TX_BELUM_DISETUJUI")):
        with pytest.raises(HTTPException) as e:
            run(KP.posting_ulang_tx(_C(terakhir={"id": uuid4(), "status": st, "current_level": 1}), ctx, PID))
        assert kode(e) == kd
    with pytest.raises(HTTPException) as e:
        run(KP.posting_ulang_tx(_C(terakhir=None), ctx, PID))
    assert kode(e) == "TX_BELUM_DISETUJUI"
    async def ok(conn, ctx, pid): return {"bank_txn_id": uuid4(), "journal_id": uuid4(), "journal_number": "MT-Y"}
    monkeypatch.setattr(KP, "_posting_tx", ok)
    assert run(KP.posting_ulang_tx(_C(terakhir={"id": uuid4(), "status": "approved"}), ctx, PID))["journal_number"] == "MT-Y"


def test_pagar_satu_pintu_ada_di_penulis_dan_dilewati_hanya_oleh_posting_setelah_setuju():
    kt = (APP / "services" / "kasbank_tulis.py").read_text()
    w = kt.split("async def tulis_tx_manual")[1].split("\nasync def ")[0]
    assert "lewat_persetujuan: bool = False" in kt and "if not lewat_persetujuan:" in w and "await KP.pagar_langsung(conn, ctx[\"tenant_id\"], amount)" in w
    assert w.index("pagar_langsung") < w.index("INSERT INTO journal_entries")  # pagar SEBELUM penulisan apa pun
    kp = (APP / "services" / "kasbank_persetujuan.py").read_text()
    assert kp.count("lewat_persetujuan=True") == 1 and "KT.tulis_tx_manual(conn, ctx, row[\"bank_account_id\"], body, r, lewat_persetujuan=True)" in kp
    for berkas in APP.rglob("*.py"):                                           # tak ada pemanggil lain yang melewati pagar
        if berkas.name == "kasbank_persetujuan.py":
            continue
        assert "lewat_persetujuan=True" not in berkas.read_text(), berkas.name


def test_endpoint_manual_menahan_di_atas_ambang_dan_rute_baru_terdaftar():
    ba = (APP / "routers" / "bank_accounts.py").read_text()
    c = ba.split("async def create_manual_transaction")[1].split("async def list_pending_transactions")[0]
    assert c.index("KP.butuh(conn") < c.index("KT.tulis_tx_manual") and "if _wf is not None:\n                    _ap = await KP.ajukan_tx(conn, ctx, bank_account_id, body" in c
    from app.routers import bank_accounts as BA_
    rute = {(m, r.path) for r in BA_.router.routes for m in getattr(r, "methods", ())}
    base = "/{bank_account_id}/pending-transactions"
    assert ("GET", base) in rute and ("POST", base + "/{pending_id}/post") in rute and ("DELETE", base + "/{pending_id}") in rute
    inv = (APP.parent / "tests" / "unit" / "inventaris_rute_tulis.txt").read_text()
    assert "POST /api/bank-accounts/{bank_account_id}/pending-transactions/{pending_id}/post" in inv
    assert "DELETE /api/bank-accounts/{bank_account_id}/pending-transactions/{pending_id}" in inv


def test_approvals_mengenal_bank_transaction_dan_mengembalikan_hasil_posting():
    from app.schemas.approvals import CreateApprovalWorkflowRequest
    CreateApprovalWorkflowRequest(name="x", document_type="bank_transaction")
    ap = (APP / "routers" / "approvals.py").read_text()
    assert 'posting if ar["document_type"] in KP.TIPE_SEMUA else None' in ap


def test_migrasi_v526_tabel_baru_kosong_rls_dan_pembalik_gagal_keras():
    m = (APP.parents[1] / "migrations" / "V526__bank_transaction_pending.sql").read_text()
    for frag in ("CREATE TABLE bank_transaction_pending", "REFERENCES bank_accounts(id)", "CHECK (direction IN ('in','out'))", "CHECK (amount > 0)",
                 "CHECK (status IN ('menunggu','diposting','dibuang'))", "FORCE ROW LEVEL SECURITY", "UNIQUE (tenant_id, nomor)", "payload jsonb NOT NULL"):
        assert frag in m, frag
    assert not re.search(r"\b(ALTER TABLE (?!bank_transaction_pending)|UPDATE |DELETE |INSERT )", m)      # nol baris/tabel lama berubah
    rb = (APP.parents[1] / "migrations" / "V526__bank_transaction_pending_ROLLBACK.sql").read_text()
    assert "RAISE EXCEPTION" in rb and "DROP TABLE IF EXISTS bank_transaction_pending" in rb


def test_kode_galat_posting_terbaca_dari_galatberkode_dan_httpexception_dict(monkeypatch):
    """GalatBerkode = HTTPException(detail=STRING) + .code; dulu cabang HTTPException hanya membaca detail-dict -> kode selalu 'POSTING_GAGAL' (uji nyata C6b-6)."""
    from app.services.galat_berkode import GalatBerkode
    assert KP._kode_pesan(GalatBerkode(400, "KAS_MINUS", "kas tak cukup")) == ("KAS_MINUS", "kas tak cukup")
    assert KP._kode_pesan(HTTPException(409, detail={"code": "REKON_TERKUNCI", "message": "terkunci"})) == ("REKON_TERKUNCI", "terkunci")
    assert KP._kode_pesan(HTTPException(500, detail="x")) == (None, "x")
    ar = {"id": uuid4(), "document_type": KP.TIPE_TX, "document_id": PID}
    async def gagal(conn, ctx, pid): raise GalatBerkode(400, "KAS_MINUS", "kas tak cukup")
    monkeypatch.setattr(KP, "_posting_tx", gagal)
    c = _C()
    h = run(KP.proses_setelah_setuju(c, {"tenant_id": T, "user_id": "u2"}, ar))
    assert h["code"] == "KAS_MINUS" and any(isinstance(x, tuple) and x[0] == KP.SQL_CATAT and "AUTO_POST_GAGAL:KAS_MINUS" in x[1][1] for x in c.log)
    # C6a (transfer) memakai pembantu yang sama
    import app.routers.bank_transfers as BT_
    async def gagal_t(conn, ctx, tid): raise GalatBerkode(400, "KAS_MINUS", "kas tak cukup")
    monkeypatch.setattr(BT_, "_post_transfer", gagal_t)
    c = _C()
    h = run(KP.proses_setelah_setuju(c, {"tenant_id": T, "user_id": "u2"}, {"id": uuid4(), "document_type": KP.TIPE, "document_id": PID}))
    assert h["code"] == "KAS_MINUS"
