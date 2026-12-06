"""Daftar JURNAL UMUM standar SO (kontrak + putusan MASTER 7 Nov 2026): SATU penentu kunci aksi, teks posisi, dan aksi tersedia
untuk GET /api/journals (?aksi=, ?status=reversed), GET /api/journals/summary ({k}_count/_value, pill_tampil) dan detail.

Angka dari BARIS jurnal (Law 1), bukan header: alias `jb` = Σ debit/kredit journal_lines per jurnal (SQL_BARIS).
Kunci:
  tidak_seimbang  = Σ debit baris != Σ kredit baris ATAU baris != header        PILL kontrol, desak 1; tampil HANYA bila count > 0
  draf            = status DRAFT (aksi: posting / hapus)                          PILL, desak 2
  manual          = MANUAL/ADJUSTMENT dan BUKAN pembalik (reversal_of_id NULL)    SARING
  dibalik         = reversed_by_id terisi (sudah dibalik)                         SARING (?status=reversed lama dipetakan ke sini)
  pembalik        = reversal_of_id terisi (jurnal ini pembalikan)                SARING
  dibatalkan      = status VOID (data lama: void biaya 3-12 Sep membalik status, melanggar Law 2; kodenya sudah benar)  SARING
  bulan_ini       = journal_date di bulan tanggal-bisnis tenant, bukan VOID       KARTU
POSTED timpang dicegah trigger DB guard_journal_line_header_balance; DRAF boleh timpang (CHECK je_balanced mengecualikan DRAFT)."""
from decimal import Decimal
from typing import Optional

from . import teks_galat as tg
from .galat_berkode import GalatBerkode
from ..schemas.aksi_tersedia import aksi

AKSI_JURNAL = ("tidak_seimbang", "draf")  # urut desak
SARING_JURNAL = ("manual", "dibalik", "pembalik", "dibatalkan")
KARTU_JURNAL = ("bulan_ini",)
SEMUA_KUNCI = AKSI_JURNAL + SARING_JURNAL + KARTU_JURNAL
TIPE_MANUAL = ("MANUAL", "ADJUSTMENT")
SEN = Decimal("0.01")

SQL_BARIS = """LEFT JOIN LATERAL (
        SELECT COALESCE(SUM(l.debit), 0) AS d, COALESCE(SUM(l.credit), 0) AS k FROM journal_lines l WHERE l.journal_id = je.id
    ) jb ON true"""
# nomor jurnal tertaut (pembalik / asal) -- satu JOIN per halaman, bukan kueri per baris
SQL_TAUTAN = """LEFT JOIN journal_entries rb ON rb.id = je.reversed_by_id AND rb.tenant_id = je.tenant_id
    LEFT JOIN journal_entries ro ON ro.id = je.reversal_of_id AND ro.tenant_id = je.tenant_id"""


def sql_aksi(kunci: str, hari: str) -> str:
    """`hari` = placeholder tanggal bisnis tenant (dipakai bulan_ini saja)."""
    return {
        "tidak_seimbang": "(ABS(jb.d - jb.k) >= 0.01 OR ABS(jb.d - je.total_debit) >= 0.01 OR ABS(jb.k - je.total_credit) >= 0.01)",
        "draf": "(je.status = 'DRAFT')",
        "manual": "(je.source_type IN ('MANUAL', 'ADJUSTMENT') AND je.reversal_of_id IS NULL)",
        "dibalik": "(je.reversed_by_id IS NOT NULL)",
        "pembalik": "(je.reversal_of_id IS NOT NULL)",
        "dibatalkan": "(je.status = 'VOID')",
        "bulan_ini": f"(je.status <> 'VOID' AND je.journal_date >= date_trunc('month', {hari}::date)::date "
                     f"AND je.journal_date < (date_trunc('month', {hari}::date) + interval '1 month')::date)",
    }[kunci]


def _d(x) -> Decimal:
    return Decimal(str(x or 0))


def selisih(b: dict) -> Decimal:
    """Selisih terbesar antara debit/kredit baris dan header (0 = seimbang)."""
    d, k = _d(b.get("baris_debit")), _d(b.get("baris_kredit"))
    return max(abs(d - k), abs(d - _d(b.get("total_debit"))), abs(k - _d(b.get("total_credit"))))


