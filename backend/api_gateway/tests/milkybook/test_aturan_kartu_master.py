"""TIKET 6 Des: kartu master (buat_vendor/buat_barang/buat_pelanggan) hanya Setuju/Batal — agen tak boleh menawarkan 'Ubah'."""
from app.milkybook.inti.putaran import ATURAN_SISTEM


def test_aturan_kartu_master_tanpa_ubah():
    assert "KARTU MASTER (buat_vendor, buat_barang, buat_pelanggan)" in ATURAN_SISTEM
    assert 'Jangan menawarkan "Ubah"' in ATURAN_SISTEM
    assert "koreksinya di obrolan" in ATURAN_SISTEM
