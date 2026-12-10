"""B1 (Kelas B, A10 BE4, 10 Des 2026): kasbon DIKEMBALIKAN tunai/transfer + HAPUS BUKU (pola Accurate). Flag gelap kasbon_kembali_v1 per usaha.

  Kembali   : Dr Kas/Bank / Cr Piutang Karyawan (EMPLOYEE_ADVANCE).   movement 'repayment' = -jumlah, cermin bank 'deposit' bila akun tertaut rekening.
  Hapus buku: Dr Beban (akun dipilih) / Cr Piutang Karyawan.            movement 'writeoff'  = -jumlah. Butuh izin SETUJU (bukan sekadar buat).
Aturan: jumlah <= sisa kasbon (sisa = employee_advance_balance, turunan jurnal/gerakan), dikunci per karyawan (advisory lock + FOR UPDATE baris kasbon),
sisa 0 -> status 'settled' (seperti potongan gaji), jurnal tak pernah dihapus (Law 2), periode terbuka (Law 5), kas minus tak relevan (uang MASUK).
SATU definisi aturan (rencana_*) dipakai rute tulis DAN pratinjau; penulis (tulis_*) dipanggil di transaksi PEMANGGIL. Tanpa migrasi di berkas ini:
movement_type 'repayment'/'writeoff' + source_type butuh migrasi V541 (menunggu MASTER/pemilik) -> flag HARUS tetap mati sampai V541 diterapkan."""
import uuid as uuid_module
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field

FLAG = "kasbon_kembali_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SRC_KEMBALI, SRC_HAPUS_BUKU = "EMPLOYEE_ADVANCE_REPAY", "EMPLOYEE_ADVANCE_WRITEOFF"
_SEN = Decimal("0.01")

KODE_MATI = "FITUR_KASBON_KEMBALI_MATI"
PESAN_MATI = "Fitur pengembalian kasbon belum diaktifkan untuk usaha ini."
KODE_MELEBIHI = "KASBON_KEMBALI_MELEBIHI_SISA"
KODE_LUNAS = "KASBON_SUDAH_LUNAS"
KODE_VOID = "KASBON_SUDAH_BATAL"
KODE_AKUN_KEMBALI = "KASBON_KEMBALI_BUKAN_KAS"
KODE_AKUN_BEBAN = "KASBON_HAPUS_BUKU_BUKAN_BEBAN"


class KembaliRequest(BaseModel):
    amount: Decimal = Field(..., gt=0, description="Jumlah yang dikembalikan karyawan (<= sisa kasbon)")
    repay_date: date
    destination_account_id: UUID = Field(..., description="Akun kas/bank penerima (CoA id)")
    notes: Optional[str] = None


class HapusBukuRequest(BaseModel):
    amount: Decimal = Field(..., gt=0, description="Jumlah yang dihapusbukukan (<= sisa kasbon)")
    writeoff_date: date
    expense_account_id: UUID = Field(..., description="Akun beban penampung kerugian (CoA id)")
    reason: str = Field(..., min_length=1, description="Alasan wajib")


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


def kalimat_melebihi(jumlah, sisa) -> str:
    from . import teks_galat as tg
    return f"Jumlah {tg.rp(jumlah)} melebihi sisa kasbon {tg.rp(sisa)}."


def _blok(code: str, status: int, message: str, detail=None) -> dict:
    return {"code": code, "status": status, "message": message, "detail": detail if detail is not None else {"code": code, "message": message}}