SQL_KESEIMBANGAN = """
SELECT je.total_debit, je.total_credit, COALESCE(SUM(jl.debit), 0) AS baris_debit, COALESCE(SUM(jl.credit), 0) AS baris_kredit
FROM journal_entries je LEFT JOIN journal_lines jl ON jl.journal_id = je.id
WHERE je.id = $1 AND je.tenant_id = $2
GROUP BY je.id, je.total_debit, je.total_credit
"""


async def tolak_timpang(conn, tid: str, journal_id) -> None:
    """Posting jurnal timpang: dulu baru ditolak DB (je_balanced / V280) -> 500 generik. Kalimat = aksi_tersedia.posting; DB tetap penjaga akhir."""
    r = await conn.fetchrow(SQL_KESEIMBANGAN, journal_id, tid)
    if r is not None and selisih(dict(r)) >= SEN:
        raise GalatBerkode(422, "JURNAL_TIDAK_SEIMBANG", f"Jurnal tidak seimbang (selisih {tg.rp(selisih(dict(r)))}); perbaiki barisnya dulu.")


def aksi_semua(b: dict) -> list:
    """Setara sql_aksi untuk kunci PILL (uji berpasangan). b: status, baris_debit, baris_kredit, total_debit, total_credit."""
    hasil = []
    if selisih(b) >= SEN:
        hasil.append("tidak_seimbang")
    if b.get("status") == "DRAFT":
        hasil.append("draf")
    return hasil


def position_text(b: dict) -> str:
    """"Tidak seimbang · selisih Rp 1.000" · "Draf · belum diposting" · "Pembalik JV-…" · "Diposting · dibalik oleh JV-…" ·
    "Diposting" · "Dibatalkan". b juga membawa nomor_pembalik/nomor_asal (JOIN SQL_TAUTAN)."""
    if b.get("status") == "VOID":
        return "Dibatalkan"
    s = selisih(b)
    if s >= SEN:
        return f"Tidak seimbang · selisih {tg.rp(s)}"
    if b.get("status") == "DRAFT":
        return "Draf · belum diposting"
    if b.get("reversal_of_id"):
        return f"Pembalik {b.get('nomor_asal') or 'jurnal lain'}"
    if b.get("reversed_by_id"):
        return f"Diposting · dibalik oleh {b.get('nomor_pembalik') or 'jurnal lain'}"
    return "Diposting"


