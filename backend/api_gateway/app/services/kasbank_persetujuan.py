"""C6a persetujuan Transfer Bank (4 Des 2026; rancangan disetujui MASTER; GO migrasi pemilik tak terpakai: tanpa migrasi).
Pola Accurate/QBO-SAP: transaksi di atas ambang workflow persetujuan TERTAHAN (draf, tanpa jurnal) sampai disetujui bertingkat; flag per tenant
`kasbank_persetujuan_v1` (MATI = perilaku lama persis); tak ada workflow aktif yang memuat nilai = tak ada persetujuan.
Basis perilaku (DUGAAN, dokumentasi Accurate help.accurate.id: 'harus disetujui sebelum bisa disimpan/dilanjutkan prosesnya', sistem 'menahan proses'
sampai disetujui; TESTER belum bisa membuktikan live): persetujuan TERAKHIR langsung memproses (posting) dokumen lewat penulis yang sama; semua pagar
(kas minus, periode, kunci rekon C3) dievaluasi SAAT ITU; gagal pagar = request tetap approved, dokumen tetap draf, kode galat dicatat di notes.
Ubah AUTO_POST_SETELAH_SETUJU ke False bila TESTER membuktikan Accurate menunggu tombol Posting.
Pembuat tak boleh menyetujui permintaannya sendiri (pemisahan tugas). Nilai berubah sesudah disetujui -> persetujuan gugur."""
import json
import uuid
from decimal import Decimal

from fastapi import HTTPException

FLAG = "kasbank_persetujuan_v1"
TIPE = "bank_transfer"
TIPE_TX = "bank_transaction"   # C6b: Uang Masuk/Keluar tertahan (tabel bank_transaction_pending, V526)
TIPE_SEMUA = (TIPE, TIPE_TX)
AUTO_POST_SETELAH_SETUJU = True

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_WORKFLOW = """SELECT id, name FROM approval_workflows
WHERE tenant_id = $1 AND document_type = $2 AND is_active AND min_amount <= $3 AND (max_amount IS NULL OR $3 <= max_amount)
ORDER BY min_amount DESC LIMIT 1"""
SQL_LEVEL = "SELECT 1 FROM approval_levels WHERE workflow_id = $1 LIMIT 1"
SQL_TERAKHIR = """SELECT id, status, document_amount, current_level FROM approval_requests
WHERE tenant_id = $1 AND document_type = $2 AND document_id = $3 ORDER BY requested_at DESC LIMIT 1"""
SQL_BUAT = """INSERT INTO approval_requests (tenant_id, workflow_id, document_type, document_id, document_number, document_amount,
requested_by, current_level, status) VALUES ($1, $2, $3, $4, $5, $6, $7, 1, 'pending') RETURNING id"""
SQL_TUNDA_BUAT = """INSERT INTO bank_transaction_pending (id, tenant_id, nomor, bank_account_id, direction, transaction_date, amount, payload, created_by)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9)"""
SQL_TUNDA_AMBIL = """SELECT id, nomor, bank_account_id, direction, amount, payload, status, created_by FROM bank_transaction_pending
WHERE id = $1 AND tenant_id = $2 FOR UPDATE"""
SQL_TUNDA_POSTED = "UPDATE bank_transaction_pending SET status = 'diposting', bank_transaction_id = $2, posted_at = NOW() WHERE id = $1"
SQL_TUNDA_BUANG = "UPDATE bank_transaction_pending SET status = 'dibuang', dibuang_at = NOW() WHERE id = $1"
SQL_TUNDA_DAFTAR = """SELECT p.id, p.nomor, p.bank_account_id, p.direction, p.transaction_date, p.amount, p.status, p.bank_transaction_id, p.created_at,
       p.payload->>'description' AS description, r.id AS request_id, r.status AS approval_status, r.current_level
FROM bank_transaction_pending p
LEFT JOIN LATERAL (SELECT id, status, current_level FROM approval_requests
                   WHERE tenant_id = p.tenant_id AND document_type = 'bank_transaction' AND document_id = p.id
                   ORDER BY requested_at DESC LIMIT 1) r ON true
WHERE p.tenant_id = $1 AND p.bank_account_id = $2 AND ($3::text IS NULL OR p.status = $3) AND NOT (p.payload ? '_draf')
ORDER BY p.created_at DESC LIMIT 200"""
SQL_GUGUR = "UPDATE approval_requests SET status = 'cancelled', completed_at = NOW(), notes = $2 WHERE id = $1"
SQL_CATAT = "UPDATE approval_requests SET notes = COALESCE(notes || E'\\n', '') || $2 WHERE id = $1"