async def _dasar(conn, ctx, advance_id, jumlah: Decimal, tanggal, kunci: bool, blocks: list) -> Optional[dict]:
    """Bagian sama kembali + hapus buku: flag, kasbon ada (404 dinaikkan pemanggil lewat None), status, sisa, periode, akun Piutang Karyawan."""
    from ..routers.employee_advances import check_period_is_open
    from fastapi import HTTPException
    from .role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    tid = ctx["tenant_id"]
    if not await aktif(conn, tid):
        blocks.append(_blok(KODE_MATI, 400, PESAN_MATI))
    adv = await conn.fetchrow(
        "SELECT id, employee_id, principal, status, advance_number FROM employee_advances WHERE id = $1 AND tenant_id = $2"
        + (" FOR UPDATE" if kunci else ""), advance_id, tid)
    if not adv:
        return None
    from .pay_group_access import employee_in_scope
    if not await employee_in_scope(conn, tid, ctx["user_id"], adv["employee_id"]):
        return None
    sisa = Decimal(str(await conn.fetchval("SELECT employee_advance_balance($1)", advance_id) or 0))
    if adv["status"] == "void":
        blocks.append(_blok(KODE_VOID, 400, "Kasbon sudah dibatalkan."))
    elif adv["status"] == "settled" or sisa <= 0:
        blocks.append(_blok(KODE_LUNAS, 400, "Kasbon sudah lunas."))
    elif jumlah > sisa:
        blocks.append(_blok(KODE_MELEBIHI, 400, kalimat_melebihi(jumlah, sisa)))
    adv_acct = None
    try:
        adv_acct = await resolve_account_id_by_role(conn, tid, AccountRole.EMPLOYEE_ADVANCE)
    except AccountRoleUnmappedError:
        d = {"code": "ACCOUNT_DEFAULT_UNMAPPED",
             "message": "Akun Piutang Karyawan (kasbon) belum diatur untuk usaha ini. Atur dulu di Pengaturan Akun."}
        blocks.append(_blok(d["code"], 422, d["message"], d))
    try:
        await check_period_is_open(conn, tid, tanggal)
    except HTTPException as e:
        blocks.append(_blok("PERIOD_CLOSED", e.status_code, str(e.detail), e.detail))
    return {"adv": adv, "sisa": sisa, "adv_acct": adv_acct}


async def rencana_kembali(conn, ctx, advance_id, body: KembaliRequest, pratinjau: bool = False) -> Optional[dict]:
    """None = kasbon tak ditemukan (404 oleh pemanggil). Selain itu {'blocks': [...], ...}; nol tulisan."""
    from . import kasbon_sumber as KSB
    tid = ctx["tenant_id"]
    blocks: list = []
    jumlah = body.amount.quantize(_SEN, rounding=ROUND_HALF_UP)
    d = await _dasar(conn, ctx, advance_id, jumlah, body.repay_date, not pratinjau, blocks)
    if d is None:
        return None
    dest = await conn.fetchrow("SELECT id, name, account_code FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2",
                               body.destination_account_id, tid)
    if not dest:
        blocks.append(_blok("KASBON_KEMBALI_AKUN_TAK_ADA", 404, "Akun penerima (kas/bank) tidak ditemukan."))
    elif (await conn.fetchval(KSB.SQL_KAS_BANK, dest["id"], tid)) is not True:
        blocks.append(_blok(KODE_AKUN_KEMBALI, 422, "Akun penerima harus akun kas atau bank."))
    elif d["adv_acct"] and dest["id"] == d["adv_acct"]:
        blocks.append(_blok(KODE_AKUN_KEMBALI, 422, "Akun penerima tidak boleh sama dengan akun Piutang Karyawan."))
    rek = await conn.fetchrow("SELECT id, account_name FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2", dest["id"], tid) if dest else None
    return {"blocks": blocks, "jumlah": jumlah, "dest": dest, "rek": rek, **d}


async def rencana_hapus_buku(conn, ctx, advance_id, body: HapusBukuRequest, pratinjau: bool = False) -> Optional[dict]:
    tid = ctx["tenant_id"]
    blocks: list = []
    jumlah = body.amount.quantize(_SEN, rounding=ROUND_HALF_UP)
    d = await _dasar(conn, ctx, advance_id, jumlah, body.writeoff_date, not pratinjau, blocks)
    if d is None:
        return None
    beban = await conn.fetchrow(
        "SELECT id, name, account_code, account_type, is_header, is_active FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2",
        body.expense_account_id, tid)
    if not beban:
        blocks.append(_blok("KASBON_HAPUS_BUKU_AKUN_TAK_ADA", 404, "Akun beban tidak ditemukan."))
    elif beban["account_type"] != "EXPENSE" or beban["is_header"] or not beban["is_active"]:
        blocks.append(_blok(KODE_AKUN_BEBAN, 422, "Akun harus akun beban yang aktif (bukan akun induk)."))
    return {"blocks": blocks, "jumlah": jumlah, "beban": beban, **d}


