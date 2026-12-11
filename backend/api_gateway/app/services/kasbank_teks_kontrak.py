"""Teks tampil SERVER ADITIF untuk kontrak K&B (12 Des 2026; AUDIT-KONTRAK-KASBANK-FE-BE #4/#5/#7): status_text + *_text saldo/tanggal.
Angka/tanggal mentah TIDAK berubah; FE menampilkan teks apa adanya. Uang = tg.angka_laporan (uang_text; negatif dalam kurung, tanpa "Rp") untuk kolom angka
rekon, tg.rp ("Rp -5.000") untuk saldo/jumlah daftar. Tanggal = tg.tanggal_pendek ('12 Des 2026'); kosong -> None. Hanya penyajian."""
from . import teks_galat as tg
from .teks_giro_anggaran import uang_text

STATUS_REKENING = {"perlu": "Perlu rekonsiliasi", "berjalan": "Sesi berjalan", "selesai": "Terekonsiliasi"}
STATUS_SESI = {"in_progress": "Berjalan", "completed": "Selesai", "cancelled": "Dibatalkan"}


def tgl(x):
    """date | 'YYYY-MM-DD' | datetime | None -> '12 Des 2026' | None (tak terbaca -> None, bukan galat)."""
    if x is None or x == "":
        return None
    try:
        return tg.tanggal_pendek(x if hasattr(x, "year") else str(x)[:10])
    except ValueError:
        return None


def rp_bertanda(x):
    """Saldo/jumlah bertanda: 'Rp 1.250.000' / 'Rp -5.000'; None -> None."""
    return None if x is None else tg.rp(x)


def status_rekening(active_session_id, needs_reconciliation, last_reconciled_date) -> str:
    """Kunci status rekening rekon — aturan SAMA dengan FE statusRekon (sesi aktif -> berjalan; perlu/belum pernah -> perlu; selain itu selesai)."""
    if active_session_id:
        return "berjalan"
    return "perlu" if (needs_reconciliation is not False or not last_reconciled_date) else "selesai"


def teks_rekening_rekon(a: dict) -> dict:
    """Baris /accounts rekon -> status + *_text (dipakai router, tanpa kueri)."""
    st = status_rekening(a.get("active_session_id"), a.get("needs_reconciliation"), a.get("last_reconciled_date"))
    return {"status": st, "status_text": STATUS_REKENING[st], "last_reconciled_balance_text": uang_text(a.get("last_reconciled_balance")),
            "last_reconciled_date_text": tgl(a.get("last_reconciled_date")), "statement_date_text": tgl(a.get("statement_date")),
            "statement_balance_text": uang_text(a.get("statement_balance")), "unreconciled_difference_text": uang_text(a.get("unreconciled_difference"))}


def teks_sesi_rekon(s: dict) -> dict:
    """Sesi rekon (daftar + detail) -> status_text + *_text saldo/tanggal."""
    return {"status_text": STATUS_SESI.get(s.get("status"), s.get("status")), "statement_date_text": tgl(s.get("statement_date")),
            "statement_start_date_text": tgl(s.get("statement_start_date")), "statement_end_date_text": tgl(s.get("statement_end_date")),
            "statement_beginning_balance_text": uang_text(s.get("statement_beginning_balance")),
            "statement_ending_balance_text": uang_text(s.get("statement_ending_balance")), "cleared_balance_text": uang_text(s.get("cleared_balance")),
            "created_at_text": tgl(s.get("created_at")), "completed_at_text": tgl(s.get("completed_at"))}
