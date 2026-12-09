"""Riwayat satu penggajian (flag gelap gaji_riwayat_v1). BACA saja, disusun dari kolom jejak yang sudah ada di payroll_runs dan payroll_payments
(tanpa menambah tulisan di jalur uang). Hanya keadaan TERAKHIR tiap langkah (kolom ditimpa bila diulang); hitung ulang tidak berjejak."""
from .bankfeed_daftar import _waktu
from .teks_giro_anggaran import uang_text

FLAG = "gaji_riwayat_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_RUN = ("SELECT created_at, created_by, submitted_at, submitted_by, approved_at, approved_by, rejected_at, rejected_by, rejection_reason, "
           "posted_at, posted_by, voided_at, voided_by, void_reason FROM payroll_runs WHERE id = $1 AND tenant_id = $2")
SQL_BAYAR = ("SELECT payment_type, amount, created_at, created_by, posted_at, posted_by, voided_at, voided_by, void_reason "
             "FROM payroll_payments WHERE payroll_id = $1 AND tenant_id = $2")
JENIS = {"salary": "gaji", "pph21": "PPh 21", "bpjs": "BPJS"}
LANGKAH_RUN = (("dibuat", "Dibuat", "created", None), ("diajukan", "Diajukan", "submitted", None), ("disetujui", "Disetujui", "approved", None),
               ("ditolak", "Ditolak", "rejected", "rejection_reason"), ("terbit", "Diterbitkan", "posted", None), ("dibatalkan", "Dibatalkan", "voided", "void_reason"))
LANGKAH_BAYAR = (("bayar_dibuat", "Pembayaran dibuat", "created", None), ("bayar_terbit", "Pembayaran diterbitkan", "posted", None),
                 ("bayar_batal", "Pembayaran dibatalkan", "voided", "void_reason"))


def kejadian(run, bayar) -> list:
    """MURNI: [(aksi, aksi_text, pada, oleh_id, ringkas)] urut waktu naik."""
    out = []
    for aksi, teks, awalan, alasan in LANGKAH_RUN:
        if run[f"{awalan}_at"]:
            out.append((aksi, teks, run[f"{awalan}_at"], run[f"{awalan}_by"], run[alasan] if alasan else None))
    for p in bayar:
        rinci = f"{JENIS.get(p['payment_type'], p['payment_type'])} Rp {uang_text(int(round(float(p['amount'] or 0))))}"
        for aksi, teks, awalan, alasan in LANGKAH_BAYAR:
            if p[f"{awalan}_at"]:
                out.append((aksi, teks, p[f"{awalan}_at"], p[f"{awalan}_by"], rinci + (f" — {p[alasan]}" if alasan and p[alasan] else "")))
    return sorted(out, key=lambda x: x[2])


def susun(urut: list, nama: dict, zona) -> list:
    return [{"aksi": a, "aksi_text": t, "pada": pada.isoformat(), "pada_text": _waktu(zona, pada), "oleh_text": nama.get(str(oleh), "pengguna"), "ringkas": r}
            for a, t, pada, oleh, r in urut]