# Pembalikan jurnal UMUM hanya untuk jurnal tanpa dokumen/lapisan pemilik (14 Sep 2026 Gate 5; dipindah dari routers/journals.py
# agar router dan aksi_tersedia memakai SATU daftar). Allowlist = fail-closed. REVERSAL dikeluarkan (Law 26).
REVERSAL_ALLOWLIST = {"MANUAL", "ADJUSTMENT", "RECONCILIATION_ADJUSTMENT", "RECLASSIFY_CN_COGS_GAP", "RECLASSIFY_TAX_D1_DRIFT", "RECLASSIFY_BILL_INVENTORY"}
# (source_type -> sebutan manusia, tindakan). Kalimat ke pemilik TIDAK memuat kode source_type / rute API (tiket MASTER 6 Des).
_PANDUAN = [
    ({"BILL": "tagihan", "PURCHASE_INVOICE": "tagihan", "PAYMENT_BILL": "pembayaran tagihan", "BILL_PAYMENT": "pembayaran tagihan", "BILL_PAYMENT_VOID": "pembayaran tagihan"}, "batalkan lewat Pembelian"),
    ({"INVOICE": "faktur penjualan", "SALES_INVOICE": "faktur penjualan", "SALES_INVOICE_COGS": "harga pokok faktur", "INVOICE_FULFILLMENT": "pengiriman faktur", "INVOICE_REVENUE": "pendapatan faktur", "CASH_SALE": "penjualan tunai", "POS_SALE": "penjualan kasir", "POS_COGS": "harga pokok kasir", "SALES_RECEIPT": "penjualan tunai", "SALES_RECEIPT_COGS": "harga pokok penjualan tunai"}, "batalkan lewat Penjualan"),
    ({"RECEIVE_PAYMENT": "penerimaan pembayaran", "PAYMENT_RECEIVED": "penerimaan pembayaran", "PAYMENT_MADE": "pembayaran keluar"}, "batalkan pembayarannya"),
    ({"EXPENSE": "biaya", "EXPENSE_REVERSAL": "pembatalan biaya"}, "batalkan lewat Biaya"),
    ({"CUSTOMER_DEPOSIT": "uang muka pelanggan", "VENDOR_DEPOSIT": "uang muka vendor", "DEPOSIT_APPLICATION": "pemakaian uang muka", "DEPOSIT_REFUND": "pengembalian uang muka"}, "batalkan atau kembalikan lewat Uang Muka"),
    ({"CREDIT_NOTE": "nota kredit", "CREDIT_NOTE_COGS": "harga pokok nota kredit", "CREDIT_NOTE_REFUND": "pengembalian ke pelanggan", "VENDOR_CREDIT": "kredit vendor", "VENDOR_CREDIT_COGS": "harga pokok kredit vendor", "VENDOR_CREDIT_REFUND": "pengembalian dari vendor"}, "batalkan lewat dokumen retur tersebut"),
    ({t: "produksi" for t in ("PRODUCTION_OUTPUT", "PRODUCTION_LABOR", "PRODUCTION_OVERHEAD", "PRODUCTION_VARIANCE", "PRODUCTION_OUTPUT_VOID", "PRODUCTION_RECONCILE", "MATERIAL_ISSUE", "FG_RECEIPT")}, "batalkan lewat Produksi (perintah kerja atau rekonsiliasi bulanan)"),
    ({"BANK_TRANSACTION": "mutasi kas & bank", "BANK_TRANSFER": "transfer", "BRANCH_TRANSFER": "transfer cabang"}, "batalkan lewat Kas & Bank"),
    ({t: "cek/giro" for t in ("CHEQUE_RECEIVED", "CHEQUE_ISSUED", "CHEQUE_DEPOSIT", "CHEQUE_BOUNCE_AR", "CHEQUE_BOUNCE_CHARGES", "CHEQUE_BOUNCE_REVERSAL", "CHEQUE_CANCEL", "CHEQUE_DELETE")}, "batalkan lewat Giro"),
    ({"PAYROLL": "penggajian", "PAYROLL_PAYMENT": "pembayaran gaji", "PAYROLL_BPJS_PAYMENT": "setoran BPJS", "PAYROLL_TAX_PAYMENT": "setoran PPh 21"}, "batalkan lewat Penggajian"),
    ({"FIXED_ASSET": "aset tetap", "ASSET_DISPOSAL": "pelepasan aset", "ASSET_SALE": "penjualan aset", "DEPRECATION": "penyusutan"}, "batalkan lewat Aset Tetap"),
    ({"STOCK_ADJUSTMENT": "penyesuaian stok", "STOCK_TRANSFER": "pemindahan stok"}, "batalkan lewat Persediaan"),
    ({"DELIVERY_NOTE": "surat jalan", "DELIVERY_NOTE_REVERSAL": "pembatalan surat jalan", "DELIVERY_INVOICED": "surat jalan berfaktur", "DELIVERY_INVOICED_REVERSAL": "pembatalan surat jalan berfaktur"}, "batalkan Surat Jalan atau fakturnya"),
    ({t: "saldo awal" for t in ("OPENING", "OPENING_BALANCE", "VENDOR_OPENING_BALANCE")}, "perbaiki lewat Saldo Awal"),
    ({"INTERCOMPANY": "antar-perusahaan"}, "batalkan lewat Antar Perusahaan"),
    ({"CLOSING": "tutup buku"}, "buka kembali lewat Tutup Buku"),
]


def sebutan_dan_tindakan(source_type: str) -> tuple:
    for nama, tindakan in _PANDUAN:
        if source_type in nama:
            return nama[source_type], tindakan
    return "dari dokumen lain", "batalkan lewat dokumen sumbernya"


