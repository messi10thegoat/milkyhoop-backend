"""Ekspor Buku Besar per akun xlsx/csv (antrean Akuntansi AMAN butir 1, sisa BB): berkas == layar (loader GET /api/ledger/{id}), flag gelap, izin pola ledger lama."""
import io
import pathlib
from datetime import date
from decimal import Decimal

from app.services import ekspor_laporan_akuntansi as ELA
from app.services import ekspor_laporan_persediaan as ELP
from app.schemas.ledger import AccountInfoResponse, LedgerEntryResponse

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _bb():
    akun = AccountInfoResponse(id="a", code="1-10100", name="Kas", account_type="ASSET", normal_balance="DEBIT")
    e = [LedgerEntryResponse(date=date(2026, 12, 2), journal_number="JU-1", journal_id="j1", description="Modal", debit=Decimal("1500000"),
                             credit=Decimal("0"), running_balance=Decimal("1600000"), source_type="manual"),
         LedgerEntryResponse(date=date(2026, 12, 3), journal_number="JK-2", journal_id="j2", description="Bayar", debit=Decimal("0"),
                             credit=Decimal("250000.5"), running_balance=Decimal("1349999.5"), source_type="expense")]
    return {"account": akun, "opening_balance": Decimal("100000"), "entries": e, "total_debit": Decimal("1500000"),
            "total_credit": Decimal("250000.5"), "closing_balance": Decimal("1349999.5")}


def test_tabel_buku_besar_saldo_awal_berjalan_dan_total_dari_loader():
    kolom, baris, bawah = ELA.tabel_buku_besar(_bb(), 0)
    assert kolom == ["Tanggal", "Nomor", "Keterangan", "Sumber", "Debit", "Kredit", "Saldo"]
    assert baris[0] == ["", "", "Saldo awal", "", "", "", "100.000"]
    assert baris[1] == ["2 Des 2026", "JU-1", "Modal", "manual", "1.500.000", "0", "1.600.000"]
    assert baris[2][6] == "1.350.000" and ["1-10100 Kas"] in bawah
    assert ["", "", "Total", "", "1.500.000", "250.001", "1.350.000"] in bawah


def test_csv_angka_mesin_sen_utuh_dan_xlsx():
    k, b, w = ELA.tabel_buku_besar(_bb(), 0)
    csv = ELP.bangun_csv(k, b, w).decode("utf-8")
    assert "Tanggal,Nomor,Keterangan,Sumber,Debit,Kredit,Saldo" in csv and "250000.5" in csv and "1349999.5" in csv and "Total" not in csv
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(ELP.bangun_xlsx("buku-besar", k, b, w))).active
    assert ws.title == "buku-besar" and ws["G2"].value == 100000


def test_rute_sebelum_detail_loader_sama_flag_dan_izin_tanpa_ubah_peta():
    from app.middleware.permission_middleware import izin_untuk_jalur
    r = (APP / "routers" / "ledger.py").read_text()
    i = r.index('@router.get("/{account_id}/export")')
    blok = r[i:r.index("@router.get", i + 10)]
    assert "await get_account_ledger(request, account_id" in blok and "ELA.FLAG" in blok and "FITUR_BELUM_AKTIF" in blok
    assert "ELA.tabel_buku_besar(d, presisi)" in blok
    assert izin_untuk_jalur("/api/ledger/00000000-0000-0000-0000-000000000001/export", "GET") == izin_untuk_jalur("/api/ledger/x", "GET") == ("ledger", "R")
