"""BG-16 (4 Des 2026): status pembayaran run gaji, TURUNAN dari payroll_payments (tanpa kolom, tanpa migrasi).
Terbayar = pembayaran gaji ('salary') berstatus 'posted' menutup neto run (Σ earning - Σ deduction slip); sebagian = ada tetapi kurang;
belum_dibayar = run terbit tanpa pembayaran gaji terbit; None = run belum terbit/void (status bayar tak berlaku).
HANYA status + jumlah pembayaran (tanpa nominal) supaya pemanggil ber-pagar pay-group tak melihat total seluruh run."""

SQL_STATUS = """
SELECT pr.id,
       COALESCE((SELECT SUM(CASE WHEN s.component_type = 'earning' THEN s.amount WHEN s.component_type = 'deduction' THEN -s.amount ELSE 0 END)
                 FROM payroll_slip_lines s WHERE s.payroll_id = pr.id AND s.tenant_id = pr.tenant_id), 0) AS neto,
       COALESCE((SELECT SUM(pp.amount) FROM payroll_payments pp
                 WHERE pp.payroll_id = pr.id AND pp.tenant_id = pr.tenant_id AND pp.status = 'posted' AND pp.payment_type = 'salary'), 0) AS dibayar,
       (SELECT COUNT(*) FROM payroll_payments pp
         WHERE pp.payroll_id = pr.id AND pp.tenant_id = pr.tenant_id AND pp.status = 'posted' AND pp.payment_type = 'salary') AS jumlah
FROM payroll_runs pr
WHERE pr.tenant_id = $1 AND pr.id = ANY($2::uuid[])"""


def hitung(status_run, neto, dibayar):
    """MURNI. Pembulatan sen: selisih < 0,01 dianggap lunas."""
    if status_run != "posted":
        return None
    n, d = round(float(neto or 0), 2), round(float(dibayar or 0), 2)
    if d <= 0:
        return "belum_dibayar"
    return "terbayar" if d + 0.005 >= n else "sebagian"


async def peta_status(conn, tenant_id, runs):
    """runs: iterable (id, status). -> {str(id): {"status_bayar": ..., "jumlah_pembayaran": n}}. Satu kueri untuk semua baris."""
    runs = [(r[0], r[1]) for r in runs]
    ids = [str(i) for i, st in runs if st == "posted"]
    ukur = {}
    if ids:
        for r in await conn.fetch(SQL_STATUS, tenant_id, ids):
            ukur[str(r["id"])] = r
    out = {}
    for i, st in runs:
        r = ukur.get(str(i))
        out[str(i)] = {"status_bayar": hitung(st, r["neto"] if r else 0, r["dibayar"] if r else 0),
                       "jumlah_pembayaran": int(r["jumlah"]) if r else 0}
    return out
