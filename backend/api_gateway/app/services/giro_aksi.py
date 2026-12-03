"""B1b GIRO: CAIRKAN dan TOLAK giro penerimaan B1a (putusan pemilik LANGSUNG 2 Des "GO B1", GO MASTER 3 Des; ikut Accurate).

Hanya lembar giro B1a (cheques.reference_type='payment_receipt', tertaut receive_payments bermetode giro). Lembar lama tetap
terkunci 409 di jalur cheques.py lama.
- CAIRKAN (pending -> cleared): Dr Bank (rekening pilihan) / Cr Giro Diterima (akun Dr penerimaan asal), source CHEQUE_DEPOSIT,
  + bank_transactions setoran (BankSync Rule 1), satu transaksi, kunci CHEQUE_CAIR:{id}.
- TOLAK (pending -> bounced): MEMBATALKAN penerimaan asal lewat penulis void yang ADA (receive_payments._tulis_void_pembayaran:
  jurnal pembalik semua baris, faktur terbuka lagi lewat compute_ar_outstanding) -- tak ada jalur K/D Piutang baru. Kunci
  RECEIVE_PAYMENT_VOID:{rp} (kunci yang sama dengan /void).
- Giro yang sudah CAIR tak bisa ditolak / dibatalkan lewat penerimaan (GIRO_SUDAH_CAIR).
Penentu (rencana_*) dipakai penulis DAN pratinjau (kunci=False, transaksi READ ONLY, nol tulisan).
"""

from __future__ import annotations

from decimal import Decimal

from . import teks_galat as tg
from .galat_berkode import GalatBerkode


def _blok(kode: str, status: int, pesan: str) -> dict:
    return {"code": kode, "status": status, "detail": pesan}


