"""Cermin mutasi bank untuk pembayaran gaji / setoran PPh 21 / BPJS (5 Des 2026; paritas Biaya & Gaji butir teratas).

Dulu pembayaran gaji hanya menulis jurnal: di buku bank tak ada baris bank_transactions, jadi tak bisa direkonsiliasi / dicocokkan
(Accurate: pembayaran gaji tampil di mutasi rekening). Pola SAMA dengan kasbon (bank_sync, FIX_R9_KASBON_MIRROR): tiap kaki KREDIT yang
akun CoA-nya tertaut rekening = satu mutasi keluar, jurnal yang sama, transaksi yang sama. Jurnal TIDAK berubah.
Flag gelap gaji_mutasi_bank_v1 hanya menjaga PEMBUATAN cermin; pembalikan saat void mengikuti cermin yang ADA (flag boleh sudah mati).
Pembayaran lama tanpa cermin tidak diisi mundur (perlu putusan pemilik)."""
from decimal import Decimal
from uuid import UUID

from .bank_sync import create_bank_transaction_for_journal, create_reversal_bank_transaction

FLAG = "gaji_mutasi_bank_v1"
REFERENSI = "payroll_payment"
KETERANGAN = {"salary": "Pembayaran gaji", "pph21": "Setoran PPh 21", "bpjs": "Setoran BPJS"}

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_REKENING = "SELECT id FROM bank_accounts WHERE tenant_id = $1 AND coa_id = $2 ORDER BY created_at LIMIT 1"
SQL_CERMIN = "SELECT id FROM bank_transactions WHERE tenant_id = $1 AND journal_id = $2 ORDER BY created_at, id"


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def buat(conn, tid: str, user_id, *, payment_id, jenis: str, journal_id, nomor_jurnal: str, tanggal, kaki_kredit) -> int:
    """kaki_kredit = [(coa_id, jumlah, memo)] persis yang ditulis ke journal_lines. Dipanggil DI DALAM transaksi posting."""
    if not await aktif(conn, tid):
        return 0
    n = 0
    coa = [str(c) for c, _, _ in kaki_kredit]
    for coa_id, jumlah, memo in kaki_kredit:
        if coa.count(str(coa_id)) > 1:
            # transfer dan tunai menunjuk akun yang SAMA: register menggabung mutasi x baris jurnal (CoA sama) sehingga cermin akan
            # tampil ganda -> tanpa cermin; baris tetap tampil sekali per jurnal ("jurnal_lawan") seperti sebelum fitur ini.
            continue
        ba = await conn.fetchval(SQL_REKENING, tid, coa_id)
        if ba is None or not jumlah:
            continue
        await create_bank_transaction_for_journal(
            conn, tenant_id=tid, bank_account_id=ba, journal_id=journal_id, transaction_date=tanggal,
            transaction_type="payment_made", amount=-Decimal(str(jumlah)), reference_type=REFERENSI, reference_id=payment_id,
            created_by=user_id, reference_number=nomor_jurnal, description=memo or KETERANGAN.get(jenis, "Pembayaran gaji"))
        n += 1
    return n


async def balik(conn, tid: str, user_id, journal_asal, journal_pembalik) -> int:
    """Void: tiap cermin pada jurnal asal WAJIB bercermin balik (BankSync Rule 3). Tanpa cermin = tak ada yang ditulis."""
    baris = await conn.fetch(SQL_CERMIN, tid, journal_asal if isinstance(journal_asal, UUID) else UUID(str(journal_asal)))
    for b in baris:
        await create_reversal_bank_transaction(conn, tenant_id=tid, original_bank_transaction_id=b["id"],
                                               reversal_journal_id=journal_pembalik, created_by=user_id, description_prefix="[VOID]")
    return len(baris)