PESAN = {
    "BELUM_DIAJUKAN": "Transfer ini melewati batas persetujuan ({wf}). Ajukan persetujuan dulu sebelum diposting.",
    "MENUNGGU_PERSETUJUAN": "Transfer ini menunggu persetujuan (tingkat {lv}). Posting dilakukan setelah semua tingkat menyetujui.",
    "PERSETUJUAN_DITOLAK": "Pengajuan persetujuan transfer ini ditolak. Ubah transfer lalu ajukan ulang.",
    "PERSETUJUAN_GUGUR": "Nilai transfer berubah sesudah disetujui, jadi persetujuan gugur. Ajukan ulang.",
    "SUDAH_DIAJUKAN": "Transfer ini sudah diajukan dan masih menunggu persetujuan.",
    "WORKFLOW_TANPA_PENYETUJU": "Alur persetujuan '{wf}' belum punya tingkat penyetuju. Lengkapi alurnya dulu.",
    "TIDAK_PERLU_PERSETUJUAN": "Nilai transfer ini tidak memerlukan persetujuan.",
    "SETUJU_SENDIRI": "Anda tidak dapat menyetujui pengajuan Anda sendiri.",
    "TX_PERLU_PERSETUJUAN": "Uang Masuk/Keluar ini melewati batas persetujuan ({wf}). Buat lewat Uang Masuk/Keluar manual supaya diajukan; jurnal dibuat setelah disetujui.",
    "TX_TUNDA_TIDAK_ADA": "Pengajuan Uang Masuk/Keluar tidak ditemukan.",
    "TX_TUNDA_SUDAH_SELESAI": "Pengajuan ini sudah diposting atau dibuang.",
    "TX_BELUM_DISETUJUI": "Pengajuan ini belum disetujui semua tingkat, jadi belum bisa diposting.",
    "TX_MASIH_MENUNGGU": "Pengajuan ini masih menunggu persetujuan; batalkan pengajuannya dulu bila ingin membuang.",
}


def _kode_pesan(e) -> tuple:
    """(kode, pesan) dari galat posting. GalatBerkode = HTTPException dengan detail STRING dan kode di atribut `.code` (4 Des 2026: dulu kode hilang -> 'POSTING_GAGAL');
    HTTPException biasa dengan detail dict {code, message} tetap terbaca."""
    d = getattr(e, "detail", None)
    kode = getattr(e, "code", None) or (d.get("code") if isinstance(d, dict) else None)
    msg = d.get("message") if isinstance(d, dict) else (str(d) if d is not None else str(e))
    return kode, msg


def _tolak(kode: str, status: int = 409, bl=None, **fmt) -> None:
    pesan = PESAN[kode].format(**fmt)
    if bl is not None:
        bl.galat(kode, status, pesan)
        return
    raise HTTPException(status, detail={"code": kode, "message": pesan})


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def butuh(conn, tid: str, nilai, tipe: str = TIPE):
    """Workflow yang mewajibkan persetujuan utk nilai ini, atau None (flag mati / tak ada workflow aktif yang memuat nilai)."""
    if not await aktif(conn, tid):
        return None
    return await conn.fetchrow(SQL_WORKFLOW, tid, tipe, Decimal(str(nilai)))


async def ajukan(conn, ctx: dict, transfer_id, nomor, nilai, wf) -> dict:
    tid = ctx["tenant_id"]
    terakhir = await conn.fetchrow(SQL_TERAKHIR, tid, TIPE, transfer_id)
    if terakhir and terakhir["status"] == "pending":
        _tolak("SUDAH_DIAJUKAN")
    if not await conn.fetchval(SQL_LEVEL, wf["id"]):
        _tolak("WORKFLOW_TANPA_PENYETUJU", 400, wf=wf["name"])
    rid = await conn.fetchval(SQL_BUAT, tid, wf["id"], TIPE, transfer_id, nomor, Decimal(str(nilai)), ctx["user_id"])
    return {"request_id": str(rid), "status": "pending", "level": 1, "workflow": wf["name"]}


