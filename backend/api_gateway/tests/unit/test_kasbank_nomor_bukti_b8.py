"""B8 (flag gelap kasbank_nomor_bukti_v1): nomor bukti mutasi manual BKM/BKK-YYMM-NNNN dari get_next_journal_number, bulan = tanggal transaksi.
Flag mati = MT-acak lama + transaction_number NULL (identik perilaku lama)."""
import asyncio
import inspect
from datetime import date

from app.routers import kasbank_v2
from app.services import kasbank_tulis as KT


class _C:
    def __init__(self, flag):
        self.flag, self.q = flag, []

    async def fetchval(self, sql, *a):
        self.q.append((sql, a))
        if "tenant_features" in sql:
            return self.flag
        if "get_next_journal_number" in sql:
            awalan = "BKM" if "'BKM'" in sql else "BKK"
            return f"{awalan}-{a[1].strftime('%y%m')}-0001"
        raise AssertionError(sql)


def test_flag_nyala_bkm_bkk_ikut_bulan_tanggal_transaksi():
    c = _C(True)
    assert asyncio.run(KT.nomor_bukti(c, "t1", "in", date(2025, 4, 2))) == "BKM-2504-0001"
    assert asyncio.run(KT.nomor_bukti(c, "t1", "out", date(2026, 12, 31))) == "BKK-2612-0001"
    assert c.q[1] == ("SELECT get_next_journal_number($1, 'BKM', $2)", ("t1", date(2025, 4, 2)))


def test_flag_mati_none_tanpa_memakan_seri():
    c = _C(False)
    assert asyncio.run(KT.nomor_bukti(c, "t1", "in", date(2025, 4, 2))) is None
    assert not any("get_next_journal_number" in s for s, _ in c.q)


def test_penulis_memakai_nomor_bukti_dan_transaction_number_dan_mt_lama_cadangan():
    src = inspect.getsource(KT.tulis_tx_manual)
    assert "await nomor_bukti(conn, ctx[\"tenant_id\"], body.direction, body.transaction_date)" in src
    assert 'journal_number = nomor or f"MT-{uuid_module.uuid4().hex[:8].upper()}"' in src
    assert "transaction_number" in src and "ctx.get(\"user_id\"), nomor," in src


def test_fungsi_bt_mati_dihapus_dan_prefiks_tak_bentrok():
    assert not hasattr(kasbank_v2, "generate_transaction_number")
    src = inspect.getsource(KT)
    assert 'f"RV-{orig_je[\'journal_number\']}"' in src or "RV-{orig_je" in src      # void: RV-BKM-... tak bentrok pola ^BKM-YYMM-NNNN$
