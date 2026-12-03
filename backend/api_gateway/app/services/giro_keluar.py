"""B1c GIRO KELUAR: bayar pemasok dengan giro mundur (putusan pemilik LANGSUNG 2 Des "GO B1" sisi Giro Diberikan/Hutang;
ikut Accurate: bank berkurang saat giro CAIR, bukan saat diberikan).

Jalur pembayaran keluar biasa (bill_payments_v2 + alokasi + jurnal BILL_PAYMENT, Law 29/31) dengan akun kredit diselesaikan
SERVER: Dr Hutang Usaha / Cr Giro Diberikan (peran CHEQUE_PAYABLE, LIABILITY). Akun giro tak tertaut bank_accounts -> tak ada
bank_transactions saat diberikan. Lembar cheques (issued, pending) ditautkan lewat reference_type='bill_payment', transaksi SAMA.
receipt_journal_id pada lembar issued = jurnal PENCATATAN giro (kolom bersama; tanpa migrasi).
Flag gelap aksipage_giro_v1: mati -> data giro ditolak 409. Metode 'giro' lama TANPA data giro = perilaku lama (kredit bank).
"""

from __future__ import annotations

from decimal import Decimal

from .galat_berkode import GalatBerkode
from .giro_penerimaan import FLAG

PERAN = "CHEQUE_PAYABLE"


def periksa_bentuk(payload) -> None:
    """MURNI: bentuk yang belum didukung giro keluar (tolak giro kelak membalik pembayaran utuh)."""
    if payload.source_type != "cash":
        raise GalatBerkode(400, "GIRO_SUMBER_TIDAK_SAH", "Giro tidak bisa digabung dengan pemakaian uang muka.")
    if payload.save_as_draft:
        raise GalatBerkode(400, "GIRO_TANPA_DRAF", "Pembayaran giro langsung dicatat; draf belum didukung.")
    for nilai, kode, pesan in ((payload.discount_amount, "GIRO_TANPA_POTONGAN", "Potongan pembelian belum didukung untuk giro."),
                               (payload.bank_fee_amount, "GIRO_TANPA_BIAYA_BANK", "Biaya bank belum didukung untuk giro."),
                               (payload.pph_amount, "GIRO_TANPA_PPH", "PPh dipotong belum didukung untuk giro.")):
        if Decimal(str(nilai or 0)) != 0:
            raise GalatBerkode(400, kode, pesan)
    if payload.pph_tax_code_id:
        raise GalatBerkode(400, "GIRO_TANPA_PPH", "PPh dipotong belum didukung untuk giro.")


def periksa_alokasi(alokasi: list, sisa_tak_teralokasi) -> None:
    if not alokasi:
        raise GalatBerkode(400, "GIRO_TANPA_FAKTUR", "Giro harus dialokasikan ke faktur pembelian.")
    if Decimal(str(sisa_tak_teralokasi)) != 0:
        raise GalatBerkode(400, "GIRO_LEBIH_BAYAR", "Nominal giro harus sama dengan total alokasi faktur pembelian.")


async def periksa_giro_keluar(conn, tenant_id: str, payload, tulis: bool = True) -> dict:
    """-> {"akun_id": CoA Giro Diberikan}. Satu-satunya tulisan: akun giro malas (tulis=True; pratinjau hanya membaca)."""
    from .giro_akun import akun_giro_ada, pastikan_akun_giro
    from .tenant_features import fitur_aktif

    if FLAG not in await fitur_aktif(conn, tenant_id):
        raise GalatBerkode(409, "GIRO_BELUM_AKTIF", "Pembayaran dengan giro belum diaktifkan untuk usaha ini.")
    periksa_bentuk(payload)
    akun_id = await (pastikan_akun_giro if tulis else akun_giro_ada)(conn, tenant_id, PERAN)
    akun = await conn.fetchrow(
        "SELECT id, account_type, is_header, is_active FROM chart_of_accounts WHERE tenant_id = $1 AND id = $2::uuid",
        tenant_id, akun_id,
    ) if akun_id else None
    if not akun or str(akun["account_type"] or "").upper() != "LIABILITY" or akun["is_header"] or not akun["is_active"]:
        raise GalatBerkode(409, "GIRO_AKUN_BELUM_DIATUR",
                           "Akun Giro Diberikan belum diatur di Daftar Akun. Pembayaran giro tidak dicatat.")
    nomor = payload.giro.nomor.strip()
    if await conn.fetchval("SELECT 1 FROM cheques WHERE tenant_id = $1 AND cheque_type = 'issued' AND cheque_number = $2",
                           tenant_id, nomor):
        raise GalatBerkode(409, "GIRO_NOMOR_TERPAKAI", f"Nomor giro {nomor} sudah tercatat.")
    return {"akun_id": str(akun["id"])}


async def catat_lembar_giro_keluar(conn, ctx: dict, payload, vendor_name: str, payment_id, payment_number: str,
                                   journal_id) -> str:
    """INSERT lembar giro issued pending tertaut pembayaran + jurnalnya (SESUDAH posting, transaksi pemanggil)."""
    if not journal_id:
        raise GalatBerkode(500, "GIRO_JURNAL_HILANG", "Jurnal pembayaran giro tidak terbentuk.")
    cid = await conn.fetchval(
        """INSERT INTO cheques (tenant_id, cheque_number, cheque_date, bank_name, cheque_type, amount, vendor_id, party_name,
                                reference_type, reference_id, reference_number, issued_date, status, receipt_journal_id,
                                notes, created_by)
           VALUES ($1, $2, $3, $4, 'issued', $5, $6::uuid, $7, 'bill_payment', $8, $9, $10, 'pending', $11, $12, $13)
           RETURNING id""",
        ctx["tenant_id"], payload.giro.nomor.strip(), payload.giro.tanggal_jatuh_tempo, payload.giro.bank, payload.total_amount,
        payload.vendor_id, vendor_name, payment_id, payment_number, payload.payment_date, journal_id, payload.notes,
        ctx.get("user_id"),
    )
    await conn.execute(
        """INSERT INTO cheque_status_history (cheque_id, old_status, new_status, changed_by, notes, journal_id)
           VALUES ($1, NULL, 'pending', $2, 'Giro diberikan', $3)""", cid, ctx.get("user_id"), journal_id)
    return str(cid)


async def batalkan_lembar_bila_void(conn, tid: str, payment_id) -> None:
    """Penulis void pembayaran keluar: lembar giro issued yang belum cair ikut 'cancelled' (yang cair diblok di rencana_batal_bayar)."""
    await conn.execute(
        """UPDATE cheques SET status = 'cancelled', updated_at = NOW() WHERE tenant_id = $1 AND reference_type = 'bill_payment'
           AND reference_id = $2::uuid AND cheque_type = 'issued' AND status = 'pending'""", tid, str(payment_id))
