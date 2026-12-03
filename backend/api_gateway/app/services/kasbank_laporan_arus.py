"""L1 Laporan Kas&Bank: Penerimaan & Pembayaran per Bank (pola Accurate "Ringkasan/Rincian Penerimaan/Pembayaran per Bank"). READ ONLY, journal-derived, tanpa migrasi.
Sumber = jurnal EFEKTIF yang menyentuh akun CoA rekening (POSTED + is_effective_journal), per JURNAL: net kas = Σ(debit - kredit) akun rekening itu.
arah=in -> net > 0 (penerimaan), arah=out -> net < 0 (pembayaran, ditampilkan positif). Jurnal saldo awal tak dihitung (bukan penerimaan/pembayaran).
`susun` MURNI; angka mentah tetap, *_text ADITIF. Ringkasan = total per rekening (+ per bulan bila per=bulan); rincian = baris jurnal per rekening + total."""
from decimal import ROUND_HALF_UP, Decimal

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
            b["_baris"].append({"tanggal": str(tgl), "nomor": r["journal_number"], "sumber": r["source_type"], "sumber_label": LABEL_SUMBER.get(r["source_type"], r["source_type"]), "keterangan": r["description"],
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
        baris = [[b["nama"], x["tanggal"], x["nomor"], x["sumber_label"], x["keterangan"], A(u(x["jumlah"]), x["jumlah"])] for b in lap["rekening"] for x in b["baris"]]
    else:
        kolom = ["Rekening", "Jumlah transaksi", "Total"]
        baris = [[b["nama"], b["jumlah_transaksi"], A(u(b["total"]), b["total"])] for b in lap["rekening"]]
    judul = "Penerimaan" if lap["arah"] == "in" else "Pembayaran"
    bawah = [[], ["Laporan", f"{judul} per Bank ({'Rincian' if lap['mode'] == 'rincian' else 'Ringkasan'})"], ["Total", u(lap["total"])], ["Jumlah transaksi", lap["jumlah_transaksi"]]]
    return kolom, baris, bawah


# ---------------------------------------------------------------- L2 Ringkasan Daftar Penerimaan/Pembayaran (rekap per jenis dokumen sumber)
LABEL_SUMBER = {
    "BANK_TRANSACTION": "Uang Masuk/Keluar", "BANK_TRANSFER": "Transfer Bank", "RECEIVE_PAYMENT": "Penerimaan Pembayaran", "BILL_PAYMENT": "Pembayaran Tagihan",
    "EXPENSE": "Biaya", "CUSTOMER_DEPOSIT": "Uang Muka Pelanggan", "VENDOR_DEPOSIT": "Uang Muka Vendor", "MANUAL": "Jurnal Umum", "PAYROLL": "Gaji",
    "EMPLOYEE_ADVANCE": "Kasbon Karyawan", "CHEQUE": "Giro",
}


def susun_per_sumber(arah: str, rows: list) -> dict:
    """MURNI. Rekap jumlah & total per jenis dokumen sumber (source_type) dari baris SQL yang SAMA dgn L1 (jadi total == L1 ringkasan)."""
    masuk = arah == "in"
    per: dict = {}
    for r in rows:
        net = Decimal(str(r["net"]))
        if (net > 0) != masuk or net == 0:
            continue
        j = net if masuk else -net
        s = per.setdefault(r["source_type"], {"sumber": r["source_type"], "label": LABEL_SUMBER.get(r["source_type"], r["source_type"]), "total": Decimal(0), "jumlah_transaksi": 0})
        s["total"] += j
        s["jumlah_transaksi"] += 1
    daftar = sorted(per.values(), key=lambda x: (-x["total"], x["sumber"]))
    for s in daftar:
        s["total_text"] = uang_text(s["total"])
    total = sum((s["total"] for s in daftar), Decimal(0))
    return {"arah": arah, "total": total, "total_text": uang_text(total), "jumlah_transaksi": sum(s["jumlah_transaksi"] for s in daftar), "jenis": daftar}


def tabel_per_sumber(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    kolom = ["Jenis dokumen", "Jumlah transaksi", "Total"]
    baris = [[s["label"], s["jumlah_transaksi"], A(u(s["total"]), s["total"])] for s in lap["jenis"]]
    judul = "Penerimaan" if lap["arah"] == "in" else "Pembayaran"
    return kolom, baris, [[], ["Laporan", f"Ringkasan Daftar {judul}"], ["Total", u(lap["total"])], ["Jumlah transaksi", lap["jumlah_transaksi"]]]


# ---------------------------------------------------------------- L3 Rincian Beban Pembayaran (pembayaran keluar per akun beban)
TIPE_BEBAN = ["EXPENSE", "COGS", "OTHER_EXPENSE"]
SQL_BEBAN = """WITH keluar AS (
    SELECT je.id, je.journal_date, je.journal_number, je.source_type FROM journal_entries je
    JOIN journal_lines jl ON jl.journal_id = je.id
    JOIN bank_accounts ba ON ba.coa_id = jl.account_id AND ba.tenant_id = je.tenant_id
    WHERE je.tenant_id = $1 AND je.status = 'POSTED' AND is_effective_journal(je.id) AND je.journal_date BETWEEN $3 AND $4
      AND ($2::uuid IS NULL OR ba.id = $2::uuid) AND je.source_type <> ALL($5::text[])
    GROUP BY je.id, je.journal_date, je.journal_number, je.source_type HAVING SUM(jl.debit - jl.credit) < 0)
SELECT coa.id AS akun_id, coa.account_code, coa.name AS akun_nama, coa.account_type, k.journal_number, k.journal_date, k.source_type,
       SUM(l.debit - l.credit) AS jumlah
FROM keluar k JOIN journal_lines l ON l.journal_id = k.id JOIN chart_of_accounts coa ON coa.id = l.account_id AND coa.tenant_id = $1
WHERE coa.account_type = ANY($6::text[])
GROUP BY coa.id, coa.account_code, coa.name, coa.account_type, k.journal_number, k.journal_date, k.source_type
HAVING SUM(l.debit - l.credit) <> 0
ORDER BY coa.account_code, k.journal_date, k.journal_number"""


def susun_beban(mode: str, rows: list) -> dict:
    """MURNI. Per akun beban: total (debit - kredit pada baris beban jurnal pembayaran keluar) + jumlah jurnal; rincian = baris jurnal."""
    per: dict = {}
    for r in rows:
        j = Decimal(str(r["jumlah"]))
        a = per.setdefault(str(r["akun_id"]), {"akun_id": str(r["akun_id"]), "kode": r["account_code"], "nama": r["akun_nama"], "tipe": r["account_type"],
                                                "total": Decimal(0), "jumlah_jurnal": 0, "_baris": []})
        a["total"] += j
        a["jumlah_jurnal"] += 1
        if mode == "rincian":
            a["_baris"].append({"tanggal": str(r["journal_date"]), "nomor": r["journal_number"], "sumber": r["source_type"], "jumlah": j, "jumlah_text": uang_text(j)})
    akun = []
    for a in per.values():
        o = {k: a[k] for k in ("akun_id", "kode", "nama", "tipe", "total", "jumlah_jurnal")}
        o["total_text"] = uang_text(a["total"])
        if mode == "rincian":
            o["baris"] = a["_baris"]
        akun.append(o)
    total = sum((a["total"] for a in akun), Decimal(0))
    return {"mode": mode, "total": total, "total_text": uang_text(total), "akun": akun}


def tabel_beban(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    if lap["mode"] == "rincian":
        kolom = ["Kode", "Akun", "Tanggal", "Nomor", "Sumber", "Jumlah"]
        baris = [[a["kode"], a["nama"], x["tanggal"], x["nomor"], x["sumber"], A(u(x["jumlah"]), x["jumlah"])] for a in lap["akun"] for x in a["baris"]]
    else:
        kolom = ["Kode", "Akun", "Jumlah jurnal", "Total"]
        baris = [[a["kode"], a["nama"], a["jumlah_jurnal"], A(u(a["total"]), a["total"])] for a in lap["akun"]]
    return kolom, baris, [[], ["Laporan", "Rincian Beban Pembayaran"], ["Total", u(lap["total"])]]


# ---------------------------------------------------------------- #14 Arus Kas per Akun (pola Accurate "Arus Kas per Akun")
# Tiap JURNAL efektif yang menggerakkan kas (akun CoA rekening terpilih, atau semua rekening) dibagi ke akun LAWAN (bukan akun kas itu) sebanding
# bobot |debit-kredit| barisnya (cara SAMA dgn Arus Kas PSAK: tanpa hitung ganda N:M). net kas > 0 -> masuk; < 0 -> keluar. Bebas kategori PSAK.
# Jumlah sen utuh (Decimal), dibulatkan 2 desimal hanya saat tampil. Jurnal yang hanya berisi akun kas (transfer antar rekening tanpa filter) net 0 -> tak muncul.
SQL_PER_AKUN = """WITH kas AS (SELECT ba.coa_id FROM bank_accounts ba WHERE ba.tenant_id = $1 AND ($2::uuid IS NULL OR ba.id = $2::uuid)),
j AS (
    SELECT je.id, SUM(jl.debit - jl.credit) AS net FROM journal_entries je JOIN journal_lines jl ON jl.journal_id = je.id
    WHERE je.tenant_id = $1 AND je.status = 'POSTED' AND is_effective_journal(je.id) AND je.journal_date BETWEEN $3 AND $4
      AND je.source_type <> ALL($5::text[]) AND jl.account_id IN (SELECT coa_id FROM kas)
    GROUP BY je.id HAVING SUM(jl.debit - jl.credit) <> 0),
w AS (
    SELECT j.id, j.net, l.account_id, ABS(l.debit - l.credit) AS wt, SUM(ABS(l.debit - l.credit)) OVER (PARTITION BY j.id) AS tot
    FROM j JOIN journal_lines l ON l.journal_id = j.id WHERE l.account_id NOT IN (SELECT coa_id FROM kas))
SELECT coa.id AS akun_id, coa.account_code, coa.name AS akun_nama, coa.account_type,
       SUM(CASE WHEN w.net > 0 THEN w.net * w.wt / w.tot ELSE 0 END) AS masuk,
       SUM(CASE WHEN w.net < 0 THEN -w.net * w.wt / w.tot ELSE 0 END) AS keluar,
       COUNT(DISTINCT w.id) AS jumlah_jurnal
FROM w JOIN chart_of_accounts coa ON coa.id = w.account_id AND coa.tenant_id = $1
WHERE w.tot > 0
GROUP BY coa.id, coa.account_code, coa.name, coa.account_type
ORDER BY coa.account_code"""


def susun_per_akun(rows: list) -> dict:
    """MURNI. -> {masuk, keluar, neto, akun:[{kode,nama,tipe,masuk,keluar,neto,jumlah_jurnal,*_text}]}; neto = masuk - keluar (kenaikan kas dari akun itu)."""
    q = Decimal("0.01")
    akun, tm, tk = [], Decimal(0), Decimal(0)
    for r in rows:   # half-up (bukan half-even bawaan quantize): 100,005 -> 100,01
        m, k = Decimal(str(r["masuk"])).quantize(q, rounding=ROUND_HALF_UP), Decimal(str(r["keluar"])).quantize(q, rounding=ROUND_HALF_UP)
        if m == 0 and k == 0:
            continue
        akun.append({"akun_id": str(r["akun_id"]), "kode": r["account_code"], "nama": r["akun_nama"], "tipe": r["account_type"], "masuk": m, "keluar": k, "neto": m - k,
                     "jumlah_jurnal": r["jumlah_jurnal"], "masuk_text": uang_text(m), "keluar_text": uang_text(k), "neto_text": uang_text(m - k)})
        tm += m
        tk += k
    return {"masuk": tm, "keluar": tk, "neto": tm - tk, "masuk_text": uang_text(tm), "keluar_text": uang_text(tk), "neto_text": uang_text(tm - tk), "akun": akun}


def tabel_per_akun(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    kolom = ["Kode", "Akun", "Jumlah jurnal", "Masuk", "Keluar", "Neto"]
    baris = [[a["kode"], a["nama"], a["jumlah_jurnal"], A(u(a["masuk"]), a["masuk"]), A(u(a["keluar"]), a["keluar"]), A(u(a["neto"]), a["neto"])] for a in lap["akun"]]
    return kolom, baris, [[], ["Laporan", "Arus Kas per Akun"], ["Total masuk", u(lap["masuk"])], ["Total keluar", u(lap["keluar"])], ["Neto", u(lap["neto"])]]
