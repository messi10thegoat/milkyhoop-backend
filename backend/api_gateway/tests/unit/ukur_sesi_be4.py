"""PROBE sementara (BE4, 10 Des): ukur perilaku NYATA impor sesi rekonsiliasi per format. Jalankan: pytest -s tests/unit/ukur_sesi_be4.py"""
import io, json, pathlib, sys, uuid, asyncio
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from test_rekon_impor_fixture_angka import impor, FIX, BR, Kon  # noqa

DATA = pathlib.Path(__file__).parent / "data"


def ukur(monkeypatch, nama, isi, **cfg):
    try:
        h, b = impor(monkeypatch, nama, isi, **cfg)
        return f"OK imported={h.lines_imported} errors_total={h.errors_total} benign={getattr(h, 'lines_skipped_benign', None)} first={b[:2]} last={b[-1:] }"
    except HTTPException as e:
        return f"HTTP {e.status_code}: {str(e.detail)[:140]}"
    except Exception as e:  # noqa
        return f"EXC {type(e).__name__}: {str(e)[:140]}"


OFX_SGML = b"""OFXHEADER:100
DATA:OFXSGML
VERSION:102
CHARSET:1252

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261103120000<TRNAMT>1500000.50<FITID>A1<MEMO>TRF MASUK PELUNASAN
</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261104<TRNAMT>-2500<FITID>A2<NAME>BIAYA ADM
</STMTTRN>
<STMTTRN><TRNTYPE>OTHER<DTPOSTED>20261105<TRNAMT>0<FITID>A3<MEMO>NOL
</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>BUKANTGL<TRNAMT>-100<FITID>A4<MEMO>RUSAK TGL
</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261106<TRNAMT>-1.500,25<FITID>A5<MEMO>ID-ID DESIMAL
</STMTTRN>
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""


def test_ukur(monkeypatch):
    kasus = {
        "bca_feb csv": ("b.csv", (FIX / "bca_feb2026.csv").read_bytes(), dict(amount_column="Jumlah", balance_column="Saldo")),
        "bca_feb csv tanpa kolom (config minimal)": ("b.csv", (FIX / "bca_feb2026.csv").read_bytes(), {}),
        "klikbca csv (sesi, tanpa skip_rows)": ("k.csv", (FIX / "klikbca_okt2026.csv").read_bytes(), dict(amount_column="Jumlah", balance_column="Saldo", reference_column="id_baris")),
        "klikbca csv skip_rows=4": ("k.csv", (FIX / "klikbca_okt2026.csv").read_bytes(), dict(amount_column="Jumlah", balance_column="Saldo", skip_rows=4)),
        "ofx sgml": ("o.ofx", OFX_SGML, dict(format="auto")),
        "qfx": ("o.qfx", OFX_SGML, dict(format="auto")),
        "qif ekstensi": ("o.qif", b"!Type:Bank\nD03/11/2026\nT-1000.00\nPTes\n^\n", dict(format="auto")),
        "qif format=qif nama csv": ("o.csv", b"!Type:Bank\nD03/11/2026\nT-1000.00\nPTes\n^\n", dict(format="qif")),
        "xlsx r1": ("r1.xlsx", (DATA / "r1-judul-panjang.xlsx").read_bytes(), dict()),
        "xlsx r2": ("r2.xlsx", (DATA / "r2-judul-nama.xlsx").read_bytes(), dict()),
        "csv tanpa ekstensi": ("mutasi", (FIX / "id_ID.csv").read_bytes(), dict(amount_column="Jumlah", decimal_separator=",")),
        "csv id-ID tanpa decimal_separator": ("id.csv", (FIX / "id_ID.csv").read_bytes(), dict(amount_column="Jumlah")),
        "xlsx dg format csv": ("r1.xlsx", (DATA / "r1-judul-panjang.xlsx").read_bytes(), dict(format="csv")),
    }
    for n, (nama, isi, cfg) in kasus.items():
        print(f"UKUR | {n} | {ukur(monkeypatch, nama, isi, **cfg)}")
    # config rusak / kosong lewat rute langsung
    for ket, conf in {"config bukan JSON": "{bukan", "config {}": "{}", "config []": "[]", "config null": "null"}.items():
        k = Kon()
        class P:
            def acquire(self):
                class C:
                    async def __aenter__(s): return k
                    async def __aexit__(s, *x): return False
                return C()
        async def gp(): return P()
        monkeypatch.setattr(BR, "get_pool", gp)
        from starlette.requests import Request
        r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""})
        r.state.user = {"tenant_id": "t", "user_id": str(uuid.uuid4())}
        try:
            h = asyncio.run(BR.import_statement(r, uuid.uuid4(), UploadFile(io.BytesIO((FIX / "id_ID.csv").read_bytes()), filename="x.csv"), conf))
            print(f"UKUR | {ket} | OK imported={h.lines_imported} errors_total={h.errors_total}")
        except HTTPException as e:
            print(f"UKUR | {ket} | HTTP {e.status_code}: {str(e.detail)[:100]}")
        except Exception as e:  # noqa
            print(f"UKUR | {ket} | EXC {type(e).__name__}: {str(e)[:100]}")