async def _tulis_jurnal(conn, ctx, *, advance_id, tanggal, sumber: str, nomor_awalan: str, deskripsi: str,
                        akun_debit, memo_debit: str, adv_acct, jumlah: Decimal) -> tuple:
    jid = uuid_module.uuid4()
    jnum = f"{nomor_awalan}-{uuid_module.uuid4().hex[:8].upper()}"
    await conn.execute(
        """INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id,
                                        status, total_debit, total_credit, created_by)
           VALUES ($1,$2,$3,$4,$5,$6,$7,'DRAFT',$8,$8,$9)""",
        jid, ctx["tenant_id"], jnum, tanggal, deskripsi, sumber, advance_id, jumlah, ctx["user_id"])
    await conn.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,$5)",
                       uuid_module.uuid4(), jid, akun_debit, jumlah, memo_debit)
    await conn.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,$5)",
                       uuid_module.uuid4(), jid, adv_acct, jumlah, "Piutang Karyawan (kasbon) berkurang")
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)
    return jid, jnum


async def _gerakan_dan_status(conn, ctx, adv, jenis: str, jumlah: Decimal, jid, advance_id) -> Decimal:
    await conn.execute(
        """INSERT INTO employee_advance_movements (tenant_id, advance_id, employee_id, movement_type, amount, journal_id, created_by)
           VALUES ($1,$2,$3,$4,$5,$6,$7)""",
        ctx["tenant_id"], advance_id, adv["employee_id"], jenis, -jumlah, jid, ctx["user_id"])
    sisa = Decimal(str(await conn.fetchval("SELECT employee_advance_balance($1)", advance_id) or 0))
    if sisa <= 0:
        await conn.execute("UPDATE employee_advances SET status = 'settled' WHERE id = $1", advance_id)
    return sisa


async def tulis_kembali(conn, ctx, advance_id, body: KembaliRequest, r: dict) -> dict:
    from .bank_sync import create_bank_transaction_for_journal
    adv, jumlah, dest = r["adv"], r["jumlah"], r["dest"]
    jid, jnum = await _tulis_jurnal(conn, ctx, advance_id=advance_id, tanggal=body.repay_date, sumber=SRC_KEMBALI, nomor_awalan="KASBON-KEMBALI",
                                    deskripsi=f"Pengembalian kasbon{(' - ' + body.notes) if body.notes else ''}", akun_debit=dest["id"],
                                    memo_debit="Pengembalian kasbon", adv_acct=r["adv_acct"], jumlah=jumlah)
    if r["rek"]:  # akun tertaut rekening -> cermin uang MASUK (BankSync Rule 1/3), atomik dgn jurnal
        await create_bank_transaction_for_journal(
            conn, tenant_id=ctx["tenant_id"], bank_account_id=r["rek"]["id"], journal_id=jid, transaction_date=body.repay_date,
            transaction_type="deposit", amount=jumlah, reference_type="employee_advance", reference_id=advance_id,
            created_by=ctx["user_id"], reference_number=adv["advance_number"] or jnum, description=f"Pengembalian kasbon {adv['advance_number'] or ''}".strip(),
            payee_payer=None)
    sisa = await _gerakan_dan_status(conn, ctx, adv, "repayment", jumlah, jid, advance_id)
    return {"success": True, "advance_id": str(advance_id), "advance_number": adv["advance_number"], "amount": float(jumlah),
            "remaining_balance": float(sisa), "status": "settled" if sisa <= 0 else "active", "journal_id": str(jid), "journal_number": jnum}


async def tulis_hapus_buku(conn, ctx, advance_id, body: HapusBukuRequest, r: dict) -> dict:
    adv, jumlah, beban = r["adv"], r["jumlah"], r["beban"]
    jid, jnum = await _tulis_jurnal(conn, ctx, advance_id=advance_id, tanggal=body.writeoff_date, sumber=SRC_HAPUS_BUKU, nomor_awalan="KASBON-HB",
                                    deskripsi=f"Hapus buku kasbon: {body.reason}", akun_debit=beban["id"], memo_debit="Beban kasbon dihapusbukukan",
                                    adv_acct=r["adv_acct"], jumlah=jumlah)
    sisa = await _gerakan_dan_status(conn, ctx, adv, "writeoff", jumlah, jid, advance_id)
    return {"success": True, "advance_id": str(advance_id), "advance_number": adv["advance_number"], "amount": float(jumlah),
            "remaining_balance": float(sisa), "status": "settled" if sisa <= 0 else "active", "journal_id": str(jid), "journal_number": jnum}
