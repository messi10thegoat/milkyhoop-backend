"""Akun giro dibuat MALAS per tenant (B1, arahan MASTER 3 Des): V522 hanya skema + fungsi SQL idempoten pastikan_akun_giro
(SATU sumber; juga dipanggil MASTER sesudah menyalakan flag aksipage_giro_v1). Tenant lama tak tersentuh sampai giro diaktifkan."""

from __future__ import annotations

from typing import Optional


async def akun_giro_ada(conn, tenant_id: str, peran: str) -> Optional[str]:
    """BACA SAJA (aman di transaksi readonly/pratinjau): id CoA peran giro bila sudah dibuat."""
    v = await conn.fetchval("SELECT account_id FROM account_roles WHERE tenant_id = $1 AND role_key = $2", tenant_id, peran)
    return str(v) if v else None


async def pastikan_akun_giro(conn, tenant_id: str, peran: str) -> Optional[str]:
    """MENULIS bila belum ada (transaksi pemanggil). None bila tenant tanpa induk header / rentang kode habis."""
    v = await conn.fetchval("SELECT pastikan_akun_giro($1, $2)", tenant_id, peran)
    return str(v) if v else None
