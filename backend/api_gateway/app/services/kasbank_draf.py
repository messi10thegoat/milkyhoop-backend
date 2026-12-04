"""BUG-508 (4 Des 2026; pola Accurate "Simpan sebagai Draf"): Uang Masuk/Keluar disimpan TANPA jurnal/bank_transactions, diposting kemudian.
Transfer sudah punya draf sendiri (POST /bank-transfers auto_post=false). TANPA migrasi: memakai bank_transaction_pending (V526) dgn penanda payload
'_draf'; status tetap 'menunggu' (draf) -> 'diposting' | 'dibuang'. Draf tak pernah muncul di daftar pengajuan persetujuan, dan sebaliknya.
Posting lewat penulis yang SAMA (KT.rencana_tx_manual + tulis_tx_manual; semua pagar dievaluasi SAAT posting); di atas ambang persetujuan draf
berubah menjadi pengajuan (baris yang sama). Flag gelap per tenant `kasbank_draf_v1`."""
import json
import uuid
from decimal import Decimal

from . import akses_rekening as AR
from . import kasbank_persetujuan as KP
from . import kasbank_tulis as KT
from .galat_berkode import GalatBerkode

FLAG = "kasbank_draf_v1"
PENANDA = "_draf"

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_REKENING = "SELECT id, is_active FROM bank_accounts WHERE id = $1 AND tenant_id = $2"
SQL_DAFTAR = """SELECT id, nomor, direction, transaction_date, amount, payload->>'description' AS description, status, bank_transaction_id, created_at
FROM bank_transaction_pending WHERE tenant_id = $1 AND bank_account_id = $2 AND payload ? '_draf' AND status = $3 ORDER BY created_at DESC LIMIT 200"""
SQL_AMBIL = """SELECT id, nomor, bank_account_id, direction, amount, payload, status FROM bank_transaction_pending
WHERE id = $1 AND tenant_id = $2 AND bank_account_id = $3 AND payload ? '_draf' FOR UPDATE"""
SQL_LEPAS_DRAF = "UPDATE bank_transaction_pending SET payload = payload - '_draf', amount = $2 WHERE id = $1"

PESAN = {"DRAF_NONAKTIF": (403, "Fitur draf Uang Masuk/Keluar belum diaktifkan."),
         "DRAF_TIDAK_ADA": (404, "Draf tidak ditemukan."),
         "DRAF_SUDAH_SELESAI": (409, "Draf ini sudah diposting atau dibuang."),
         "REKENING_TIDAK_DITEMUKAN": (404, "Rekening tidak ditemukan di usaha ini."),
         "NILAI_KOSONG": (422, "Isi nominal dulu sebelum menyimpan draf.")}


def _tolak(kode: str):
    status, pesan = PESAN[kode]
    raise GalatBerkode(status, kode, pesan)


async def _pagar(conn, tid: str, ba_id) -> None:
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        _tolak("DRAF_NONAKTIF")
    if await conn.fetchrow(SQL_REKENING, ba_id, tid) is None:
        _tolak("REKENING_TIDAK_DITEMUKAN")
    await AR.wajib(conn, tid, [ba_id])


def nilai_draf(body) -> Decimal:
    """Nominal tampil di daftar draf (angka final dihitung server saat posting): amount, atau jumlah baris."""
    if body.amount:
        return Decimal(str(body.amount))
    return sum((Decimal(str(getattr(b, "amount", 0) or getattr(b, "jumlah", 0) or 0)) for b in (body.baris or [])), Decimal(0))


async def simpan(conn, ctx: dict, ba_id, body) -> dict:
    tid = ctx["tenant_id"]
    await _pagar(conn, tid, ba_id)
    nilai = nilai_draf(body)
    if nilai <= 0:
        _tolak("NILAI_KOSONG")
    pid = uuid.uuid4()
    nomor = f"DFT-{pid.hex[:8].upper()}"
    payload = {**body.model_dump(mode="json"), PENANDA: True}
    await conn.execute(KP.SQL_TUNDA_BUAT, pid, tid, nomor, ba_id, body.direction, body.transaction_date, nilai, json.dumps(payload), ctx["user_id"])
    return {"id": str(pid), "nomor": nomor, "status": "draf", "direction": body.direction, "amount": float(nilai),
            "transaction_date": body.transaction_date.isoformat(), "description": body.description}


