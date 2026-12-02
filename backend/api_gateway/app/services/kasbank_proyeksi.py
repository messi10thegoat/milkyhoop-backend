"""G9: flag gelap kasbank_proyeksi_efektif_v1 -- saldo awal proyeksi arus kas memakai jurnal EFEKTIF (POSTED + is_effective_journal), sama dengan /balance Kas&Bank.
Flag mati = perilaku lama persis (POSTED saja). Tanpa migrasi."""
FLAG = "kasbank_proyeksi_efektif_v1"


async def proyeksi_efektif_aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True
