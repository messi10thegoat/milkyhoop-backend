"""B1a GIRO sebagai METODE BAYAR penerimaan pelanggan (V522; putusan pemilik LANGSUNG 2 Des "GO B1" + GO MASTER 3 Des, ikut Accurate).

Giro mundur yang diterima MELUNASI faktur lewat jalur penerimaan biasa (receive_payments + alokasi + jurnal RECEIVE_PAYMENT,
Law 29/31 Gate 4): Dr Giro Diterima (peran CHEQUE_RECEIVABLE) / Cr Piutang. Akun Dr diselesaikan SERVER, bukan pilihan klien.
Akun giro tidak tertaut bank_accounts -> tak ada bank_transactions (uang belum di bank; pencairan = B1b: Dr Bank / Cr Giro Diterima).
Lembar giro (cheques, status pending) ditautkan ke penerimaan lewat reference_type='payment_receipt' + reference_id, transaksi SAMA.
Flag gelap aksipage_giro_v1: mati -> metode giro ditolak 409 (perilaku lama utuh).
"""

from __future__ import annotations

from decimal import Decimal

from .galat_berkode import GalatBerkode

FLAG = "aksipage_giro_v1"


async def periksa_giro(conn, tenant_id: str, body, tulis: bool = True) -> dict:
    """Prasyarat metode giro -> {"akun_id": CoA Giro Diterima}. Galat berkode. Satu-satunya tulisan: akun giro malas (tulis=True)."""
    from .tenant_features import fitur_aktif

    if FLAG not in await fitur_aktif(conn, tenant_id):
        raise GalatBerkode(409, "GIRO_BELUM_AKTIF", "Penerimaan dengan giro belum diaktifkan untuk usaha ini.")
    if body.source_type != "cash":
        raise GalatBerkode(400, "GIRO_SUMBER_TIDAK_SAH", "Giro tidak bisa digabung dengan pemakaian uang muka.")
    if body.save_as_draft:
        raise GalatBerkode(400, "GIRO_TANPA_DRAF", "Penerimaan giro langsung dicatat; draf belum didukung.")
    if Decimal(str(body.discount_amount or 0)) != 0:
        raise GalatBerkode(400, "GIRO_TANPA_POTONGAN", "Potongan pelunasan belum didukung untuk giro.")
    from .giro_akun import akun_giro_ada, pastikan_akun_giro

    # akun dibuat MALAS (V522 skema saja): jalur tulis membuat bila belum ada; pratinjau (readonly) hanya membaca
    akun_id = await (pastikan_akun_giro if tulis else akun_giro_ada)(conn, tenant_id, "CHEQUE_RECEIVABLE")
    akun = await conn.fetchrow(
        "SELECT id, account_type, is_header, is_active FROM chart_of_accounts WHERE tenant_id = $1 AND id = $2::uuid",
        tenant_id, akun_id,
    ) if akun_id else None
    if not akun or str(akun["account_type"] or "").upper() != "ASSET" or akun["is_header"] or not akun["is_active"]:
        raise GalatBerkode(409, "GIRO_AKUN_BELUM_DIATUR",
                           "Akun Giro Diterima belum diatur di Daftar Akun. Penerimaan giro tidak dicatat.")
    ada = await conn.fetchval(
        "SELECT 1 FROM cheques WHERE tenant_id = $1 AND cheque_type = 'received' AND cheque_number = $2",
        tenant_id, body.giro.nomor.strip(),
    )
    if ada:
        raise GalatBerkode(409, "GIRO_NOMOR_TERPAKAI", f"Nomor giro {body.giro.nomor.strip()} sudah tercatat.")
    return {"akun_id": str(akun["id"])}


def periksa_alokasi_giro(alokasi: list, sisa_tak_teralokasi) -> None:
    """Giro wajib melunasi faktur persis: minimal satu alokasi, tanpa lebih bayar (tolak giro kelak membalik penerimaan utuh)."""
    if not alokasi:
        raise GalatBerkode(400, "GIRO_TANPA_FAKTUR", "Giro harus dialokasikan ke faktur.")
    if Decimal(str(sisa_tak_teralokasi)) != 0:
        raise GalatBerkode(400, "GIRO_LEBIH_BAYAR", "Nominal giro harus sama dengan total alokasi faktur.")


async def catat_lembar_giro(conn, ctx: dict, body, payment_id, payment_number: str, journal_id) -> str:
    """INSERT lembar giro pending yang ditautkan ke penerimaan + jurnalnya (dipanggil SESUDAH posting, transaksi pemanggil)."""
    if not journal_id:
        raise GalatBerkode(500, "GIRO_JURNAL_HILANG", "Jurnal penerimaan giro tidak terbentuk.")
    cid = await conn.fetchval(
        """INSERT INTO cheques (tenant_id, cheque_number, cheque_date, bank_name, cheque_type, amount, customer_id, party_name,
                                reference_type, reference_id, reference_number, received_date, status, receipt_journal_id,
                                notes, created_by)
           VALUES ($1, $2, $3, $4, 'received', $5, $6, $7, 'payment_receipt', $8, $9, $10, 'pending', $11, $12, $13)
           RETURNING id""",
        ctx["tenant_id"], body.giro.nomor.strip(), body.giro.tanggal_jatuh_tempo, body.giro.bank, body.total_amount,
        body.customer_id, body.customer_name, payment_id, payment_number, body.payment_date, journal_id, body.notes,
        ctx.get("user_id"),
    )
    # Giro r2: pemicu V058 hanya AFTER UPDATE -> baris riwayat pembuatan ditulis aplikasi (tanpa DDL)
    await conn.execute(
        """INSERT INTO cheque_status_history (cheque_id, old_status, new_status, changed_by, notes, journal_id)
           VALUES ($1, NULL, 'pending', $2, 'Giro diterima', $3)""", cid, ctx.get("user_id"), journal_id)
    return str(cid)
