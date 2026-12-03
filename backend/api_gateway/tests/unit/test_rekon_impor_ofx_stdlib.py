"""Impor OFX sesi rekonsiliasi: pembaca stdlib (tanpa ofxparse, yang TIDAK ada di image prod; 3 Des 2026: tiap unggahan .ofx = 500 "OFX parsing not available").
Tes dijalankan dengan ofxparse DIPAKSA tidak ada (sys.modules[...] = None) = lingkungan setara prod; bukan mock parser."""
import ast
import pathlib
import re
import sys
from decimal import Decimal

import pytest

from app.services import bankfeed_parser as P

ROOT = pathlib.Path(P.__file__).resolve().parent.parent          # .../app
SGML = """OFXHEADER:100
DATA:OFXSGML
VERSION:102

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><BANKID>014<ACCTID>1234567890<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261103120000[7:WIB]<TRNAMT>1500000.75<FITID>A1<NAME>TRF MASUK<MEMO>PELUNASAN INV-1
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261105<TRNAMT>-250000.00<FITID>A2<NAME>BIAYA ADM
<STMTTRN><TRNTYPE>OTHER<DTPOSTED>20261106<TRNAMT>0.00<FITID>A3<NAME>INFO SALDO
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>bukan-tanggal<TRNAMT>-5.00<FITID>A4<NAME>RUSAK TANGGAL
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261107<TRNAMT>abc<FITID>A5<NAME>RUSAK JUMLAH
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261108<TRNAMT>+75.00<FITID>A6
</BANKTRANLIST><LEDGERBAL><BALAMT>1250000.00<DTASOF>20261130</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""
XML = """<?xml version="1.0" encoding="UTF-8"?><?OFX OFXHEADER="200" VERSION="211" SECURITY="NONE" OLDFILEUID="NONE" NEWFILEUID="NONE"?>
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><ACCTID>99</ACCTID></BANKACCTFROM><BANKTRANLIST>
<STMTTRN><TRNTYPE>CREDIT</TRNTYPE><DTPOSTED>20261103</DTPOSTED><TRNAMT>1500000.00</TRNAMT><FITID>X1</FITID><NAME>TRF MASUK</NAME><MEMO>INV-9</MEMO></STMTTRN>
<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20261104</DTPOSTED><TRNAMT>-40000.00</TRNAMT><FITID>X2</FITID><NAME>BIAYA</NAME></STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""


@pytest.fixture(autouse=True)
def tanpa_ofxparse(monkeypatch):
    """Meniru prod: `import ofxparse` -> ImportError, walau terpasang di mesin ini."""
    monkeypatch.setitem(sys.modules, "ofxparse", None)
    with pytest.raises(ImportError):
        import ofxparse  # noqa: F401


def test_sgml_aturan_impor_sesi_urut_berkas():
    r = P.ofx_baris_sesi(SGML.encode())
    assert [x["jenis"] for x in r] == ["baris", "baris", "nol", "galat", "galat", "baris"]
    a, b, nol, g1, g2, c = r
    assert (a["tanggal"].isoformat(), a["jumlah"], a["kredit"], a["referensi"]) == ("2026-11-03", Decimal("1500000.75"), True, "A1")   # sampai sen (unit rekon V523; dulu int memotong .75)
    assert a["deskripsi"] == "PELUNASAN INV-1"                                                   # MEMO diutamakan atas NAME
    assert (b["deskripsi"], b["jumlah"], b["kredit"]) == ("BIAYA ADM", 250000, False)             # tanpa MEMO -> NAME; negatif = debit
    assert nol["jenis"] == "nol" and nol["deskripsi"] == "INFO SALDO"                              # SITUS 1209: nol = BENIGN, bukan galat dan bukan baris
    assert g1["pesan"] and g2["pesan"] and g1["n"] == 4 and g2["n"] == 5                           # galat per baris, berkas lanjut
    assert (g1["alasan"], g2["alasan"]) == ("unparseable_date", "unparseable_amount")              # kelas PARSE (kontrak status router), bukan row_exception
    assert (c["deskripsi"], c["jumlah"], c["kredit"]) == ("No description", 75, True)              # tanpa MEMO/NAME -> 'No description'; '+75' sah


def test_xml_2x_terbaca_sama():
    r = P.ofx_baris_sesi(XML.encode())
    assert [(x["jenis"], x["jumlah"], x["kredit"], x["referensi"], x["deskripsi"]) for x in r] == [
        ("baris", 1500000, True, "X1", "INV-9"), ("baris", 40000, False, "X2", "BIAYA")]


