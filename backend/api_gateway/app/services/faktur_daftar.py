"""Data daftar Faktur Penjualan untuk paket listpage-polish (LISTPAGE-DATA, 16 Okt 2026, MASTER).

Server menghitung, FE hanya memformat (satu sumber):
  jatuh_tempo_hari    = due_date - hari ini (hari kalender, tanggal BISNIS tenant), None bila tak terbuka / tanpa tanggal.
  jatuh_tempo_terbuka = predikat YANG SAMA dengan bagian "belum lunas" dari is_overdue / ?status=overdue
                        (routers/sales_invoices._syarat_terbuka_ar). is_overdue == terbuka AND jatuh_tempo_hari < 0.
  documents           = [{type}] satu per dokumen, urut Faktur · Kwitansi · Nota kredit (paket 06-TEKS). type = kind
                        panel /documents (routers/dokumen.susun_dokumen): invoice / receipt / credit_note.
     Kwitansi per faktur = himpunan kelompok "Pembayaran" susun_dokumen DIBATASI ke faktur ini: penerimaan posted
     (alokasi aktif) atas faktur ini + uang muka ber-jurnal tak void yang DITERAPKAN (aplikasi aktif) ke faktur ini.
     Uang muka SO yang belum diterapkan ke faktur ini bukan dokumen faktur (milik pesanan). Satu kwitansi per nomor.
     Nota kredit = credit_notes.original_invoice_id = faktur ini, status bukan draft/void (= kelompok "Nota Kredit").
     Faktur sendiri selalu satu entri (baris daftar = faktur itu; draf/batal tetap dokumennya sendiri).
Filter tenant EKSPLISIT di tiap kueri.
"""
from datetime import date
from typing import Optional

URUT_DOK_FAKTUR = ("invoice", "receipt", "credit_note")

SQL_KWITANSI_FAKTUR = """
    SELECT invoice_id, count(DISTINCT id) AS n FROM (
        SELECT rpa.invoice_id, rpa.payment_id AS id
        FROM receive_payment_allocations rpa
        JOIN receive_payments rp ON rp.id = rpa.payment_id AND rp.tenant_id = $1 AND rp.status = 'posted'
        WHERE rpa.invoice_id = ANY($2::uuid[]) AND rpa.status = 'active'
        UNION
        SELECT cda.invoice_id, cd.id
        FROM customer_deposit_applications cda
        JOIN customer_deposits cd ON cd.id = cda.deposit_id AND cd.tenant_id = $1
        WHERE cda.tenant_id = $1 AND cda.status = 'active' AND cd.status <> 'void' AND cd.journal_id IS NOT NULL
          AND cda.invoice_id = ANY($2::uuid[])
    ) x GROUP BY 1
"""
SQL_NK_FAKTUR = """
    SELECT original_invoice_id AS invoice_id, count(*) AS n FROM credit_notes
    WHERE tenant_id = $1 AND original_invoice_id = ANY($2::uuid[]) AND status NOT IN ('draft', 'void')
    GROUP BY 1
"""


def dokumen_faktur(n_kwitansi: int, n_nota_kredit: int) -> list:
    n = {"invoice": 1, "receipt": n_kwitansi, "credit_note": n_nota_kredit}
    return [{"type": k} for k in URUT_DOK_FAKTUR for _ in range(n[k])]


def jatuh_tempo_hari(terbuka: bool, due_date: Optional[date], hari_ini: date) -> Optional[int]:
    if not terbuka or due_date is None:
        return None
    return (due_date - hari_ini).days


def jatuh_tempo_keadaan(status: str, terbuka: bool, due_date: Optional[date], hari_ini: date) -> str:
    """KEADAAN-LIST (16 Okt 2026): enum dari fakta YANG SAMA dengan jatuh_tempo_terbuka/_hari. 'telat' (terbuka, hari < 0 ==
    is_overdue) | 'hari_ini' | 'akan' | 'selesai' (tak terbuka: lunas / sisa 0 -- lunas lewat tempo = selesai, BUKAN telat) |
    'tanpa' (draf / void / tanpa tanggal). Selalu terisi, tak pernah null."""
    if status == "draft" and due_date is not None:      # 11 Des (ikut Accurate): draf bertanggal = 'draf' (nada netral)
        return "draf"
    if status in ("draft", "void") or due_date is None:
        return "tanpa"
    if not terbuka:
        return "selesai"
    d = (due_date - hari_ini).days
    return "telat" if d < 0 else "hari_ini" if d == 0 else "akan"