async def _lembar(conn, tid: str, cheque_id, kunci: bool):
    c = await conn.fetchrow(
        "SELECT * FROM cheques WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""), cheque_id, tid)
    if not c:
        raise GalatBerkode(404, "GIRO_TIDAK_ADA", "Giro tidak ditemukan.")
    return c


async def _penerimaan_asal(conn, tid: str, c) -> dict | None:
    if c["cheque_type"] != "received" or c["reference_type"] != "payment_receipt" or not c["reference_id"]:
        return None
    return await conn.fetchrow(
        """SELECT id, payment_number, status, payment_method, bank_account_id, journal_id, customer_name
           FROM receive_payments WHERE id = $1 AND tenant_id = $2""", c["reference_id"], tid)


async def rencana_cair(conn, ctx: dict, cheque_id, bank_account_id, tanggal, kunci: bool = True) -> dict:
    tid = ctx["tenant_id"]
    c = await _lembar(conn, tid, cheque_id, kunci)
    rp = await _penerimaan_asal(conn, tid, c)
    blocks = []
    if rp is None or rp["payment_method"] != "giro":
        blocks.append(_blok("GIRO_JALUR_LAMA", 409, "Giro ini tercatat lewat jalur lama dan belum bisa dicairkan di sini."))
    elif c["status"] != "pending":
        blocks.append(_blok("GIRO_STATUS_TIDAK_SAH", 409, f"Giro berstatus {c['status']}; hanya giro belum cair yang bisa dicairkan."))
    elif rp["status"] != "posted" or not rp["journal_id"]:
        blocks.append(_blok("GIRO_PENERIMAAN_TIDAK_AKTIF", 409, f"Penerimaan {rp['payment_number']} sudah tidak aktif."))
    if c["received_date"] and tanggal < c["received_date"]:
        blocks.append(_blok("GIRO_TANGGAL_SEBELUM_TERIMA", 422, "Tanggal cair tidak boleh sebelum tanggal giro diterima."))
    bank = await conn.fetchrow(
        """SELECT ba.id, ba.account_name, ba.coa_id, ca.account_type FROM bank_accounts ba
           JOIN chart_of_accounts ca ON ca.id = ba.coa_id AND ca.tenant_id = ba.tenant_id
           WHERE ba.id = $1 AND ba.tenant_id = $2 AND ba.is_active""", bank_account_id, tid)
    if not bank or str(bank["account_type"] or "").upper() != "ASSET":
        blocks.append(_blok("GIRO_REKENING_TIDAK_SAH", 422, "Rekening tujuan pencairan tidak ditemukan atau tidak aktif."))
    return {"cheque": c, "penerimaan": rp, "bank": bank, "tanggal": tanggal, "blocks": blocks,
            "baris": baris_cair(Decimal(str(c["amount"])), bank["coa_id"] if bank else None,
                                rp["bank_account_id"] if rp else None, c["cheque_number"])}


def peringatan_cair(c, tanggal) -> list:
    """MURNI (paritas: Accurate tak punya alur cair; pola SAP = peringatan, bukan blok). cheque_date = jatuh tempo giro."""
    if c["cheque_date"] and tanggal < c["cheque_date"]:
        return [{"code": "GIRO_CAIR_SEBELUM_JATUH_TEMPO",
                 "message": f"Tanggal cair {tg.tanggal_pendek(tanggal)} sebelum jatuh tempo giro {tg.tanggal_pendek(c['cheque_date'])}; "
                            "bank biasanya menolak giro sebelum jatuh tempo."}]
    return []


def baris_cair(nominal: Decimal, akun_bank, akun_giro, nomor: str) -> list:
    """MURNI: Dr Bank / Cr Giro Diterima sebesar nominal giro (dipakai penulis & pratinjau)."""
    return [{"account_id": akun_bank, "debit": nominal, "credit": 0, "memo": f"Pencairan giro {nomor}"},
            {"account_id": akun_giro, "debit": 0, "credit": nominal, "memo": f"Pencairan giro {nomor}"}]


async def tulis_cair(conn, ctx: dict, r: dict, buat_jurnal, buat_mutasi_bank) -> dict:
    c, bank = r["cheque"], r["bank"]
    jid = await buat_jurnal(conn, ctx["tenant_id"], r["tanggal"], f"Pencairan giro {c['cheque_number']} - {c['party_name'] or ''}",
                            "CHEQUE_DEPOSIT", c["id"], r["baris"], ctx["user_id"])
    await buat_mutasi_bank(conn, tenant_id=ctx["tenant_id"], bank_account_id=bank["id"], journal_id=jid,
                           transaction_date=r["tanggal"], transaction_type="deposit", amount=c["amount"],
                           reference_type="CHEQUE_DEPOSIT", reference_id=c["id"], reference_number=c["cheque_number"],
                           description=f"Pencairan giro {c['cheque_number']}", payee_payer=c["party_name"],
                           created_by=ctx["user_id"])
    await conn.execute(
        """UPDATE cheques SET status = 'cleared', bank_account_id = $2, deposited_date = $3, cleared_date = $3,
                  deposit_journal_id = $4, clear_journal_id = $4, updated_at = NOW() WHERE id = $1""",
        c["id"], bank["id"], r["tanggal"], jid)
    return {"id": str(c["id"]), "status": "cleared", "journal_id": str(jid), "bank_account": bank["account_name"]}


async def rencana_tolak(conn, ctx: dict, cheque_id, alasan: str, kunci: bool = True) -> dict:
    tid = ctx["tenant_id"]
    c = await _lembar(conn, tid, cheque_id, kunci)
    rp = await _penerimaan_asal(conn, tid, c)
    blocks = []
    if not (alasan or "").strip():
        blocks.append(_blok("GIRO_ALASAN_WAJIB", 422, "Alasan penolakan giro wajib diisi."))
    if rp is None or rp["payment_method"] != "giro":
        blocks.append(_blok("GIRO_JALUR_LAMA", 409, "Giro ini tercatat lewat jalur lama dan belum bisa ditolak di sini."))
    elif c["status"] == "cleared":
        blocks.append(_blok("GIRO_SUDAH_CAIR", 409, "Giro sudah dicairkan; tidak bisa ditolak."))
    elif c["status"] != "pending":
        blocks.append(_blok("GIRO_STATUS_TIDAK_SAH", 409, f"Giro berstatus {c['status']}; hanya giro belum cair yang bisa ditolak."))
    return {"cheque": c, "penerimaan": rp, "alasan": (alasan or "").strip(), "blocks": blocks}


async def tandai_tolak(conn, c, alasan: str, tanggal, jurnal_pembalik) -> None:
    await conn.execute(
        """UPDATE cheques SET status = 'bounced', bounced_date = $2, bounce_reason = $3, bounce_journal_id = $4,
                  updated_at = NOW() WHERE id = $1""", c["id"], tanggal, alasan, jurnal_pembalik)


async def blok_void_penerimaan_giro(conn, tid: str, payment_id) -> dict | None:
    """Dipakai penentu void penerimaan: giro tertaut yang sudah cair -> blok (Giro Diterima tak boleh minus)."""
    st = await conn.fetchval(
        """SELECT status FROM cheques WHERE tenant_id = $1 AND reference_type = 'payment_receipt' AND reference_id = $2
           AND cheque_type = 'received'""", tid, payment_id)
    if st == "cleared":
        return _blok("GIRO_SUDAH_CAIR", 409, "Penerimaan ini dibayar dengan giro yang sudah dicairkan; tidak bisa dibatalkan.")
    return None


async def batalkan_lembar_bila_void(conn, tid: str, payment_id) -> None:
    """Penulis void penerimaan: lembar giro pending ikut 'cancelled' (tolak menimpanya jadi 'bounced' sesudahnya)."""
    await conn.execute(
        """UPDATE cheques SET status = 'cancelled', updated_at = NOW() WHERE tenant_id = $1 AND reference_type = 'payment_receipt'
           AND reference_id = $2 AND cheque_type = 'received' AND status = 'pending'""", tid, payment_id)


def aksi_tersedia(c, metode_penerimaan, flag_nyala: bool) -> dict:
    """MURNI, bentuk baku AksiTersediaPeta (schemas/aksi_tersedia): {} untuk lembar lama / flag mati / bukan giro penerimaan;
    lembar B1a -> {"cairkan": .., "tolak": ..} dengan alasan server bila tak tersedia."""
    from ..schemas.aksi_tersedia import aksi
    if (not flag_nyala or c["cheque_type"] != "received" or c["reference_type"] != "payment_receipt"
            or metode_penerimaan != "giro"):
        return {}
    st = c["status"]
    if st == "pending":
        return {"cairkan": aksi(True, None), "tolak": aksi(True, None)}
    sudah = {"cleared": "Giro sudah dicairkan.", "bounced": "Giro sudah ditolak.", "cancelled": "Penerimaan giro sudah dibatalkan."}
    alasan = sudah.get(st, f"Giro berstatus {st}.")
    return {"cairkan": aksi(False, alasan), "tolak": aksi(False, alasan)}


async def info_penerimaan(conn, tid: str, c) -> dict | None:
    """Penerimaan asal lembar B1a + nomor faktur teralokasi (baca saja)."""
    if c["reference_type"] != "payment_receipt" or not c["reference_id"]:
        return None
    rp = await conn.fetchrow("SELECT id, payment_number, status, payment_method FROM receive_payments WHERE id = $1 AND tenant_id = $2",
                             c["reference_id"], tid)
    if not rp:
        return None
    fk = await conn.fetch("""SELECT invoice_id, invoice_number FROM receive_payment_allocations
                             WHERE payment_id = $1 AND tenant_id = $2 ORDER BY created_at""", rp["id"], tid)
    return {"id": str(rp["id"]), "payment_number": rp["payment_number"], "status": rp["status"],
            "payment_method": rp["payment_method"],
            "invoices": [{"invoice_id": str(f["invoice_id"]), "invoice_number": f["invoice_number"]} for f in fk]}
