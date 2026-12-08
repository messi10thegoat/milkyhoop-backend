"""Void penyesuaian Hitung fisik: predikat & penulis. Perilaku DB nyata diuji di salinan (hitung fisik -> void, 16 cek)."""
import inspect

import pytest

from app.services import jaga_rekonsiliasi as JR
from app.services import kasbank_daftar as KD
from app.services import kasbank_tulis as KT
from app.services import kasbank_void_bisa as KVB


def test_predikat_batal_berflag_dan_daftar_tetap_manual():
    for s in (KT.SQL_MUTASI_VOID, KVB.SQL, KD.SQL_SATU):
        assert KT.ASAL_BATAL in s
    assert KT.ASAL_PENYESUAIAN not in KD.SQL_MANUAL                       # daftar & kartu uang masuk/keluar tak berubah
    for h in ("kasbank_hitung_fisik_kas_v1", "tf.enabled", "jp.source_type = 'ADJUSTMENT'", "jp.source_id = bt.bank_account_id",
              "jp.tenant_id = bt.tenant_id"):
        assert h in KT.ASAL_PENYESUAIAN


def test_rekonsiliasi_juga_dicocokkan_ke_id_baris():
    assert "(je.source_id = $2::uuid OR bt.id = $2::uuid)" in JR.SQL_KEADAAN


@pytest.mark.parametrize("tx,ya", [({"transaction_type": "adjustment", "reference_type": "adjustment"}, True),
                                   ({"transaction_type": "deposit", "reference_type": None}, False),
                                   ({"transaction_type": "adjustment", "reference_type": "reconciliation"}, False)])
def test_penyesuaian(tx, ya):
    assert KT.penyesuaian(tx) is ya


def test_penulis_memakai_sumber_adjustment_dan_cermin_adjustment():
    s = inspect.getsource(KT.tulis_void_manual)
    assert '"ADJUSTMENT" if penyesuaian(tx) else "BANK_TRANSACTION"' in s and 'mirror_type = "adjustment" if penyesuaian(tx)' in s
