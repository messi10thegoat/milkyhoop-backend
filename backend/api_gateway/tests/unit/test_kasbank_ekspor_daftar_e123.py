"""E1-E3 ekspor laporan rekon C3 / daftar setoran C4 / daftar berulang C5. Data nyata dari rute yang sama; uji nyata PG: scripts/ops/uji-nyata-kasbank-e123.py."""
import io
import pathlib
from decimal import Decimal as D

from app.services import ekspor_kasbank as EK
from app.services import kasbank_ekspor_daftar as KED
from app.services import kasbank_rekon_laporan as KRL

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _lap():
    row = lambda tgl, ket, ref, j, buku=True: {("transaction_date" if buku else "date"): tgl, "description": ket, ("reference_number" if buku else "reference"): ref,
                                                "amount": abs(j), "type": "debit" if j < 0 else "credit"}
    sesi = {"account_name": "BCA", "statement_date": "2026-11-01", "statement_end_date": "2026-11-30", "statement_ending_balance": D("10000000"), "status": "completed"}
    return KRL.susun(sesi, D("10500000"), [row("2026-11-29", "Setoran", "S1", D("700000"))], [row("2026-11-10", "Cocok", None, D("-100000"), False)], [])


def test_rekon_tabel_grup_dan_ringkasan_sama_dengan_laporan():
    lap = _lap()
    kolom, baris, bawah = KED.tabel_rekon(lap, 0)
    assert kolom == ["Bagian", "Tanggal", "Keterangan", "Referensi", "Jumlah"]
    assert [b[0] for b in baris] == ["Belum cair (buku)", "Tercocok"] and len(baris) == 2
    assert baris[0][4].nilai == D("700000") and baris[1][4].nilai == D("-100000")
    isi = dict((r[0], r[1]) for r in bawah if len(r) == 2)
    assert isi["Saldo rekening koran"] == lap["ringkasan"]["saldo_rekening_koran_text"] and isi["Selisih"] == lap["ringkasan"]["selisih_text"]
    assert isi["Saldo buku"] == lap["ringkasan"]["saldo_buku_text"] and isi["Rekening"] == "BCA"


def test_setoran_tabel_total_hanya_aktif_dan_label():
    data = [{"nomor": "SET-1", "deposit_date": "2026-12-01", "bank_nama": "BCA", "penampung_nama": "Dana Belum Disetor", "jumlah_item": 3, "total": 3_000_000, "memo": None, "status": "posted"},
            {"nomor": "SET-2", "deposit_date": "2026-12-02", "bank_nama": "BCA", "penampung_nama": None, "jumlah_item": 1, "total": 500_000, "memo": "x", "status": "void"}]
    kolom, baris, bawah = KED.tabel_setoran(data, 0)
    assert len(kolom) == len(baris[0]) == 8 and baris[0][6] == "Disetor" and baris[1][6] == "Dibatalkan" and baris[0][5].nilai == D("3000000")
    assert ["Jumlah setoran", 2] in bawah and ["Total setoran aktif", "3.000.000"] in bawah        # void tak dijumlah


def test_berulang_tabel_arah_status_dan_total():
    d = lambda n, arah, amt, st: {"nama": n, "bank_account_name": "BCA", "contra_account_name": "Sewa", "amount": amt, "frekuensi_text": "Tiap bulan", "next_date": "2026-12-10",
                                  "last_date": None, "status": st, "jumlah_dibuat": 2, "payload": {"direction": arah}}
    kolom, baris, bawah = KED.tabel_berulang([d("Sewa", "out", 2_000_000, "active"), d("Bunga", "in", 150_000, "paused")], 0, False)
    assert len(kolom) == len(baris[0]) == 10 and baris[0][2] == "Keluar" and baris[1][2] == "Masuk" and baris[1][8] == "Dijeda"
    assert ["Total masuk", "150.000"] in bawah and ["Total keluar", "2.000.000"] in bawah
    assert ["Laporan", "Transaksi Berulang (jatuh tempo)"] in KED.tabel_berulang([], 0, True)[2]


def test_berkas_csv_dan_xlsx_terbentuk():
    kolom, baris, bawah = KED.tabel_rekon(_lap(), 0)
    r = EK.respons_ekspor("csv", "rekonsiliasi", "rekonsiliasi-x", kolom, baris, bawah)
    assert r.headers["X-Ekspor-Jumlah"] == "2" and "rekonsiliasi-x.csv" in r.headers["Content-Disposition"]
    assert b"700000" in r.body and "Belum cair (buku)".encode() in r.body
    x = EK.respons_ekspor("xlsx", "rekonsiliasi", "rekonsiliasi-x", kolom, baris, bawah)
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(x.body)).active
    assert ws.max_row >= 3 and ws.cell(2, 5).value == 700000


def test_kabel_rute_dan_urutan():
    dep = (APP / "routers" / "bank_deposits.py").read_text()
    assert dep.index('@router.get("/export")') < dep.index('@router.get("/{setoran_id}")')              # /export tak tertelan /{id}
    assert "KS.SQL_DAFTAR, ctx[\"tenant_id\"], EK.MAKS_BARIS + 1, 0" in dep and "await KS.siap(conn" in dep.split("async def ekspor")[1].split("@router")[0]
    ber = (APP / "routers" / "bank_recurring.py").read_text()
    assert ber.index('@router.get("/export")') < ber.index('@router.get("/{templat_id}")')
    assert "status = 'active' AND next_date <= $2" in ber.split("async def ekspor")[1].split("@router")[0] and "KB.perkaya(conn" in ber.split("async def ekspor")[1].split("@router")[0]
    rek = (APP / "routers" / "bank_reconciliation.py").read_text()
    assert 'Literal["json", "csv", "xlsx"] = Query("json")):\n    """C3-laporan' in rek and "KED.tabel_rekon(lap, presisi)" in rek
    for f in (dep, ber):
        assert 'format not in ("xlsx", "csv")' in f
    mw = (APP / "middleware" / "permission_middleware.py").read_text()
    assert '(r"^/api/bank-deposits(/[^/]+)?$", ["GET"], "kas_bank", "R")' in mw and '(r"^/api/bank-recurring(/[^/]+)?$", ["GET"], "kas_bank", "R")' in mw   # /export tercakup, izin sama
