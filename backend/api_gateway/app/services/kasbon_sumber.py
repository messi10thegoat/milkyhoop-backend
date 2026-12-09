"""Pagar akun sumber kasbon (flag gelap kasbon_sumber_kas_v1; pola Accurate): uang kasbon hanya boleh keluar dari akun kas/bank.
Hanya kiriman BARU (dan pratinjaunya); kasbon lama dan pembatalannya tak disentuh. Saldo awal tak memakai akun sumber."""
FLAG = "kasbon_sumber_kas_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_KAS_BANK = ("SELECT EXISTS (SELECT 1 FROM chart_of_accounts c WHERE c.id = $1 AND c.tenant_id = $2 AND c.account_type = 'ASSET' "
                "AND (c.is_cash IS TRUE OR EXISTS (SELECT 1 FROM bank_accounts b WHERE b.coa_id = c.id AND b.tenant_id = c.tenant_id "
                "AND b.is_active AND b.account_type <> 'credit_card')))")
KODE = "KASBON_SOURCE_BUKAN_KAS"
PESAN = "Akun sumber harus akun kas atau bank."


async def ditolak(conn, tid: str, akun_id) -> bool:
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        return False
    return (await conn.fetchval(SQL_KAS_BANK, akun_id, tid)) is not True
