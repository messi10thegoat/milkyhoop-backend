"""A2/void Mutasi: `can_void` + `void_blocked_code` (+ pesan) per item daftar mutasi, ADITIF (FE tak memanggil pratinjau void per baris; pola daftar Accurate).
Kode & urutan = penentu void SAMA (kasbank_tulis.rencana_void_manual + jaga_rekonsiliasi): BUKAN_MUTASI_MANUAL, MUTASI_SUDAH_DIBATALKAN, SALDO_AWAL,
BANK_TX_RECONCILED, BANK_TX_BERTAUT, BANK_TX_MATCHED, PERIODE_TERTUTUP, JURNAL_SUDAH_DIBALIK. READ ONLY; satu kueri per halaman. Pemeriksaan periode hanya tanggal
mutasi (jurnal pembalik bertanggal hari ini diperiksa penulis saat void)."""
from .kasbank_tulis import ASAL_MANUAL

SQL = f"""SELECT bt.id, bt.status, bt.transaction_type, bt.reconciliation_status, COALESCE(bt.is_reconciled, false) AS rekon,
       bt.matched_statement_line_id IS NOT NULL AS cocok,
       EXISTS (SELECT 1 FROM mutasi_bank_tautan t WHERE t.tenant_id = bt.tenant_id AND t.bank_transaction_id = bt.id AND t.dilepas_pada IS NULL) AS bertaut,
       {ASAL_MANUAL} AS asal_sah, je.id IS NOT NULL AS ada_jurnal, je.reversed_by_id IS NOT NULL AS dibalik,
       EXISTS (SELECT 1 FROM fiscal_periods fp WHERE fp.tenant_id = bt.tenant_id AND bt.transaction_date BETWEEN fp.start_date AND fp.end_date
               AND fp.status IN ('CLOSED', 'LOCKED')) AS periode_tutup
FROM bank_transactions bt LEFT JOIN journal_entries je ON je.id = bt.journal_id AND je.tenant_id = bt.tenant_id
WHERE bt.tenant_id = $1 AND bt.id = ANY($2::uuid[])"""

PESAN = {
    "BUKAN_MUTASI_MANUAL": "Transaksi ini dibuat oleh modul lain. Batalkan dari dokumen asalnya.",
    "MUTASI_SUDAH_DIBATALKAN": "Mutasi ini sudah dibatalkan.",
    "SALDO_AWAL": "Saldo awal tidak bisa di-void. Gunakan Edit Akun untuk mengubah saldo awal.",
    "BANK_TX_RECONCILED": "Transaksi ini sudah direkonsiliasi dengan rekening koran, jadi tidak bisa dibatalkan. Catat koreksinya sebagai transaksi baru.",
    "BANK_TX_BERTAUT": "Transaksi ini sudah dicocokkan dengan mutasi rekening koran di Bank Feed. Lepaskan dulu di Bank Feed, lalu batalkan.",
    "BANK_TX_MATCHED": "Transaksi ini sudah dicocokkan dengan baris rekening koran di sesi rekonsiliasi yang sedang berjalan. Lepaskan pencocokannya dulu di Rekonsiliasi Bank, lalu batalkan.",
    "PERIODE_TERTUTUP": "Periode akuntansi mutasi ini sudah ditutup.",
    "JURNAL_SUDAH_DIBALIK": "Jurnal mutasi ini sudah dibalik.",
}


def putusan(r) -> dict:
    """MURNI. r = baris SQL (dict-like). -> {can_void, void_blocked_code, void_blocked_message}."""
    kode = None
    if not r["asal_sah"] or not r["ada_jurnal"]:
        kode = "BUKAN_MUTASI_MANUAL"
    elif r["status"] == "VOIDED":
        kode = "MUTASI_SUDAH_DIBATALKAN"
    elif r["transaction_type"] == "opening":
        kode = "SALDO_AWAL"
    elif r["rekon"] or r["reconciliation_status"] == "RECONCILED":
        kode = "BANK_TX_RECONCILED"
    elif r["bertaut"]:
        kode = "BANK_TX_BERTAUT"
    elif r["cocok"]:
        kode = "BANK_TX_MATCHED"
    elif r["periode_tutup"]:
        kode = "PERIODE_TERTUTUP"
    elif r["dibalik"]:
        kode = "JURNAL_SUDAH_DIBALIK"
    return {"can_void": kode is None, "void_blocked_code": kode, "void_blocked_message": PESAN.get(kode)}


async def hitung(conn, tid: str, ids: list) -> dict:
    """id (str) -> putusan. Baris yang tak ditemukan (mis. jurnal_lawan) = BUKAN_MUTASI_MANUAL."""
    hasil = {str(i): putusan({"asal_sah": False, "ada_jurnal": False}) for i in ids}
    if ids:
        for r in await conn.fetch(SQL, tid, list(ids)):
            hasil[str(r["id"])] = putusan(r)
    return hasil
