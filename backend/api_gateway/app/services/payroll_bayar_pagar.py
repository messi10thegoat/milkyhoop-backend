"""BG-1 pagar pembayaran gaji (4 Des 2026; audit Biaya&Gaji C-01/C-02; MASTER GO, izin 5): HANYA MENOLAK, tak mengubah angka/jurnal lama.
(1) Satu pembayaran AKTIF (draft/posted) per (run, jenis salary|pph21|bpjs): jumlahnya dihitung dari run, jadi dua pembayaran = bayar dobel.
(2) Terbitkan pembayaran hanya bila run MASIH 'posted' (dulu draf bisa terbit sesudah run di-void).
(3) Terbitkan ditolak bila ada pembayaran LAIN terbit untuk (run, jenis) yang sama (data ganda warisan).
(4) Void run menutup draf pembayarannya (status 'voided'; draf tak punya jurnal -> tanpa efek uang).
Kode galat berkode (detail dict {code, message}) seperti TRANSFER_ACCOUNT_REQUIRED di router yang sama. Tanpa flag/migrasi: pasti-benar (aturan dobel-bayar)."""
from fastapi import HTTPException

NAMA_TIPE = {"salary": "gaji", "pph21": "PPh 21", "bpjs": "BPJS"}
SQL_AKTIF_LAIN = """SELECT id, status FROM payroll_payments
WHERE tenant_id = $1 AND payroll_id = $2 AND payment_type = $3 AND status = ANY($4::text[])
  AND ($5::uuid IS NULL OR id <> $5::uuid) LIMIT 1"""
SQL_STATUS_RUN = "SELECT status FROM payroll_runs WHERE id = $1 AND tenant_id = $2"
SQL_TUTUP_DRAF = """UPDATE payroll_payments SET status = 'voided'
WHERE tenant_id = $1 AND payroll_id = $2 AND status = 'draft'"""

PESAN_GANDA = ("Pembayaran {tipe} untuk penggajian ini sudah ada ({status}). Satu penggajian hanya boleh punya satu pembayaran {tipe} "
               "yang aktif; batalkan yang lama bila perlu diganti.")
PESAN_RUN = "Penggajian ini tidak dalam keadaan terbit ({status}), jadi pembayarannya tidak bisa diterbitkan."
NAMA_STATUS = {"draft": "masih draf", "posted": "sudah diterbitkan", "voided": "dibatalkan", "pending_approval": "menunggu persetujuan",
               "approved": "disetujui, belum terbit", "rejected": "ditolak"}


async def kunci(conn, run_id, tipe: str) -> None:
    """Serialkan pembuatan/penerbitan per (run, jenis): dua permintaan serentak tak lolos pemeriksaan bersamaan."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PAYROLL_BAYAR:{run_id}:{tipe}")


async def tolak_bila_ganda(conn, tid: str, run_id, tipe: str, status_aktif=("draft", "posted"), kecuali=None) -> None:
    r = await conn.fetchrow(SQL_AKTIF_LAIN, tid, run_id, tipe, list(status_aktif), kecuali)
    if r:
        raise HTTPException(409, detail={"code": "PEMBAYARAN_GAJI_GANDA",
                                         "message": PESAN_GANDA.format(tipe=NAMA_TIPE.get(tipe, tipe), status=NAMA_STATUS.get(r["status"], r["status"]))})


async def tolak_bila_run_tak_terbit(conn, tid: str, run_id) -> None:
    st = await conn.fetchval(SQL_STATUS_RUN, run_id, tid)
    if st != "posted":
        raise HTTPException(409, detail={"code": "RUN_GAJI_TIDAK_TERBIT", "message": PESAN_RUN.format(status=NAMA_STATUS.get(st, st) if st else "tidak ditemukan")})


async def tutup_draf_run(conn, tid: str, run_id) -> None:
    await conn.execute(SQL_TUTUP_DRAF, tid, run_id)
