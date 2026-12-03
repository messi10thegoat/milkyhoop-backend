"""C6a persetujuan Transfer Bank (4 Des 2026; rancangan disetujui MASTER; GO migrasi pemilik tak terpakai: tanpa migrasi).
Pola Accurate/QBO-SAP: transaksi di atas ambang workflow persetujuan TERTAHAN (draf, tanpa jurnal) sampai disetujui bertingkat; flag per tenant
`kasbank_persetujuan_v1` (MATI = perilaku lama persis); tak ada workflow aktif yang memuat nilai = tak ada persetujuan.
Basis perilaku (DUGAAN, dokumentasi Accurate help.accurate.id: 'harus disetujui sebelum bisa disimpan/dilanjutkan prosesnya', sistem 'menahan proses'
sampai disetujui; TESTER belum bisa membuktikan live): persetujuan TERAKHIR langsung memproses (posting) dokumen lewat penulis yang sama; semua pagar
(kas minus, periode, kunci rekon C3) dievaluasi SAAT ITU; gagal pagar = request tetap approved, dokumen tetap draf, kode galat dicatat di notes.
Ubah AUTO_POST_SETELAH_SETUJU ke False bila TESTER membuktikan Accurate menunggu tombol Posting.
Pembuat tak boleh menyetujui permintaannya sendiri (pemisahan tugas). Nilai berubah sesudah disetujui -> persetujuan gugur."""
from decimal import Decimal

from fastapi import HTTPException

FLAG = "kasbank_persetujuan_v1"
TIPE = "bank_transfer"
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
}


def _tolak(kode: str, status: int = 409, bl=None, **fmt) -> None:
    pesan = PESAN[kode].format(**fmt)
    if bl is not None:
        bl.galat(kode, status, pesan)
        return
    raise HTTPException(status, detail={"code": kode, "message": pesan})


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def butuh(conn, tid: str, nilai):
    """Workflow yang mewajibkan persetujuan utk nilai ini, atau None (flag mati / tak ada workflow aktif yang memuat nilai)."""
    if not await aktif(conn, tid):
        return None
    return await conn.fetchrow(SQL_WORKFLOW, tid, TIPE, Decimal(str(nilai)))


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
    """approvals.approve_request utk dokumen bank_transfer: pembuat permintaan != penyetuju."""
    if ar["document_type"] == TIPE and ar["requested_by"] is not None and ar["requested_by"] == ctx["user_id"]:
        _tolak("SETUJU_SENDIRI", 403)


async def proses_setelah_setuju(conn, ctx: dict, ar) -> dict:
    """Persetujuan TERAKHIR utk bank_transfer: posting lewat _post_transfer (penulis yang sama) di SAVEPOINT; gagal pagar = request tetap approved,
    transfer tetap draf, kode galat dicatat. -> {'posted': bool, 'code'?: str, 'message'?: str}."""
    if ar["document_type"] != TIPE or not AUTO_POST_SETELAH_SETUJU or not await aktif(conn, ctx["tenant_id"]):
        return {"posted": False, "auto_post": False}
    from ..routers.bank_transfers import _post_transfer  # lokal: hindari impor melingkar
    try:
        async with conn.transaction():  # savepoint: kegagalan posting tak menggagalkan persetujuannya
            hasil = await _post_transfer(conn, ctx, ar["document_id"])
        return {"posted": True, "journal": {k: str(v) for k, v in (hasil or {}).items()}}
    except HTTPException as e:
        kode = e.detail.get("code") if isinstance(e.detail, dict) else None
        msg = e.detail.get("message") if isinstance(e.detail, dict) else str(e.detail)
    except Exception as e:  # GalatBerkode dst. (punya .code/.detail)
        kode, msg = getattr(e, "code", None), str(getattr(e, "detail", e))
    kode = kode or "POSTING_GAGAL"
    await conn.execute(SQL_CATAT, ar["id"], f"AUTO_POST_GAGAL:{kode}: {msg}")
    return {"posted": False, "code": kode, "message": msg}