def sisa_baris(status: str, outstanding):
    """Sisa faktur menurut aturan BARIS DAFTAR (routers/sales_invoices.list_invoices, kolom sisa_faktur): draf/void = None,
    selain itu outstanding compute_ar_outstanding (tanpa baris AR = 0, lunas). Dipakai detail & bundel faktur (S1)."""
    if status in ("draft", "void"):
        return None
    return outstanding if outstanding is not None else 0


def ringkasan_bayar_faktur(status: str, total_amount, rincian) -> dict:
    """payment_summary detail faktur (S1-U3, 20 Okt 2026): rincian pelunasan dari JURNAL lewat compute_ar_rincian (V430;
    Law 1/16/29, bukan SUM wrapper). rincian = baris fungsi itu (None untuk draf/void). Float untuk JSON (pola
    payment_summary SO). Draf: belum piutang -> sisa = total; void: tak ditagih -> sisa 0 (sama dengan _t43 detail).
    paid_amount = receipt + dp_applied + credit_note; remaining_amount = outstanding jurnal."""
    from decimal import Decimal
    nol = Decimal("0")
    if status in ("draft", "void") or rincian is None:
        total = Decimal(str(total_amount or 0))
        return {"invoice_total": float(total), "receipt_amount": 0.0, "dp_applied_amount": 0.0,
                "credit_note_amount": 0.0, "paid_amount": 0.0,
                "remaining_amount": float(total if status == "draft" else nol)}
    return {"invoice_total": float(rincian["invoice_total"]), "receipt_amount": float(rincian["receipt_amount"]),
            "dp_applied_amount": float(rincian["dp_applied_amount"]),
            "credit_note_amount": float(rincian["credit_note_amount"]), "paid_amount": float(rincian["paid_amount"]),
            "remaining_amount": float(rincian["outstanding"])}


POSISI_FAKTUR = ("Draf", "Batal", "Lunas", "Sebagian", "Belum lunas")


def posisi_faktur(status: str, total, sisa) -> str:
    """S1 detail faktur (20 Okt 2026, MASTER): teks Posisi faktur = siklus bayar dari SISA JURNAL (compute_ar_outstanding),
    bukan cache status. Kata == kolom Status daftar FE r288 (statusSiklusFaktur: Draf · Belum lunas · Sebagian · Lunas · Batal).
    Telat BUKAN posisi (ada di jatuh_tempo_keadaan; NetSuite memisahkan Status dari Days Overdue). sisa None = tanpa baris AR."""
    from decimal import Decimal
    if status == "draft":
        return "Draf"
    if status == "void":
        return "Batal"
    s = Decimal(str(sisa or 0))
    if s <= 0:
        return "Lunas"
    return "Sebagian" if s < Decimal(str(total or 0)) else "Belum lunas"


def jatuh_tempo_minggu_ini(terbuka: bool, due_date: Optional[date], hari_ini: date) -> bool:
    """Chip "Jatuh tempo minggu ini" (paket listpage P3, 16 Okt 2026): faktur TERBUKA (bagian belum-lunas is_overdue) yang
    jatuh temponya hari ini s.d. akhir minggu (Minggu; dashboard_v2.akhir_minggu = definisi "<= akhir minggu" kartu dasbor).
    Kembaran Python predikat SQL routers/sales_invoices._syarat_minggu_ini (diuji berpasangan). Telat (lewat) TIDAK ikut."""
    from .dashboard_v2 import akhir_minggu
    return bool(terbuka) and due_date is not None and hari_ini <= due_date <= akhir_minggu(hari_ini)


async def dokumen_per_faktur(conn, tenant_id: str, ids: list) -> dict:
    """-> {invoice_id: [{type}]} untuk faktur di halaman (<= 100). Dua kueri ber-batch."""
    if not ids:
        return {}
    kw = {r["invoice_id"]: r["n"] for r in await conn.fetch(SQL_KWITANSI_FAKTUR, tenant_id, ids)}
    nk = {r["invoice_id"]: r["n"] for r in await conn.fetch(SQL_NK_FAKTUR, tenant_id, ids)}
    return {i: dokumen_faktur(kw.get(i, 0), nk.get(i, 0)) for i in ids}
