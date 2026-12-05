"""Jurnal DRAF: ubah (PUT) + riwayat + dokumen (BUG-526, 5 Des 2026; pola Accurate: draf boleh diubah, yang sudah diposting dikoreksi lewat pembalik).

FE lama memanggil PUT /api/journals/{id} yang tak pernah ada. Ubah HANYA jurnal MANUAL berstatus DRAFT (bukan pembalik): tanpa jurnal baru, tanpa efek buku
(draf belum dihitung); nomor jurnal tetap; pagar sama dengan buat (periode, akun lapisan turunan, seimbang oleh skema) + akun wajib milik tenant.
Law 34: riwayat hanya memuat yang tercatat."""
from typing import Optional
from uuid import UUID

from fastapi import HTTPException

from . import teks_galat as tg
from .biaya_riwayat import _dok, _tgl
from .pagar_akun_modul import pagar_akun_modul
from .so_riwayat import _Kumpul, _rp, _selesaikan, catat_riwayat

ENTITAS = "journal_entry"
PERISTIWA_UBAH = "JOURNAL_DRAFT_UBAH"

SQL_KUNCI = "SELECT id, journal_number, journal_date, status, source_type, reversal_of_id FROM journal_entries WHERE id = $1 AND tenant_id = $2 FOR UPDATE"
SQL_PERIODE = """SELECT id, status FROM fiscal_periods WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1"""
SQL_AKUN_SAH = "SELECT count(*) FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"
SQL_APPROVAL = """SELECT id, status FROM approval_requests WHERE tenant_id = $1 AND document_type = 'journal_entry' AND document_id = $2
ORDER BY requested_at DESC LIMIT 1"""
SQL_GUGUR = "UPDATE approval_requests SET status = 'cancelled', completed_at = NOW(), notes = $2 WHERE id = $1"
SQL_UBAH = """UPDATE journal_entries SET journal_date = $3, description = $4, total_debit = $5, total_credit = $6, period_id = $7, updated_at = NOW()
WHERE id = $1 AND tenant_id = $2 AND status = 'DRAFT'"""
SQL_HAPUS_BARIS = "DELETE FROM journal_lines WHERE journal_id = $1"
SQL_BARIS = "INSERT INTO journal_lines (journal_id, line_number, account_id, memo, debit, credit) VALUES ($1, $2, $3, $4, $5, $6)"
SQL_JURNAL = """SELECT je.id, je.journal_number, je.journal_date, je.description, je.status, je.source_type, je.source_id, je.total_debit,
       je.created_at, je.created_by, je.reversed_at, je.reversed_by_id, je.reversal_of_id, je.reversal_reason,
       rb.journal_number AS pembalik_nomor, rb.journal_date AS pembalik_tanggal, rb.total_debit AS pembalik_total, rb.created_by AS pembalik_oleh,
       rb.reversal_reason AS pembalik_alasan, ro.journal_number AS asal_nomor, ro.journal_date AS asal_tanggal, ro.total_debit AS asal_total
FROM journal_entries je
LEFT JOIN journal_entries rb ON rb.id = je.reversed_by_id AND rb.tenant_id = je.tenant_id
LEFT JOIN journal_entries ro ON ro.id = je.reversal_of_id AND ro.tenant_id = je.tenant_id
WHERE je.id = $1 AND je.tenant_id = $2"""
SQL_AUDIT_UBAH = """SELECT "createdAt" AS at, "userId" AS oleh FROM audit_logs WHERE tenant_id = $1 AND entity_type = 'journal_entry' AND entity_id = $2::uuid
AND "eventType" = 'JOURNAL_DRAFT_UBAH' ORDER BY "createdAt" """


def _tolak(status: int, kode: str, pesan: str):
    raise HTTPException(status_code=status, detail={"code": kode, "message": pesan})


def alasan_tak_bisa_ubah(b) -> Optional[str]:
    """SATU penentu untuk aksi_tersedia.ubah DAN PUT. None = boleh."""
    if b.get("status") != "DRAFT":
        return "Hanya jurnal draf yang bisa diubah; jurnal terposting dikoreksi dengan Balik jurnal."
    if (b.get("source_type") or "MANUAL") != "MANUAL" or b.get("reversal_of_id"):
        return "Draf ini dibuat modul lain; ubah dari dokumen asalnya."
    return None


async def _periode(conn, tid: str, tanggal):
    p = await conn.fetchrow(SQL_PERIODE, tid, tanggal)
    if p and p["status"] in ("CLOSED", "LOCKED"):
        raise HTTPException(status_code=403, detail=tg.periode_tertutup(None, p["status"]))
    return p


