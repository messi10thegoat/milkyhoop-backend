"""#4/#5 dua tampilan arah rekonsiliasi: murni (susun_sisi) + rute + izin. Read-only."""
from datetime import date
from decimal import Decimal

from app.services import kasbank_rekon_laporan as K


def _j(tgl, ket, jml, cocok, p=None):
    return {"id": ket, "tanggal": date(2026, 11, tgl), "keterangan": ket, "referensi": None, "jumlah": Decimal(jml), "cocok": cocok,
            "p_tanggal": date(2026, 11, tgl) if p else None, "p_keterangan": p, "p_jumlah": Decimal(abs(Decimal(jml))) if p else None, "p_tipe": ("credit" if Decimal(jml) > 0 else "debit") if p else None}


def _k(tgl, ket, jml, tipe, st, p=None):
    return {"id": ket, "tanggal": date(2026, 11, tgl), "keterangan": ket, "referensi": "R", "jumlah": Decimal(jml), "tipe": tipe, "status_koran": st,
            "p_tanggal": date(2026, 11, tgl) if p else None, "p_keterangan": p, "p_referensi": "ref" if p else None}


def test_sisi_jurnal_cocok_belum_dan_total():
    rows = [_j(1, "A", "100", True, "KORAN A"), _j(2, "B", "-30", False), _j(3, "C", "-20", True, "KORAN C")]
    r = K.susun_sisi("jurnal", "semua", rows)
    assert r["jumlah"] == 3 and r["total_cocok"] == 80 and r["total_belum"] == -30 and r["total"] == 50
    assert [b["status"] for b in r["baris"]] == ["cocok", "belum", "cocok"] and r["baris"][1]["pasangan"] is None
    assert r["baris"][2]["pasangan"]["jumlah"] == -20          # koran debit = keluar (negatif)
    b = K.susun_sisi("jurnal", "belum", rows)
    assert b["jumlah"] == 1 and b["baris"][0]["keterangan"] == "B" and b["total_cocok"] == 0


def test_sisi_koran_debit_negatif_dan_tiga_status():
    rows = [_k(1, "X", "50", "credit", "matched", "BUKU X"), _k(2, "Y", "40", "debit", "unmatched"), _k(3, "Z", "10", "debit", "excluded")]
    r = K.susun_sisi("koran", "semua", rows)
    assert [b["status"] for b in r["baris"]] == ["cocok", "belum", "dikecualikan"]
    assert r["total_cocok"] == 50 and r["total_belum"] == -40 and r["total"] == 10     # dikecualikan tak masuk total
    assert r["baris"][0]["pasangan"]["keterangan"] == "BUKU X" and r["baris"][1]["jumlah"] == -40
    assert K.susun_sisi("koran", "cocok", rows)["jumlah"] == 1


def test_csv_sisi_memuat_judul_baris_dan_total():
    r = K.susun_sisi("koran", "semua", [_k(1, "X", "50", "credit", "matched", "BUKU X")])
    r["rekening"] = "BCA"
    c = K.csv_sisi(r, "BCA")
    assert "Rekening Koran terhadap Jurnal" in c and "BUKU X" in c and "Total cocok" in c


def test_sql_sisi_tersaring_tenant_dan_jurnal_efektif():
    assert "is_effective_journal(je.id)" in K.SQL_SISI_JURNAL and "bt.tenant_id = $3" in K.SQL_SISI_JURNAL and "bsl.tenant_id = $3" in K.SQL_SISI_JURNAL
    assert "bsl.tenant_id = $2" in K.SQL_SISI_KORAN and "bsl.session_id = $1" in K.SQL_SISI_KORAN


def test_rute_detail_ada_di_sumber_dan_izin_sama_dengan_report():
    import pathlib
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    src = (pathlib.Path(K.__file__).parent.parent / "routers" / "bank_reconciliation.py").read_text()   # router tak bisa diimpor lokal (python-multipart); gerbang server bisa
    assert '@router.get("/sessions/{session_id}/report/detail")' in src and "SQL_SISI_JURNAL" in src and "SQL_SISI_KORAN" in src
    p = "/api/bank-reconciliation/sessions/00000000-0000-0000-0000-000000000000/report/detail"
    assert f(p, "GET") == f(p.replace("/detail", ""), "GET") == ("kas_bank", "R")