async def daftar(conn, tid: str, ba_id, status: str = None) -> list:
    await _pagar(conn, tid, ba_id)
    st = {None: "menunggu", "draf": "menunggu"}.get(status, status)
    rows = await conn.fetch(SQL_DAFTAR, tid, ba_id, st)
    return [{"id": str(r["id"]), "nomor": r["nomor"], "direction": r["direction"], "transaction_date": r["transaction_date"].isoformat(),
             "amount": float(r["amount"]), "description": r["description"], "status": "draf" if r["status"] == "menunggu" else r["status"],
             "bank_transaction_id": str(r["bank_transaction_id"]) if r["bank_transaction_id"] else None,
             "created_at": r["created_at"].isoformat()} for r in rows]


async def _ambil(conn, tid: str, ba_id, pid):
    row = await conn.fetchrow(SQL_AMBIL, pid, tid, ba_id)
    if row is None:
        _tolak("DRAF_TIDAK_ADA")
    if row["status"] != "menunggu":
        _tolak("DRAF_SUDAH_SELESAI")
    return row


async def posting(conn, ctx: dict, ba_id, pid) -> dict:
    """Wajib di dalam transaksi pemanggil. -> {'status': 'diposting', ...jurnal} atau {'status': 'menunggu_persetujuan', 'approval': ...}."""
    from ..schemas.bank_accounts import CreateManualTransactionRequest
    tid = ctx["tenant_id"]
    await _pagar(conn, tid, ba_id)
    await KT.kunci_tx_manual(conn, ba_id)
    row = await _ambil(conn, tid, ba_id, pid)
    p = row["payload"]
    p = json.loads(p) if isinstance(p, str) else dict(p)
    p.pop(PENANDA, None)
    body = CreateManualTransactionRequest(**p)
    r = await KT.rencana_tx_manual(conn, tid, ba_id, body, pratinjau=False)
    jumlah = r.get("jumlah", body.amount)
    wf = await KP.butuh(conn, tid, jumlah, KP.TIPE_TX)
    if wf is not None:                       # di atas ambang: draf -> pengajuan (baris yang sama), tanpa jurnal
        if not await conn.fetchval(KP.SQL_LEVEL, wf["id"]):
            raise GalatBerkode(400, "WORKFLOW_TANPA_PENYETUJU", KP.PESAN["WORKFLOW_TANPA_PENYETUJU"].format(wf=wf["name"]))
        await conn.execute(SQL_LEPAS_DRAF, pid, Decimal(str(jumlah)))
        rid = await conn.fetchval(KP.SQL_BUAT, tid, wf["id"], KP.TIPE_TX, pid, row["nomor"], Decimal(str(jumlah)), ctx["user_id"])
        return {"status": "menunggu_persetujuan", "id": str(pid),
                "approval": {"pending_id": str(pid), "nomor": row["nomor"], "request_id": str(rid), "status": "pending", "level": 1, "workflow": wf["name"]}}
    t = await KT.tulis_tx_manual(conn, ctx, ba_id, body, r)
    await conn.execute(KP.SQL_TUNDA_POSTED, pid, t["bank_txn_id"])
    return {"status": "diposting", "id": str(pid), "bank_transaction_id": str(t["bank_txn_id"]), "journal_id": str(t["journal_id"]),
            "journal_number": t["journal_number"]}


async def buang(conn, ctx: dict, ba_id, pid) -> dict:
    tid = ctx["tenant_id"]
    await _pagar(conn, tid, ba_id)
    await _ambil(conn, tid, ba_id, pid)
    await conn.execute(KP.SQL_TUNDA_BUANG, pid)
    return {"id": str(pid), "status": "dibuang"}