# dokumen_asal: (jenis, kueri -> id & nomor dokumen, awalan rute FE). Rute hanya yang ADA di FE; kueri WAJIB menyaring tenant.
_ASAL_GAJI_BAYAR = ("penggajian", "SELECT r.id, r.payroll_number AS nomor FROM payroll_payments p JOIN payroll_runs r ON r.id = p.payroll_id AND r.tenant_id = p.tenant_id WHERE p.id::text = $1 AND p.tenant_id = $2", "/gaji/daftar/")
_ASAL_FAKTUR = ("faktur_penjualan", "SELECT id, invoice_number AS nomor FROM sales_invoices WHERE id::text = $1 AND tenant_id = $2", "/penjualan/faktur/")
_ASAL_TAGIHAN = ("faktur_pembelian", "SELECT id, invoice_number AS nomor FROM bills WHERE id::text = $1 AND tenant_id = $2", "/pembelian/faktur/")
_ASAL = {
    "PAYROLL": ("penggajian", "SELECT id, payroll_number AS nomor FROM payroll_runs WHERE id::text = $1 AND tenant_id = $2", "/gaji/daftar/"),
    "PAYROLL_PAYMENT": _ASAL_GAJI_BAYAR, "PAYROLL_BPJS_PAYMENT": _ASAL_GAJI_BAYAR, "PAYROLL_TAX_PAYMENT": _ASAL_GAJI_BAYAR,
    "INVOICE": _ASAL_FAKTUR, "SALES_INVOICE": _ASAL_FAKTUR, "SALES_INVOICE_COGS": _ASAL_FAKTUR, "INVOICE_FULFILLMENT": _ASAL_FAKTUR, "INVOICE_REVENUE": _ASAL_FAKTUR,
    "BILL": _ASAL_TAGIHAN, "PURCHASE_INVOICE": _ASAL_TAGIHAN,
    "EXPENSE": ("biaya", "SELECT id, expense_number AS nomor FROM expenses WHERE id::text = $1 AND tenant_id = $2", "/biaya/"),
}


async def dokumen_asal(conn, tid: str, source_type, source_id) -> Optional[dict]:
    """{jenis, id, nomor, url} dokumen pemilik jurnal; None bila jenis belum dipetakan / dokumennya tak ditemukan."""
    peta = _ASAL.get(source_type or "")
    if not peta or not source_id:
        return None
    jenis, sql, awalan = peta
    r = await conn.fetchrow(sql, str(source_id), tid)
    if not r or not r["nomor"]:
        return None
    return {"jenis": jenis, "id": str(r["id"]), "nomor": r["nomor"], "url": f"{awalan}{r['id']}"}


def alasan_tak_bisa_balik(b: dict) -> Optional[str]:
    """SATU penentu untuk aksi_tersedia.balik DAN penolak POST /reverse (kalimat sama). None = boleh dibalik."""
    if b.get("status") == "DRAFT":
        return "Jurnal draf belum diposting; hapus atau posting dulu."
    if b.get("status") == "VOID":
        return "Jurnal sudah dibatalkan."
    if b.get("reversed_by_id"):
        return f"Jurnal sudah dibalik oleh {b.get('nomor_pembalik') or 'jurnal lain'}."
    if b.get("reversal_of_id"):
        return "Jurnal ini sendiri adalah pembalikan; pembalikan atas pembalikan tidak diizinkan (Law 26)."
    st = b.get("source_type") or ""
    if st == "RECONCILIATION_ADJUSTMENT" and str(b.get("journal_number") or "").startswith("REK-"):
        return "Jurnal penyesuaian rekonsiliasi — koreksi lewat mutasi Kas & Bank yang berlawanan."  # pembalik umum = mutasi bank yatim
    if st not in REVERSAL_ALLOWLIST:
        sebutan, tindakan = sebutan_dan_tindakan(st)
        nomor = (b.get("dokumen_asal") or {}).get("nomor")
        return f"Jurnal {sebutan}{' ' + nomor if nomor else ''} — {tindakan}."
    return None


def aksi_tersedia(b: dict, periode_tutup: bool = False) -> dict:
    """Detail: {posting, hapus, balik} dalam bentuk bersama schemas/aksi_tersedia."""
    draf = b.get("status") == "DRAFT"
    timpang = selisih(b) >= SEN
    alasan_posting = ("Hanya jurnal draf yang bisa diposting." if not draf else
                      f"Jurnal tidak seimbang (selisih {tg.rp(selisih(b))}); perbaiki barisnya dulu." if timpang else
                      "Periode akuntansi tanggal jurnal ini sudah ditutup." if periode_tutup else None)
    balik = alasan_tak_bisa_balik(b)
    from .jurnal_draf import alasan_tak_bisa_ubah
    ubah = alasan_tak_bisa_ubah(b)
    return {
        "posting": aksi(alasan_posting is None, alasan_posting),
        "hapus": aksi(draf, "Hanya jurnal draf yang bisa dihapus; jurnal terposting dibalik."),
        "balik": aksi(balik is None, balik),
        "ubah": aksi(ubah is None, ubah),
    }