async def pagar_posting(conn, tid: str, transfer_id, nilai, bl=None) -> None:
    """Dipanggil di SETIAP jalur posting transfer. bl None = lempar 409 berkode; bl Blok = kumpulkan (pratinjau)."""
    wf = await butuh(conn, tid, nilai)
    if wf is None:
        return
    r = await conn.fetchrow(SQL_TERAKHIR, tid, TIPE, transfer_id)
    if r is None or r["status"] == "cancelled":
        return _tolak("BELUM_DIAJUKAN", bl=bl, wf=wf["name"])
    if r["status"] == "pending":
        return _tolak("MENUNGGU_PERSETUJUAN", bl=bl, lv=r["current_level"])
    if r["status"] == "rejected":
        return _tolak("PERSETUJUAN_DITOLAK", bl=bl)
    if Decimal(str(r["document_amount"])) != Decimal(str(nilai)):  # approved tapi nilai sudah berbeda
        if bl is None:
            await conn.execute(SQL_GUGUR, r["id"], "GUGUR: nilai transfer berubah sesudah disetujui")
        return _tolak("PERSETUJUAN_GUGUR", bl=bl)


def tolak_setuju_sendiri(ar, ctx: dict) -> None:
    """approvals.approve_request utk dokumen bank_transfer / bank_transaction: pembuat permintaan != penyetuju."""
    if ar["document_type"] in TIPE_SEMUA and ar["requested_by"] is not None and ar["requested_by"] == ctx["user_id"]:
        _tolak("SETUJU_SENDIRI", 403)


async def proses_setelah_setuju(conn, ctx: dict, ar) -> dict:
    """Persetujuan TERAKHIR utk bank_transfer: posting lewat _post_transfer (penulis yang sama) di SAVEPOINT; gagal pagar = request tetap approved,
    transfer tetap draf, kode galat dicatat. -> {'posted': bool, 'code'?: str, 'message'?: str}."""
    if ar["document_type"] not in TIPE_SEMUA or not AUTO_POST_SETELAH_SETUJU or not await aktif(conn, ctx["tenant_id"]):
        return {"posted": False, "auto_post": False}
    if ar["document_type"] == TIPE_TX:
        return await _proses_tx_setelah_setuju(conn, ctx, ar)
    from ..routers.bank_transfers import _post_transfer  # lokal: hindari impor melingkar
    try:
        async with conn.transaction():  # savepoint: kegagalan posting tak menggagalkan persetujuannya
            hasil = await _post_transfer(conn, ctx, ar["document_id"])
        return {"posted": True, "journal": {k: str(v) for k, v in (hasil or {}).items()}}
    except Exception as e:  # HTTPException / GalatBerkode (detail string + .code) / lainnya
        kode, msg = _kode_pesan(e)
    kode = kode or "POSTING_GAGAL"
    await conn.execute(SQL_CATAT, ar["id"], f"AUTO_POST_GAGAL:{kode}: {msg}")
    return {"posted": False, "code": kode, "message": msg}


# ───────────────────────── C6b: Uang Masuk/Keluar tertahan ─────────────────────────
async def ajukan_tx(conn, ctx: dict, ba_id, body, jumlah, wf) -> dict:
    """Simpan permintaan (payload) + buat pengajuan persetujuan. TANPA bank_transactions/jurnal sampai disetujui lalu diposting."""
    tid = ctx["tenant_id"]
    if not await conn.fetchval(SQL_LEVEL, wf["id"]):
        _tolak("WORKFLOW_TANPA_PENYETUJU", 400, wf=wf["name"])
    pid = uuid.uuid4()
    nomor = f"UMP-{pid.hex[:8].upper()}"
    nilai = Decimal(str(jumlah))
    await conn.execute(SQL_TUNDA_BUAT, pid, tid, nomor, ba_id, body.direction, body.transaction_date, nilai,
                       json.dumps(body.model_dump(mode="json")), ctx["user_id"])
    rid = await conn.fetchval(SQL_BUAT, tid, wf["id"], TIPE_TX, pid, nomor, nilai, ctx["user_id"])
    return {"pending_id": str(pid), "nomor": nomor, "request_id": str(rid), "status": "pending", "level": 1, "workflow": wf["name"]}


async def pagar_langsung(conn, tid: str, jumlah) -> None:
    """PAGAR SATU PINTU (dipanggil di KT.tulis_tx_manual): penulis Uang Masuk/Keluar mana pun (manual, Bank Feed catat, berulang, setoran) yang TIDAK
    datang dari posting-sesudah-persetujuan ditolak 409 bila nilainya melewati ambang workflow aktif. Flag mati / tak ada workflow = tak berlaku."""
    wf = await butuh(conn, tid, jumlah, TIPE_TX)
    if wf is not None:
        _tolak("TX_PERLU_PERSETUJUAN", wf=wf["name"])


