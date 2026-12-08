"""SATU penetral injeksi formula spreadsheet untuk semua ekspor CSV/XLSX. Hanya sel TEKS: awalan = + - @ TAB CR diberi '.
Angka/tanggal (bukan str) dan teks yang murni angka ("-5.000", "-Rp 1.250,50", "-") apa adanya."""
import csv
import re

_AWAL_RUMUS = ("=", "+", "-", "@", "\t", "\r")
_TEKS_ANGKA = re.compile(r"^[-+]?\s*(Rp\s?)?[-+]?\d[\d.,]*\s*%?$|^-+$")


def netral(v):
    if isinstance(v, str) and v.startswith(_AWAL_RUMUS) and not _TEKS_ANGKA.match(v):
        return "'" + v
    return v


class PenulisCsv:
    """csv.writer yang menetralkan tiap sel."""

    def __init__(self, berkas, **opsi):
        self._w = csv.writer(berkas, **opsi)

    def writerow(self, baris):
        self._w.writerow([netral(x) for x in baris])
