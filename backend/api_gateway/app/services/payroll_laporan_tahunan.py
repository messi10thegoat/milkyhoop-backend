"""BG-8 (4 Des 2026): Laporan Penggajian read-only dari slip run TERBIT (status 'posted'; run void tak ikut).
R1 rekap-tahunan: per karyawan (pendapatan, potongan, PPh21, BPJS karyawan/perusahaan, bersih) lintas semua run terbit dalam tahun periode.
R2 pembayaran-gaji: daftar pembayaran gaji terbit lintas run (tanggal, nomor, run, rekening, jenis, jumlah) + total.
Pagar pay-group: pola monthly-recap (kueri daftar); per karyawan lewat employee_in_scope; R2 non-OWNER/ADMIN hanya run yang SELURUH karyawannya dalam cakupan (gagal tertutup)."""
from .teks_giro_anggaran import uang_text

SQL_REKAP = """
SELECT e.id AS employee_id, e.name, e.employee_code,
       COUNT(DISTINCT pr.id) AS jumlah_run,
       COALESCE(SUM(CASE WHEN psl.component_type = 'earning' THEN psl.amount END), 0) AS pendapatan,
       COALESCE(SUM(CASE WHEN psl.component_type = 'deduction' THEN psl.amount END), 0) AS potongan,
       COALESCE(SUM(CASE WHEN psl.component_category = 'pph21' THEN psl.amount END), 0) AS pph21,
       COALESCE(SUM(CASE WHEN psl.component_type = 'deduction' AND psl.component_category LIKE 'bpjs\\_%' THEN psl.amount END), 0) AS bpjs_karyawan,
       COALESCE(SUM(CASE WHEN psl.component_type = 'employer_cost' AND psl.component_category LIKE 'bpjs\\_%' THEN psl.amount END), 0) AS bpjs_perusahaan,
       COALESCE(SUM(CASE WHEN psl.component_category = 'pph21_employer' THEN psl.amount END), 0) AS pph21_perusahaan
FROM payroll_slip_lines psl
JOIN payroll_runs pr ON pr.id = psl.payroll_id AND pr.tenant_id = $1 AND pr.status = 'posted'
     AND EXTRACT(YEAR FROM pr.period_start) = $2
JOIN employees e ON e.id = psl.employee_id AND e.tenant_id = $1
WHERE psl.tenant_id = $1 {saring}
GROUP BY e.id, e.name, e.employee_code
ORDER BY e.name"""
SARING_GRUP = " AND e.pay_group_id = ANY($3::uuid[])"
SARING_PEGAWAI = " AND e.id = ${n}::uuid"

SQL_PEMBAYARAN = """
SELECT pp.id, pp.payment_date, pp.payment_type, pp.amount, pp.reference_number, pp.notes, pr.id AS payroll_id, pr.payroll_number,
       pr.period_start, pr.period_end, ba.account_name AS bank_nama
FROM payroll_payments pp
JOIN payroll_runs pr ON pr.id = pp.payroll_id AND pr.tenant_id = pp.tenant_id
LEFT JOIN bank_accounts ba ON ba.id = pp.bank_account_id AND ba.tenant_id = pp.tenant_id
WHERE pp.tenant_id = $1 AND pp.status = 'posted'
  AND ($2::date IS NULL OR pp.payment_date >= $2::date) AND ($3::date IS NULL OR pp.payment_date <= $3::date)
  {saring}
ORDER BY pp.payment_date DESC, pp.created_at DESC
LIMIT $4 OFFSET $5"""
# non OWNER/ADMIN: run SELURUHNYA dalam cakupan, run kosong = tidak (sama dengan run_dalam_cakupan)
SARING_RUN = """ AND EXISTS (SELECT 1 FROM payroll_run_employees x WHERE x.payroll_id = pp.payroll_id)
  AND NOT EXISTS (SELECT 1 FROM payroll_run_employees x LEFT JOIN employees ee ON ee.id = x.employee_id AND ee.tenant_id = pp.tenant_id
                  WHERE x.payroll_id = pp.payroll_id AND (ee.pay_group_id IS NULL OR NOT (ee.pay_group_id = ANY($6::uuid[]))))"""
SQL_PEMBAYARAN_TOTAL = """
SELECT COUNT(*) AS jumlah, COALESCE(SUM(pp.amount), 0) AS total FROM payroll_payments pp
WHERE pp.tenant_id = $1 AND pp.status = 'posted'
  AND ($2::date IS NULL OR pp.payment_date >= $2::date) AND ($3::date IS NULL OR pp.payment_date <= $3::date)
  {saring}"""


def _int(x):
    return int(round(float(x or 0)))


def susun_rekap(rows, year: int) -> dict:
    """MURNI. Baris SQL_REKAP -> daftar + total; bersih = pendapatan - potongan. Semua uang angka mesin + *_text."""
    data = []
    t = {k: 0 for k in ("pendapatan", "potongan", "pph21", "bpjs_karyawan", "bpjs_perusahaan", "pph21_perusahaan", "bersih")}
    for r in rows:
        o = {"employee_id": str(r["employee_id"]), "name": r["name"], "employee_code": r["employee_code"], "jumlah_run": int(r["jumlah_run"])}
        for k in ("pendapatan", "potongan", "pph21", "bpjs_karyawan", "bpjs_perusahaan", "pph21_perusahaan"):
            o[k] = _int(r[k])
        o["bersih"] = o["pendapatan"] - o["potongan"]
        for k in t:
            t[k] += o[k]
        data.append({**o, **{f"{k}_text": uang_text(o[k]) for k in t}})
    return {"tahun": year, "jumlah_karyawan": len(data), "karyawan": data, "total": {**t, **{f"{k}_text": uang_text(v) for k, v in t.items()}}}


def susun_pembayaran(rows, jumlah: int, total, limit: int, offset: int) -> dict:
    """MURNI. Total = SEMUA pembayaran terbit dalam filter (bukan hanya halaman)."""
    data = [{"id": str(r["id"]), "payment_date": r["payment_date"].isoformat(), "payment_type": r["payment_type"], "amount": _int(r["amount"]),
             "amount_text": uang_text(_int(r["amount"])), "reference_number": r["reference_number"], "notes": r["notes"], "payroll_id": str(r["payroll_id"]),
             "payroll_number": r["payroll_number"], "period_start": r["period_start"].isoformat(), "period_end": r["period_end"].isoformat(),
             "bank_nama": r["bank_nama"]} for r in rows]
    tot = _int(total)
    return {"data": data, "jumlah": int(jumlah), "total": tot, "total_text": uang_text(tot), "limit": limit, "offset": offset}
