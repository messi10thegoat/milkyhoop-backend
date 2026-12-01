"""BUG-487a: HPP per satuan selalu 2 desimal tetap (hanya teks)."""
from decimal import Decimal
import pytest
from app.services.teks_laporan_persediaan import hpp_satuan


@pytest.mark.parametrize("x,h", [(12000, "12.000,00"), ("11863.25", "11.863,25"), (500.5, "500,50"), (0, "0,00"),
                                 (None, None), (-5000, "(5.000,00)"), (Decimal("1234567.005"), "1.234.567,01")])
def test_hpp_satuan(x, h):
    assert hpp_satuan(x) == h
