"""BUG-508: rute draf Uang Masuk/Keluar terpetakan eksplisit ke kas_bank (salin pola mutasi manual): lihat C, simpan C, posting P, buang D."""
import re
from pathlib import Path

MW = Path(__file__).parents[2] / "app" / "middleware" / "permission_middleware.py"


def _pola():
    blok = re.search(r"ROUTE_PERMISSIONS[^=]*=\s*\[(.*?)\n\]", MW.read_text(encoding="utf-8"), re.S).group(1)
    return re.findall(r'\(r"([^"]+)",\s*\[([^\]]*)\],\s*"([^"]+)",\s*"([A-Z])"\)', blok)


def _cari(m, p):
    for rx, ms, mod, act in _pola():
        if m in re.findall(r'"(\w+)"', ms) and re.match(rx, p):
            return mod, act


def test_drafts_terpetakan():
    b = "/api/bank-accounts/abc"
    assert _cari("GET", b + "/drafts") == ("kas_bank", "R")
    assert _cari("POST", b + "/drafts") == ("kas_bank", "C")
    assert _cari("POST", b + "/drafts/d1/post") == ("kas_bank", "P")
    assert _cari("DELETE", b + "/drafts/d1") == ("kas_bank", "D")
