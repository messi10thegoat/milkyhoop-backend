"""L1 Laporan Kas&Bank: Penerimaan & Pembayaran per Bank (pola Accurate "Ringkasan/Rincian Penerimaan/Pembayaran per Bank"). READ ONLY, journal-derived, tanpa migrasi.
Sumber = jurnal EFEKTIF yang menyentuh akun CoA rekening (POSTED + is_effective_journal), per JURNAL: net kas = Σ(debit - kredit) akun rekening itu.
arah=in -> net > 0 (penerimaan), arah=out -> net < 0 (pembayaran, ditampilkan positif). Jurnal saldo awal tak dihitung (bukan penerimaan/pembayaran).
`susun` MURNI; angka mentah tetap, *_text ADITIF. Ringkasan = total per rekening (+ per bulan bila per=bulan); rincian = baris jurnal per rekening + total."""
from decimal import Decimal

from .report_engine.cash_flow import SUMBER_SALDO_AWAL
from .teks_giro_anggaran import uang_text

SQL = """SELECT ba.id AS bank_id, ba.account_name, je.id AS jurnal_id, je.journal_date, je.journal_number, je.source_type, je.description,
       SUM(jl.debit - jl.credit) AS net
FROM bank_accounts ba
JOIN journal_lines jl ON jl.account_id = ba.coa_id
JOIN journal_entries je ON je.id = jl.journal_id AND je.tenant_id = ba.tenant_id AND je.status = 'POSTED' AND is_effective_journal(je.id)
WHERE ba.tenant_id = $1 AND ($2::uuid IS NULL OR ba.id = $2::uuid) AND je.journal_date BETWEEN $3 AND $4
  AND je.source_type <> ALL($5::text[])
GROUP BY ba.id, ba.account_name, je.id, je.journal_date, je.journal_number, je.source_type, je.description
ORDER BY ba.account_name, je.journal_date, je.journal_number"""
ARGS_SALDO_AWAL = SUMBER_SALDO_AWAL


def susun(arah: str, mode: str, rows: list, per: str = "none") -> dict:
    """rows = baris SQL (dict-like). -> {arah, mode, total, jumlah_transaksi, rekening:[{bank_account_id, nama, total, jumlah_transaksi, (bulan|baris)}]}."""
    masuk = arah == "in"
    per_bank: dict = {}
    for r in rows:
        net = Decimal(str(r["net"]))
        if (net > 0) != masuk or net == 0:
            continue
        jml = net if masuk else -net
        b = per_bank.setdefault(str(r["bank_id"]), {"bank_account_id": str(r["bank_id"]), "nama": r["account_name"], "total": Decimal(0), "jumlah_transaksi": 0,
                                                     "_baris": [], "_bulan": {}})
        b["total"] += jml
        b["jumlah_transaksi"] += 1
        tgl = r["journal_date"]
        if mode == "rincian":
            b["_baris"].append({"tanggal": str(tgl), "nomor": r["journal_number"], "sumber": r["source_type"], "keterangan": r["description"],
                                "jumlah": jml, "jumlah_text": uang_text(jml)})
        elif per == "bulan":
            k = f"{tgl.year:04d}-{tgl.month:02d}"
            m = b["_bulan"].setdefault(k, {"bulan": k, "total": Decimal(0), "jumlah_transaksi": 0})
            m["total"] += jml
            m["jumlah_transaksi"] += 1
    rek = []
    for b in per_bank.values():
        o = {"bank_account_id": b["bank_account_id"], "nama": b["nama"], "total": b["total"], "total_text": uang_text(b["total"]), "jumlah_transaksi": b["jumlah_transaksi"]}
        if mode == "rincian":
            o["baris"] = b["_baris"]
        elif per == "bulan":
            o["bulan"] = [{**m, "total_text": uang_text(m["total"])} for _, m in sorted(b["_bulan"].items())]
        rek.append(o)
    total = sum((b["total"] for b in rek), Decimal(0))
    return {"arah": arah, "mode": mode, "total": total, "total_text": uang_text(total), "jumlah_transaksi": sum(b["jumlah_transaksi"] for b in rek), "rekening": rek}


def tabel(lap: dict, presisi: int) -> tuple:
    """(kolom, baris, bawah) utk ekspor csv/xlsx (pola ekspor_kasbank)."""
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    if lap["mode"] == "rincian":
        kolom = ["Rekening", "Tanggal", "Nomor", "Sumber", "Keterangan", "Jumlah"]
        baris = [[b["nama"], x["tanggal"], x["nomor"], x["sumber"], x["keterangan"], A(u(x["jumlah"]), x["jumlah"])] for b in lap["rekening"] for x in b["baris"]]
    else:
        kolom = ["Rekening", "Jumlah transaksi", "Total"]
        baris = [[b["nama"], b["jumlah_transaksi"], A(u(b["total"]), b["total"])] for b in lap["rekening"]]
    judul = "Penerimaan" if lap["arah"] == "in" else "Pembayaran"
    bawah = [[], ["Laporan", f"{judul} per Bank ({'Rincian' if lap['mode'] == 'rincian' else 'Ringkasan'})"], ["Total", u(lap["total"])], ["Jumlah transaksi", lap["jumlah_transaksi"]]]
    return kolom, baris, bawah