def test_bukan_ofx_atau_kosong_lempar_valueerror_untuk_400():
    for isi in (b"", b"tanggal,keterangan,jumlah\n2026-11-01,x,5\n", b"<OFX><BANKTRANLIST></BANKTRANLIST></OFX>", b"\x00\x01\x02 bukan teks"):
        with pytest.raises(ValueError):
            P.ofx_baris_sesi(isi)


def test_satu_pembaca_dengan_bank_feed_himpunan_baris_sama():
    """Koherensi: baris sah impor sesi == baris Bank Feed untuk berkas bersih yang sama (tanggal, nominal, arah)."""
    for isi in (XML.encode(),):
        sesi = sorted((x["tanggal"], Decimal(x["jumlah"]), "masuk" if x["kredit"] else "keluar") for x in P.ofx_baris_sesi(isi) if x["jenis"] == "baris")
        feed = sorted((b.tanggal, b.nominal, b.arah) for b in P.baca(isi, "x.ofx").baris)
        assert sesi == feed


def test_perbedaan_kebijakan_disengaja_bank_feed_blok_semua_impor_sesi_lewati_baris():
    h = P.baca(SGML.encode(), "x.ofx")
    assert any(b["code"] == "BARIS_TAK_TERBACA" for b in h.blocks)                               # Bank Feed: satu baris rusak/nol -> berkas diblok
    assert sum(1 for x in P.ofx_baris_sesi(SGML.encode()) if x["jenis"] == "baris") == 3          # impor sesi: baris sah tetap masuk


def _impor_pihak_ketiga_dalam_try_importerror():
    std = set(sys.stdlib_module_names)
    hasil = {}
    for f in ROOT.rglob("*.py"):
        try:
            t = ast.parse(f.read_text())
        except SyntaxError:
            continue
        for n in ast.walk(t):
            if isinstance(n, ast.Try) and any(h.type is not None and re.search(r"ImportError|ModuleNotFoundError", ast.dump(h.type)) for h in n.handlers):
                for s in n.body:
                    for m in ast.walk(s):
                        nm = [a.name.split(".")[0] for a in m.names] if isinstance(m, ast.Import) else (
                            [m.module.split(".")[0]] if isinstance(m, ast.ImportFrom) and m.level == 0 and m.module else [])
                        for x in nm:
                            if x not in std and x != "app":
                                hasil.setdefault(x, set()).add(f"{f.relative_to(ROOT)}:{m.lineno}")
    return hasil


# Paket internal repo / dipasang lewat nama lain (diukur ADA di image prod 3 Des 2026) + SATU opsional yang diketahui TIDAK ada (HEIC, gagal anggun):
DIKECUALIKAN = {"accounting_kernel", "backend", "milkyhoop_protos", "grpc", "pillow_heif"}


def test_pagar_impor_di_try_importerror_wajib_ada_di_requirements():
    """Pola yang menyembunyikan bug OFX: pustaka diimpor di try/except ImportError tapi tak ada di requirements.txt -> fitur mati diam-diam (500)."""
    req = set()
    for ln in (ROOT.parent / "requirements.txt").read_text().splitlines():
        ln = ln.split("#")[0].strip()
        if ln:
            req.add(re.split(r"[=<>\[ ;~!]", ln)[0].lower().replace("-", "_"))
    liar = {k: v for k, v in _impor_pihak_ketiga_dalam_try_importerror().items() if k.lower().replace("-", "_") not in req and k not in DIKECUALIKAN}
    assert not liar, f"pustaka diimpor dalam try/except ImportError tapi TIDAK di requirements.txt (fitur mati diam-diam di prod): {liar}"


def test_tak_ada_modul_app_yang_mengimpor_ofxparse_lagi():
    for f in ROOT.rglob("*.py"):
        assert not re.search(r"^\s*(import|from)\s+ofxparse\b", f.read_text(), re.M), f"{f.relative_to(ROOT)} mengimpor ofxparse (tak ada di prod)"


def test_router_impor_sesi_memakai_pembaca_stdlib_bukan_ofxparse():
    src = (ROOT / "routers" / "bank_reconciliation.py").read_text()                              # router tak bisa diimpor lokal (python-multipart); gerbang server bisa
    assert "ofx_baris_sesi" in src and "ofxparse" not in src.replace("TANPA ofxparse", "").replace("ofxparse: pustaka", "")
    assert "OFX parsing not available" not in src.replace("SELALU 500 \"OFX parsing not available\"", "")
    assert 'detail=f"Failed to parse OFX: {str(e)}"' in src                                      # berkas bukan OFX -> 400 (bukan 500)
