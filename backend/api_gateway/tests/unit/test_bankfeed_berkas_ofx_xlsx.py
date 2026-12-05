"""5 Des 2026 (antrean Kas&Bank AMAN butir 1): OFX/QFX dan XLSX lewat jalur Bank Feed. Temuan: pembaca OFX (G13) tak pernah terjangkau -- unggahan .ofx ditolak
aturan lampiran DAN _muat_berkas hanya menerima .csv. XLSX = lembar pertama -> pembaca CSV generik, flag gelap bankfeed_xlsx_v1. Berkas nyata (openpyxl)."""
import asyncio
import io
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

openpyxl = pytest.importorskip("openpyxl")

from app import attachment_limits as AL
from app.services import bankfeed_parser as P
from app.services import bankfeed_impor as BI

OFX = b"""OFXHEADER:100
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261103<TRNAMT>1500000.00<FITID>A1<NAME>TRF MASUK</STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""


def xlsx(baris):
    wb = openpyxl.Workbook()
    for b in baris:
        wb.active.append(b)
    f = io.BytesIO(); wb.save(f)
    return f.getvalue()


BUKU = [["Tanggal", "Keterangan", "Jumlah", "Saldo"], [datetime(2026, 11, 3), "MASUK", 1500000.5, 3500000], [None, None, None, None],
        [datetime(2026, 11, 4), "ADMIN", -1.125, 3499999], ["05/11/2026", "TEKS", "-2.500,00", "3.497.499,00"]]


@pytest.mark.parametrize("nama,ct", [("m.ofx", "application/octet-stream"), ("m.OFX", "application/x-ofx"), ("m.qfx", "application/vnd.intu.qfx"), ("m.ofx", "")])
def test_unggahan_ofx_diterima_sebagai_teks(nama, ct):
    assert AL.tentukan_tipe_lampiran(nama, ct, OFX) == ("text/plain", "." + nama.rsplit(".", 1)[1].lower(), None)


def test_tipe_klien_ofx_tak_melonggarkan_ekstensi_lain():
    assert AL.tentukan_tipe_lampiran("a.pdf", "application/x-ofx", b"%PDF-1")[2] == "tipe_ditolak"
    assert AL.tentukan_tipe_lampiran("a.ofx", "text/html", OFX)[2] == "tipe_ditolak"
    assert AL.tentukan_tipe_lampiran("a.exe", "application/x-ofx", OFX)[2] == "tipe_ditolak"


def test_xlsx_dibaca_lewat_pembaca_generik():
    h = P.baca(xlsx(BUKU), "")
    assert h.format == "xlsx" and not h.blocks, h.blocks
    assert [(b.tanggal, b.nominal, b.arah) for b in h.baris] == [(date(2026, 11, 3), D("1500000.50"), "masuk"), (date(2026, 11, 4), D("1.12"), "keluar"),
                                                                 (date(2026, 11, 5), D("2500.00"), "keluar")]


def test_xlsx_rusak_dan_zip_bukan_workbook_diblok_bukan_galat():
    for isi in (b"PK\x03\x04rusak", ):
        assert P.baca(isi, "").blocks[0]["code"] == "FORMAT_TAK_DIKENALI"


def test_xlsx_terlalu_banyak_baris_atau_bom_diblok(monkeypatch):
    monkeypatch.setattr(P, "XLSX_MAKS_BARIS", 3)
    assert P.baca(xlsx(BUKU), "").blocks[0]["code"] == "BERKAS_TERLALU_BESAR"
    monkeypatch.setattr(P, "XLSX_MAKS_BARIS", 20000)
    monkeypatch.setattr(P, "XLSX_MAKS_URAI", 10)
    assert P.baca(xlsx(BUKU), "").blocks[0]["code"] == "BERKAS_TERLALU_BESAR"


class K:
    def __init__(self, ext, flag=False):
        self.ext, self.flag = ext, flag

    async def fetchrow(self, sql, *a):
        return {"uploaded_by": "u", "uploaded_at": datetime.now(timezone.utc), "file_extension": self.ext, "file_name": "m." + self.ext, "file_size": 10}

    async def fetchval(self, sql, *a):
        assert sql == BI.SQL_FLAG and a[1] == "bankfeed_xlsx_v1"
        return self.flag


def muat(monkeypatch, ext, isi, flag=False):
    async def baca(row): return isi
    monkeypatch.setattr(BI, "baca_isi_dokumen", baca)
    bl = []
    r = asyncio.run(BI._muat_berkas(K(ext, flag), "t", "u", uuid.uuid4(), bl))
    return r, [b["code"] for b in bl]


@pytest.mark.parametrize("ext", ["csv", "ofx", "qfx"])
def test_csv_ofx_qfx_diterima_tanpa_flag(monkeypatch, ext):
    assert muat(monkeypatch, ext, b"x") == (b"x", [])


def test_xlsx_hanya_dengan_flag(monkeypatch):
    isi = xlsx(BUKU)
    assert muat(monkeypatch, "xlsx", isi) == (None, ["FORMAT_TAK_DIDUKUNG"])
    assert muat(monkeypatch, "xlsx", isi, flag=True) == (isi, [])
    assert muat(monkeypatch, "csv", isi) == (None, ["FORMAT_TAK_DIDUKUNG"])        # Excel menyamar .csv tak melewati flag
    assert muat(monkeypatch, "xls", b"x", flag=True) == (None, ["FORMAT_TAK_DIDUKUNG"])
