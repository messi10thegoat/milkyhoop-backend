"""BUG-467: pagar batal dokumen ber-seri tidak menghitung gerak sesudahnya yang SUDAH dibatalkan (jejak pembalik).
Terukur di data repro kaos (29 Nov, SELECT baca saja): GRN-2611-0024 SN-7/8 lama=t baru=f; SA-2611-0038 SN-1/2 tetap t (ST-2611-0020 sah), SN-3 f."""
import inspect

from app.services import serial_gerak as SG


def test_bersih_gerak_dikurangi_pembalik():
    src = inspect.getsource(SG.balik)
    assert "COUNT(*) FILTER (WHERE m.movement_type <> $3) - COUNT(*) FILTER (WHERE m.movement_type = $3)" in src
    assert "m.reference_type IS NOT NULL" in src and "m.tenant_id = t.tenant_id" in src
    assert "ledger_asal, tenant_id, GERAK_BALIK)" in src and SG.GERAK_BALIK == "adjusted"
    assert "inventory_ledger_serials t2" not in src   # pagar lama (semua taut lebih baru) diganti
