"""Saldo buku rekening kas/bank — SATU definisi (Law 1/16/21): Σ debit−kredit jurnal EFEKTIF pada CoA rekening, tenant sama.

Dipakai /bank-accounts (daftar, ringkas, detail) dan /bank-reconciliation/accounts supaya angka kedua halaman identik.
bank_accounts.current_balance = cache DEPRECATED; jangan dibaca untuk tampilan.
"""


def lateral_saldo_buku(tenant_param: str, alias_ba: str = "ba", alias: str = "lb", per_tanggal_param: str = "") -> str:
    """Potongan SQL `LEFT JOIN LATERAL (...) lb ON true` → kolom lb.ledger_balance. per_tanggal_param: saldo s.d. tanggal itu (NULL = semua)."""
    batas = f"\n                      AND ({per_tanggal_param}::date IS NULL OR je.journal_date <= {per_tanggal_param}::date)" if per_tanggal_param else ""
    return f"""LEFT JOIN LATERAL (
                    SELECT COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) AS ledger_balance
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE jl.account_id = {alias_ba}.coa_id
                      AND is_effective_journal(je.id)
                      AND je.tenant_id = {tenant_param}{batas}
                ) {alias} ON true"""