async def ubah(conn, ctx: dict, journal_id, body) -> None:
    """Wajib di dalam transaksi pemanggil. body = CreateJournalRequest (save_as_draft diabaikan: tetap draf)."""
    tid = ctx["tenant_id"]
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"MANUAL_POST:{journal_id}")   # kunci yang SAMA dengan posting
    j = await conn.fetchrow(SQL_KUNCI, journal_id, tid)
    if not j:
        _tolak(404, "JURNAL_TIDAK_ADA", "Jurnal tidak ditemukan.")
    alasan = alasan_tak_bisa_ubah(j)
    if alasan:
        _tolak(409, "JURNAL_BUKAN_DRAF" if j["status"] != "DRAFT" else "JURNAL_BUKAN_MANUAL", alasan)
    await _periode(conn, tid, j["journal_date"])
    periode = await _periode(conn, tid, body.entry_date)
    try:
        akun = [UUID(str(ln.account_id)) for ln in body.lines]
    except ValueError:
        _tolak(422, "AKUN_TIDAK_SAH", "Akun jurnal tidak dikenali.")
    if await conn.fetchval(SQL_AKUN_SAH, tid, list(set(akun))) != len(set(akun)):
        _tolak(422, "AKUN_TIDAK_SAH", "Akun jurnal tidak ditemukan di usaha ini.")
    await pagar_akun_modul(conn, tid, akun)
    ap = await conn.fetchrow(SQL_APPROVAL, tid, journal_id)
    if ap and ap["status"] == "pending":
        _tolak(409, "JURNAL_MENUNGGU_PERSETUJUAN", "Jurnal ini sedang menunggu persetujuan; batalkan pengajuannya dulu.")
    if ap and ap["status"] == "approved":
        await conn.execute(SQL_GUGUR, ap["id"], "GUGUR: draf jurnal diubah sesudah disetujui")
    debit = sum(ln.debit for ln in body.lines)
    kredit = sum(ln.credit for ln in body.lines)
    await conn.execute(SQL_HAPUS_BARIS, journal_id)
    for i, (ln, a) in enumerate(zip(body.lines, akun), 1):
        await conn.execute(SQL_BARIS, journal_id, i, a, ln.description, ln.debit, ln.credit)
    await conn.execute(SQL_UBAH, journal_id, tid, body.entry_date, body.description, debit, kredit, periode["id"] if periode else None)
    await catat_riwayat(conn, tid, ENTITAS, journal_id, j["journal_number"], PERISTIWA_UBAH, ctx.get("user_id"),
                        f"Draf jurnal {j['journal_number']} diubah ({_rp(debit)})")


async def riwayat(conn, tid: str, journal_id, limit: int = 200) -> Optional[dict]:
    j = await conn.fetchrow(SQL_JURNAL, journal_id, tid)
    if not j:
        return None
    n = j["journal_number"]
    k = _Kumpul()
    dibuat = f"Jurnal pembalik {n} dibuat untuk {j['asal_nomor']}" if j["reversal_of_id"] else f"Jurnal {n} {_rp(j['total_debit'])} dibuat"
    k.tambah(j["created_at"], "JURNAL_DIBUAT", dibuat, j["created_by"], "journal", j["id"], n)
    for r in await conn.fetch(SQL_AUDIT_UBAH, tid, journal_id):
        k.tambah(r["at"], "JURNAL_DRAF_DIUBAH", f"Draf jurnal {n} diubah", r["oleh"], "journal", j["id"], n)
    if j["reversed_by_id"]:
        alasan = f": {j['pembalik_alasan']}" if j["pembalik_alasan"] else ""
        k.tambah(j["reversed_at"], "JURNAL_DIBALIK", f"Jurnal {n} dibalik oleh {j['pembalik_nomor']}{alasan}", j["pembalik_oleh"],
                 "journal", j["reversed_by_id"], j["pembalik_nomor"])
    keluar, total = await _selesaikan(conn, tid, k, {}, {}, limit)
    return {"journal_id": str(j["id"]), "journal_number": n, "events": keluar, "total": total, "omitted": []}


def _dok_jurnal(id_, nomor, tanggal, jumlah, status) -> dict:
    d = _dok("journal", id_, nomor, tanggal, str(jumlah if jumlah is not None else 0), status, False)
    d["amount_text"] = _rp(jumlah or 0)
    return d


async def dokumen(conn, tid: str, journal_id) -> Optional[dict]:
    j = await conn.fetchrow(SQL_JURNAL, journal_id, tid)
    if not j:
        return None
    status = "draf" if j["status"] == "DRAFT" else ("pembalik" if j["reversal_of_id"] else "diposting")
    kel = [{"key": "jurnal", "label": "Jurnal", "docs": [_dok_jurnal(j["id"], j["journal_number"], j["journal_date"], j["total_debit"], status)]}]
    if j["reversal_of_id"] and j["asal_nomor"]:
        kel.append({"key": "asal", "label": "Jurnal asal", "docs": [_dok_jurnal(j["reversal_of_id"], j["asal_nomor"], j["asal_tanggal"], j["asal_total"], "diposting")]})
    if j["reversed_by_id"] and j["pembalik_nomor"]:
        kel.append({"key": "pembalik", "label": "Jurnal pembalik", "docs": [_dok_jurnal(j["reversed_by_id"], j["pembalik_nomor"], j["pembalik_tanggal"], j["pembalik_total"], "pembalik")]})
    return {"anchor": {"kind": "journal", "id": str(j["id"]), "number": j["journal_number"], "date": _tgl(j["journal_date"]),
                       "total": str(j["total_debit"] or 0), "total_text": _rp(j["total_debit"] or 0),
                       "source_type": (j["source_type"] or "MANUAL").lower(), "source_id": str(j["source_id"]) if j["source_id"] else None},
            "default": {"group": "jurnal", "index": 0}, "groups": kel}