async def _posting_tx(conn, ctx: dict, pid) -> dict:
    """Posting permintaan tertahan lewat penulis YANG SAMA (semua pagar dievaluasi SAAT INI: periode, kunci rekon, kas minus, akun lawan). Caller
    wajib memegang transaksi/savepoint. -> {'bank_txn_id','journal_id','journal_number'}."""
    from ..schemas.bank_accounts import CreateManualTransactionRequest
    from . import kasbank_tulis as KT
    row = await conn.fetchrow(SQL_TUNDA_AMBIL, pid, ctx["tenant_id"])
    if row is None:
        _tolak("TX_TUNDA_TIDAK_ADA", 404)
    if row["status"] != "menunggu":
        _tolak("TX_TUNDA_SUDAH_SELESAI")
    payload = row["payload"]
    body = CreateManualTransactionRequest(**(json.loads(payload) if isinstance(payload, str) else payload))
    await KT.kunci_tx_manual(conn, row["bank_account_id"])
    r = await KT.rencana_tx_manual(conn, ctx["tenant_id"], row["bank_account_id"], body, pratinjau=False)
    t = await KT.tulis_tx_manual(conn, ctx, row["bank_account_id"], body, r, lewat_persetujuan=True)
    await conn.execute(SQL_TUNDA_POSTED, pid, t["bank_txn_id"])
    return t


async def _proses_tx_setelah_setuju(conn, ctx: dict, ar) -> dict:
    """Persetujuan TERAKHIR bank_transaction: posting di SAVEPOINT; gagal pagar = request tetap approved, permintaan tetap 'menunggu', kode dicatat di
    notes (pengguna bisa memperbaiki penyebabnya lalu memanggil POST .../pending-transactions/{id}/post)."""
    try:
        async with conn.transaction():
            t = await _posting_tx(conn, ctx, ar["document_id"])
        return {"posted": True, "journal": {"bank_transaction_id": str(t["bank_txn_id"]), "journal_id": str(t["journal_id"]), "journal_number": t["journal_number"]}}
    except Exception as e:  # HTTPException / GalatBerkode (detail string + .code) / lainnya
        kode, msg = _kode_pesan(e)
    kode = kode or "POSTING_GAGAL"
    await conn.execute(SQL_CATAT, ar["id"], f"AUTO_POST_GAGAL:{kode}: {msg}")
    return {"posted": False, "code": kode, "message": msg}


async def posting_ulang_tx(conn, ctx: dict, pid) -> dict:
    """POST .../pending-transactions/{id}/post: ulangi posting permintaan yang SUDAH disetujui penuh tetapi posting otomatisnya gagal pagar."""
    r = await conn.fetchrow(SQL_TERAKHIR, ctx["tenant_id"], TIPE_TX, pid)
    if r is None:
        _tolak("TX_BELUM_DISETUJUI")
    if r["status"] == "pending":
        _tolak("MENUNGGU_PERSETUJUAN", lv=r["current_level"])
    if r["status"] == "rejected":
        _tolak("PERSETUJUAN_DITOLAK")
    if r["status"] != "approved":
        _tolak("TX_BELUM_DISETUJUI")
    return await _posting_tx(conn, ctx, pid)


async def buang_tx(conn, ctx: dict, pid) -> dict:
    """DELETE .../pending-transactions/{id}: buang permintaan yang BUKAN sedang menunggu persetujuan (ditolak / disetujui-tapi-gagal-posting / belum
    diajukan); yang masih 'pending' harus dibatalkan lewat approvals dulu. Request approved lama ikut cancelled."""
    row = await conn.fetchrow(SQL_TUNDA_AMBIL, pid, ctx["tenant_id"])
    if row is None:
        _tolak("TX_TUNDA_TIDAK_ADA", 404)
    if row["status"] != "menunggu":
        _tolak("TX_TUNDA_SUDAH_SELESAI")
    r = await conn.fetchrow(SQL_TERAKHIR, ctx["tenant_id"], TIPE_TX, pid)
    if r is not None and r["status"] == "pending":
        _tolak("TX_MASIH_MENUNGGU")
    if r is not None and r["status"] == "approved":
        await conn.execute(SQL_GUGUR, r["id"], "GUGUR: pengajuan dibuang")
    await conn.execute(SQL_TUNDA_BUANG, pid)
    return {"id": str(pid), "status": "dibuang"}
