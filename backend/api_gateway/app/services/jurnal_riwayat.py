"""Jurnal: riwayat + dokumen terkait (BUG-526 bagian baca, 5 Des 2026). BACA SAJA; Law 34: riwayat hanya memuat yang tercatat."""
from typing import Optional

from .biaya_riwayat import _dok, _tgl
from .so_riwayat import _Kumpul, _rp, _selesaikan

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
