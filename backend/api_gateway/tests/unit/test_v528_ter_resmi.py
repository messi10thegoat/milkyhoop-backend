"""V528: tabel TER = Lampiran PP 58/2023. Tarif acuan = contoh Lampiran PMK 168/2023 (hlm. 32-44)."""
import pathlib
import re
from decimal import Decimal as D

import pytest

MIG = pathlib.Path(__file__).resolve().parents[3] / "migrations"
SQL = (MIG / "V528__ter_rates_pp58_resmi.sql").read_text()
BARIS = [(c, D(a), None if b == "NULL" else D(b), D(r)) for c, a, b, r in re.findall(r"\('([ABC])', (\d+), (\d+|NULL), ([\d.]+), 2024\)", SQL)]


def test_jumlah_dan_lapisan_bersambung():
    assert len(BARIS) == 125 and [sum(1 for x in BARIS if x[0] == k) for k in "ABC"] == [44, 40, 41]
    for k in "ABC":
        t = [x for x in BARIS if x[0] == k]
        assert t[0][1] == 0 and t[-1][2] is None and all(a[2] == b[1] and a[3] < b[3] for a, b in zip(t, t[1:]))


@pytest.mark.parametrize("k,bruto,tarif", [("A", 30080000, ".13"), ("A", 35080000, ".14"), ("A", 50080000, ".18"), ("A", 15500000, ".07"),
                                          ("A", 17500000, ".08"), ("A", 22500000, ".09"), ("C", 30000000, ".11"), ("A", 65605059, ".21"),
                                          ("B", 6800000, ".005")])
def test_tarif_contoh_resmi(k, bruto, tarif):
    [r] = [x[3] for x in BARIS if x[0] == k and x[1] < bruto and (x[2] is None or x[2] >= bruto)]
    assert r == D(tarif)


def test_aman_untuk_apply_mig_dan_ada_cadangan_serta_rollback():
    assert not re.search(r"^\s*(BEGIN|COMMIT|ROLLBACK)\s*;", SQL, re.M) and "ter_rates_bak_v528" in SQL
    r = (MIG / "V528__ter_rates_pp58_resmi_ROLLBACK.sql").read_text()
    assert "FROM ter_rates_bak_v528" in r and not re.search(r"^\s*(BEGIN|COMMIT)\s*;", r, re.M)
