"""G13: parser OFX/QFX (SGML 1.x tanpa penutup + XML 2.x). Format 'ofx' sudah diizinkan CHECK V494 (tanpa migrasi)."""
from decimal import Decimal

from app.services import bankfeed_parser as BP

SGML = """OFXHEADER:100
DATA:OFXSGML
VERSION:102

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><BANKID>014<ACCTID>1234567890<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20261101<DTEND>20261130
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261103120000[+7:WIB]<TRNAMT>1500000.00<FITID>A1<NAME>TRSF E-BANKING CR<MEMO>PT MAJU JAYA INV-12</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261105<TRNAMT>-6500.00<FITID>A2<NAME>BIAYA ADM</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261110<TRNAMT>-2500.50<FITID>A3<MEMO>BI-FAST BIAYA</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>+10000000.00<DTASOF>20261130</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""

XML = """<?xml version="1.0"?><OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><ACCTID>99</ACCTID></BANKACCTFROM><BANKTRANLIST>
<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20261102</DTPOSTED><TRNAMT>-100.25</TRNAMT><FITID>X</FITID><NAME>KOPI</NAME></STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""


def test_sgml():
    h = BP.baca(SGML.encode(), "mutasi.ofx")
    assert h.format == "ofx" and not h.blocks and h.rekening_berkas == "1234567890" and h.saldo_akhir == Decimal("10000000.00")
    assert [(b.tanggal.isoformat(), b.arah, b.nominal, b.keterangan) for b in h.baris] == [
        ("2026-11-03", "masuk", Decimal("1500000.00"), "TRSF E-BANKING CR PT MAJU JAYA INV-12"),
        ("2026-11-05", "keluar", Decimal("6500.00"), "BIAYA ADM"),
        ("2026-11-10", "keluar", Decimal("2500.50"), "BI-FAST BIAYA")]


def test_xml_2x():
    h = BP.baca(XML.encode(), "x.ofx")
    assert h.format == "ofx" and len(h.baris) == 1 and h.baris[0].nominal == Decimal("100.25") and h.baris[0].arah == "keluar"


def test_ofx_tanpa_transaksi_dan_rusak():
    h = BP.baca(b"<OFX><BANKTRANLIST></BANKTRANLIST></OFX>", "x.ofx")
    assert h.blocks[0]["code"] == "BERKAS_KOSONG"
    h = BP.baca(b"<OFX><STMTTRN><DTPOSTED>bukan<TRNAMT>5</STMTTRN></OFX>", "x.ofx")
    assert h.blocks[0]["code"] == "BARIS_TAK_TERBACA"


def test_csv_lama_tak_berubah():
    h = BP.baca(b"tanggal,keterangan,jumlah\n2026-11-01,KOPI,-5000\n", "a.csv")
    assert h.format == "csv" and len(h.baris) == 1
