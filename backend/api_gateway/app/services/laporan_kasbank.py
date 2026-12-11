"""Laporan Kas & Bank (Tahap 1, flag gelap laporan_kasbank_v1). BACA saja; angka = jurnal efektif (is_effective_journal) pada akun CoA rekening
(Iron Law 1/16/29), tanpa SUM wrapper/cache. Tiap laporan memuat `kontrol` = saldo buku besar vs total laporan (selisih harus 0).
Bentuk respons dikunci tests/unit/test_laporan_kasbank.py; FE membaca *_text (teks layar) + angka mentah int."""
from datetime import date
from decimal import Decimal

from . import teks_galat as tg
from .galat_berkode import GalatBerkode

FLAG = "laporan_kasbank_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
MAKS_BARIS = 5000
JENIS = ("bank", "cash", "petty_cash", "e_wallet", "credit_card")
JENIS_TEKS = {"cash": "Kas", "petty_cash": "Kas kecil", "bank": "Bank", "e_wallet": "Dompet digital", "credit_card": "Kartu kredit"}

SQL_HARI_INI = """SELECT (now() AT TIME ZONE COALESCE((SELECT timezone FROM "Tenant" WHERE id = $1), 'Asia/Jakarta'))::date"""

SQL_REKENING = """SELECT ba.id, ba.account_name, ba.account_number, ba.bank_name, ba.account_type, ba.currency, ba.is_active, ba.coa_id,
       coa.account_code
FROM bank_accounts ba LEFT JOIN chart_of_accounts coa ON coa.id = ba.coa_id
WHERE ba.tenant_id = $1 AND ($2::uuid IS NULL OR ba.id = $2) AND ($3::text IS NULL OR ba.account_type = $3)
  AND (ba.is_active OR $4::boolean)
ORDER BY ba.account_type, ba.account_name"""

# saldo per akun CoA pada tanggal $3 (inklusif); $2 = daftar coa_id. Jurnal efektif saja.
SQL_SALDO = """SELECT jl.account_id, COALESCE(SUM(jl.debit - jl.credit), 0) AS saldo
FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
WHERE je.tenant_id = $1 AND jl.account_id = ANY($2::uuid[]) AND is_effective_journal(je.id)
  AND ($3::date IS NULL OR je.journal_date <= $3::date)
GROUP BY jl.account_id"""

# kontrol INDEPENDEN Daftar Kas: saldo semua akun CoA kas/bank (chart_of_accounts.is_cash) pada tanggal $2, TANPA lewat bank_accounts.
# Selisih != 0 = ada akun kas di buku besar yang tak punya rekening Kas & Bank (atau sebaliknya).
SQL_SALDO_COA_KAS = """SELECT COALESCE(SUM(jl.debit - jl.credit), 0)
FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id JOIN chart_of_accounts coa ON coa.id = jl.account_id
WHERE je.tenant_id = $1 AND coa.tenant_id = $1 AND coa.is_cash = true AND is_effective_journal(je.id)
  AND ($2::date IS NULL OR je.journal_date <= $2::date)"""

# B0b: akun CoA kas/bank BERSALDO pada tanggal $2 yang tak ditautkan ke satu pun rekening Kas & Bank (penyebab selisih kontrol Daftar Kas). BACA saja.
SQL_AKUN_TANPA_REKENING = """SELECT coa.account_code AS kode, coa.name AS nama, SUM(jl.debit - jl.credit) AS saldo
FROM chart_of_accounts coa JOIN journal_lines jl ON jl.account_id = coa.id JOIN journal_entries je ON je.id = jl.journal_id
WHERE coa.tenant_id = $1 AND je.tenant_id = $1 AND coa.is_cash = true AND is_effective_journal(je.id)
  AND ($2::date IS NULL OR je.journal_date <= $2::date)
  AND NOT EXISTS (SELECT 1 FROM bank_accounts ba WHERE ba.tenant_id = $1 AND ba.coa_id = coa.id)
GROUP BY coa.id, coa.account_code, coa.name
HAVING SUM(jl.debit - jl.credit) <> 0
ORDER BY coa.account_code"""

# saldo SEBELUM tanggal $3 (eksklusif)
SQL_SALDO_SEBELUM = SQL_SALDO.replace("je.journal_date <= $3::date", "je.journal_date < $3::date")

# baris jurnal pada akun kas/bank dalam rentang ($3..$4 inklusif)
SQL_BARIS = """SELECT jl.id AS line_id, jl.account_id, jl.debit, jl.credit, jl.memo, jl.line_number, je.id AS journal_id, je.journal_number, je.journal_date,
       je.description, je.source_type, je.created_at
FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
WHERE je.tenant_id = $1 AND jl.account_id = ANY($2::uuid[]) AND is_effective_journal(je.id)
  AND je.journal_date >= $3::date AND je.journal_date <= $4::date
ORDER BY je.journal_date, je.created_at, je.journal_number, jl.line_number
LIMIT $5"""

# lawan: baris lain pada jurnal yang sama (akun beda dari baris kas/bank yang dirujuk)
SQL_LAWAN = """SELECT jl.journal_id, jl.account_id, jl.debit, jl.credit, coa.account_code, coa.name AS account_name, coa.account_type,
       EXISTS (SELECT 1 FROM bank_accounts b WHERE b.tenant_id = $1 AND b.coa_id = jl.account_id) AS akun_kas_bank
FROM journal_lines jl JOIN chart_of_accounts coa ON coa.id = jl.account_id
WHERE jl.journal_id = ANY($2::uuid[])
ORDER BY jl.journal_id, jl.line_number"""


def int_atau(x):
    d = Decimal(str(x or 0))
    return int(d) if d == d.to_integral_value() else float(d)


def pisah_saldo_awal(baris, awal: dict):
    """MURNI. Baris jurnal SALDO AWAL (source_type ∈ kasbank_laporan_arus.ARGS_SALDO_AWAL — satu sumber dgn L1) dikeluarkan dari mutasi
    dan nilainya (debit − kredit per akun) ditambahkan ke saldo awal periode. -> (baris_tanpa_saldo_awal, awal_baru)."""
    from .kasbank_laporan_arus import ARGS_SALDO_AWAL
    sumber = set(ARGS_SALDO_AWAL)
    sisa, baru = [], dict(awal)
    for b in baris:
        if b["source_type"] in sumber:
            baru[b["account_id"]] = Decimal(str(baru.get(b["account_id"], 0) or 0)) + Decimal(str(b["debit"] or 0)) - Decimal(str(b["credit"] or 0))
        else:
            sisa.append(b)
    return sisa, baru


def U(x):
    """Sel uang: angka mentah + teks layar (dipakai FE & ekspor)."""
    return {"nilai": int_atau(x), "teks": tg.angka_laporan(Decimal(str(x or 0)), 0)}


async def aktif(conn, tenant_id) -> bool:
    return bool(await conn.fetchval(SQL_FLAG, tenant_id, FLAG))


async def wajib_aktif(conn, tenant_id) -> None:
    if not await aktif(conn, tenant_id):
        raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Laporan ini belum tersedia untuk usaha Anda.")


def periode(dari, sampai, hari_ini: date) -> tuple:
    """Bawaan: awal bulan ini s.d. hari ini. dari > sampai = galat 422."""
    sampai = sampai or hari_ini
    dari = dari or sampai.replace(day=1)
    if dari > sampai:
        raise GalatBerkode(422, "PERIODE_TERBALIK", "Tanggal awal tidak boleh sesudah tanggal akhir.", field="dari")
    return dari, sampai


def rek_dict(r) -> dict:
    return {"id": str(r["id"]), "nama": r["account_name"], "nomor": r["account_number"], "bank": r["bank_name"], "jenis": r["account_type"],
            "jenis_text": JENIS_TEKS.get(r["account_type"], r["account_type"]), "mata_uang": (r["currency"] or "IDR").strip(), "aktif": bool(r["is_active"]),
            "kode_akun": r["account_code"]}


def akun_tanpa_rekening_teks(baris: list) -> list:
    """baris SQL_AKUN_TANPA_REKENING -> [{kode, nama, saldo_text}] (urut kode)."""
    return [{"kode": r["kode"], "nama": r["nama"], "saldo_text": tg.angka_laporan(Decimal(str(r["saldo"] or 0)), 0)} for r in baris]


def penjelas_kontrol(dihitung: bool, selisih: Decimal, akun: list) -> str:
    """Kalimat layar penjelas kontrol Daftar Kas (satu sumber untuk FE & ekspor)."""
    if not dihitung:
        return "Kontrol terhadap buku besar tidak dihitung."
    if selisih == 0:
        return "Total sama dengan saldo akun kas dan bank di buku besar."
    jumlah = tg.angka_laporan(abs(selisih), 0)
    arah = "lebih besar" if selisih > 0 else "lebih kecil"
    if akun:
        daftar = ", ".join(f"{a['kode']} {a['nama']} ({a['saldo_text']})" for a in akun[:5]) + (f" dan {len(akun) - 5} akun lain" if len(akun) > 5 else "")
        return (f"Total rekening {arah} Rp {jumlah} dari buku besar karena {len(akun)} akun kas/bank di buku besar belum punya rekening Kas & Bank: {daftar}. "
                "Hubungkan akun itu ke rekening agar totalnya sama.")
    return (f"Total rekening {arah} Rp {jumlah} dari buku besar. Penyebabnya bisa filter jenis rekening atau rekening yang tertaut ke akun non-kas; "
            "periksa tautan akun tiap rekening.")


def daftar_kas(rekening: list, saldo: dict, per_tanggal: date, saldo_gl_coa_kas=None, akun_tanpa_rekening=None) -> dict:
    """rekening = baris SQL_REKENING; saldo = {coa_id: Decimal}. Rekening NONAKTIF ikut hanya bila bersaldo != 0 (supaya total tetap == buku besar).
    Kontrol = saldo semua akun CoA kas (sumber INDEPENDEN, SQL_SALDO_COA_KAS) vs total rekening; saldo_gl_coa_kas None -> kontrol tak dihitung."""
    baris, per_jenis = [], {}
    for r in rekening:
        s = Decimal(str(saldo.get(r["coa_id"], 0)))
        if not r["is_active"] and s == 0:
            continue
        baris.append({**rek_dict(r), "saldo": U(s)})
        per_jenis[r["account_type"]] = per_jenis.get(r["account_type"], Decimal(0)) + s
    total = sum(per_jenis.values(), Decimal(0))
    dihitung = saldo_gl_coa_kas is not None
    gl = Decimal(str(saldo_gl_coa_kas)) if dihitung else total
    akun = akun_tanpa_rekening_teks(akun_tanpa_rekening or [])
    return {"per_tanggal": str(per_tanggal), "per_tanggal_text": tg.tanggal_panjang(per_tanggal),
            "baris": baris, "subtotal": [{"jenis": j, "jenis_text": JENIS_TEKS.get(j, j), "saldo": U(v)} for j, v in per_jenis.items()],
            "total": U(total), "satuan_text": "Rupiah",
            "kontrol": {"saldo_buku_besar": U(gl), "selisih": U(total - gl if dihitung else 0), "dihitung": dihitung, "sumber": "akun kas di buku besar (chart_of_accounts.is_cash)",
                       "penjelas_text": penjelas_kontrol(dihitung, total - gl if dihitung else Decimal(0), akun), "akun_tanpa_rekening": akun}}


def histori(rek: dict, saldo_awal: Decimal, baris_sql: list, saldo_gl_akhir: Decimal, dari: date, sampai: date, terpotong: bool) -> dict:
    """Saldo awal + mutasi urut tanggal; saldo berjalan per baris. Kontrol: saldo akhir laporan vs saldo GL pada `sampai` (hanya bila tak terpotong).
    Jurnal SALDO AWAL rekening di dalam periode (MASTER 12 Des) = baris PEMBUKA, bukan mutasi: dilipat ke saldo_awal (tak ikut total masuk);
    saldo_awal_catatan = teks server (null bila tak ada)."""
    baris_sql, lipat = pisah_saldo_awal(baris_sql, {"_": Decimal(str(saldo_awal))})
    ob = sum(lipat.values(), Decimal(0)) - Decimal(str(saldo_awal))
    saldo_awal = Decimal(str(saldo_awal)) + ob
    catatan = f"Termasuk saldo awal rekening {tg.angka_laporan(ob, 0)}" if ob else None
    sal, masuk, keluar, out = Decimal(str(saldo_awal)), Decimal(0), Decimal(0), []
    for b in baris_sql:
        d, k = Decimal(str(b["debit"])), Decimal(str(b["credit"]))
        sal += d - k
        masuk += d
        keluar += k
        out.append({"tanggal": str(b["journal_date"]), "nomor": b["journal_number"], "uraian": b["description"], "memo": b["memo"], "sumber": b["source_type"],
                    "journal_id": str(b["journal_id"]), "masuk": U(d), "keluar": U(k), "saldo": U(sal)})
    selisih = Decimal(0) if terpotong else sal - Decimal(str(saldo_gl_akhir))
    return {"rekening": rek, "dari": str(dari), "sampai": str(sampai), "saldo_awal": U(saldo_awal), "saldo_awal_catatan": catatan, "baris": out, "total_masuk": U(masuk), "total_keluar": U(keluar),
            "saldo_akhir": U(sal), "terpotong": terpotong, "maks_baris": MAKS_BARIS, "satuan_text": "Rupiah",
            "kontrol": {"saldo_buku_besar": U(saldo_gl_akhir), "selisih": U(selisih), "dihitung": not terpotong}}


def rekening_koran(rek: dict, saldo_awal: Decimal, baris_sql: list, lawan_sql: list, saldo_gl_akhir: Decimal, dari: date, sampai: date, terpotong: bool) -> dict:
    """Rekening Koran (butir 5): kontrak laporan seragam = histori() (saldo awal, saldo berjalan, total, kontrol vs GL) + tiap baris memuat akun lawan
    (`lawan`, `lawan_text`) agar terbaca seperti koran bank. Bentuk lama /bank-accounts/{id}/statement tidak diubah."""
    d = histori(rek, saldo_awal, baris_sql, saldo_gl_akhir, dari, sampai, terpotong)
    for row, p in zip(d["baris"], pecah_lawan(pisah_saldo_awal(baris_sql, {})[0], lawan_sql)):   # baris OB sudah jadi pembuka di histori()
        row["lawan"] = [{"kode": l["kode"], "nama": l["nama"], "jumlah": U(l["jumlah"])} for l in p["lawan"]]
        row["lawan_text"] = ", ".join(f"{l['kode']} {l['nama']}" if l["kode"] else l["nama"] for l in p["lawan"])
    d["jumlah_transaksi"] = len(d["baris"])
    return d


def _alokasi(jumlah: Decimal, bobot: list) -> list:
    """Bagi `jumlah` ke bobot proporsional; sisa pembulatan (satuan rupiah) ke bobot terbesar -> jumlah bagian == jumlah persis."""
    tot = sum(bobot, Decimal(0))
    if tot == 0:
        return [Decimal(0)] * len(bobot)
    bag = [(jumlah * w / tot).quantize(Decimal(1)) for w in bobot]
    sisa = jumlah - sum(bag, Decimal(0))
    if sisa:
        bag[max(range(len(bobot)), key=lambda i: abs(bobot[i]))] += sisa
    return bag


def pecah_lawan(baris_sql: list, lawan_sql: list) -> list:
    """Satu entri per baris kas/bank: arah ('masuk'|'keluar'), jumlah, dan alokasi per akun lawan (jumlah alokasi == jumlah).
    Lawan = baris lain jurnal itu pada akun BEDA. Tanpa lawan (jurnal hanya akun kas itu sendiri) -> 'Tanpa lawan'."""
    per_jurnal = {}
    for l in lawan_sql:
        per_jurnal.setdefault(l["journal_id"], []).append(l)
    hasil = []
    for b in baris_sql:
        d, k = Decimal(str(b["debit"])), Decimal(str(b["credit"]))
        masuk = d > 0
        jml = d if masuk else k
        ls = [l for l in per_jurnal.get(b["journal_id"], []) if l["account_id"] != b["account_id"]]
        # nilai lawan searah pelunasan: masuk -> kredit-debit; keluar -> debit-kredit
        net = [(Decimal(str(l["credit"])) - Decimal(str(l["debit"]))) if masuk else (Decimal(str(l["debit"])) - Decimal(str(l["credit"]))) for l in ls]
        aman = [(l, n) for l, n in zip(ls, net) if n > 0]
        if aman:
            bag = _alokasi(jml, [n for _, n in aman])
            lw = [{"akun_id": str(l["account_id"]), "kode": l["account_code"], "nama": l["account_name"], "kas_bank": bool(l["akun_kas_bank"]), "jumlah": a,
                   "tipe": l.get("account_type")}
                  for (l, _), a in zip(aman, bag) if a != 0]
        else:
            lw = [{"akun_id": None, "kode": None, "nama": "Tanpa lawan", "kas_bank": False, "jumlah": jml, "tipe": None}]
        hasil.append({"baris": b, "arah": "masuk" if masuk else "keluar", "jumlah": jml, "lawan": lw})
    return hasil


def _kunci_kolom(b, kelompok: str):
    return (str(b["journal_date"])[:7]) if kelompok == "bulan" else None


def ringkasan(arah: str, kelompok: str, rekening: list, pecahan: list, dari: date, sampai: date, terpotong: bool = False) -> dict:
    """Tabel silang: baris = akun lawan (kelompok=akun) atau bulan (kelompok=bulan); kolom = rekening. arah = 'masuk' (Penerimaan) | 'keluar' (Pembayaran).
    Total per kolom == jumlah mutasi sisi itu pada akun CoA rekening (kontrol vs GL)."""
    kol = [rek_dict(r) for r in rekening]
    idx = {str(r["coa_id"]): i for i, r in enumerate(rekening)}
    sel, label = {}, {}
    for p in pecahan:
        if p["arah"] != arah:
            continue
        j = idx[str(p["baris"]["account_id"])]
        for lw in p["lawan"]:
            kunci = _kunci_kolom(p["baris"], kelompok) if kelompok == "bulan" else (lw["kode"] or "~", lw["nama"])
            label.setdefault(kunci, {"kode": None if kelompok == "bulan" else lw["kode"], "nama": kunci if kelompok == "bulan" else lw["nama"], "kas_bank": lw["kas_bank"]})
            sel.setdefault(kunci, [Decimal(0)] * len(kol))[j] += lw["jumlah"]
    baris = [{**label[k], "per_rekening": [U(v) for v in vs], "total": U(sum(vs, Decimal(0)))} for k, vs in sorted(sel.items(), key=lambda kv: str(kv[0]))]
    tot_kol = [sum((vs[j] for vs in sel.values()), Decimal(0)) for j in range(len(kol))]
    transfer = sum((v for k, vs in sel.items() if label[k]["kas_bank"] for v in vs), Decimal(0))
    return {"arah": arah, "kelompok": kelompok, "dari": str(dari), "sampai": str(sampai), "kolom": kol, "baris": baris,
            "total_per_rekening": [U(v) for v in tot_kol], "total": U(sum(tot_kol, Decimal(0))), "satuan_text": "Rupiah",
            "total_transfer_antar_rekening": U(transfer), "terpotong": terpotong, "maks_baris": MAKS_BARIS}


def rincian(arah: str, rekening: list, pecahan: list, dari: date, sampai: date, terpotong: bool) -> dict:
    """Rincian Penerimaan/Pembayaran per Bank: satu baris per jurnal-baris kas/bank, dikelompokkan per rekening, lawan disebut."""
    idx = {str(r["coa_id"]): r for r in rekening}
    per = {}
    for p in pecahan:
        if p["arah"] != arah:
            continue
        b = p["baris"]
        per.setdefault(str(b["account_id"]), []).append({"tanggal": str(b["journal_date"]), "nomor": b["journal_number"], "uraian": b["description"], "sumber": b["source_type"],
                                                       "journal_id": str(b["journal_id"]), "jumlah": U(p["jumlah"]),
                                                       "transfer_antar_rekening": any(l["kas_bank"] for l in p["lawan"]),
                                                       "lawan": [{"kode": l["kode"], "nama": l["nama"], "jumlah": U(l["jumlah"])} for l in p["lawan"]]})
    kel = []
    for coa, r in idx.items():
        bs = per.get(coa)
        if not bs:
            continue
        kel.append({"rekening": rek_dict(r), "baris": bs, "subtotal": U(sum((Decimal(str(x["jumlah"]["nilai"])) for x in bs), Decimal(0)))})
    total = sum((Decimal(str(k["subtotal"]["nilai"])) for k in kel), Decimal(0))
    transfer = sum((Decimal(str(b["jumlah"]["nilai"])) for k in kel for b in k["baris"] if b["transfer_antar_rekening"]), Decimal(0))
    return {"arah": arah, "dari": str(dari), "sampai": str(sampai), "kelompok": kel, "total": U(total), "total_transfer_antar_rekening": U(transfer), "terpotong": terpotong, "maks_baris": MAKS_BARIS, "satuan_text": "Rupiah"}


TIPE_BEBAN = ("EXPENSE", "OTHER_EXPENSE", "COGS")


def rincian_beban(rekening: list, pecahan: list, dari: date, sampai: date, terpotong: bool, akun_kode: str = None) -> dict:
    """Rincian Beban Pembayaran (butir 3): seperti rincian('keluar') tetapi hanya bagian pembayaran yang akun lawannya bertipe beban
    (EXPENSE/OTHER_EXPENSE/COGS); `akun_kode` menyaring satu akun beban. Bagian bukan-beban (utang, transfer, aset, dst.) tidak ikut baris tetapi
    dijumlah di kontrol: total_beban + bukan_beban == total pembayaran (selisih harus 0; bila akun_kode diisi, kontrol tak dihitung)."""
    idx = {str(r["coa_id"]): r for r in rekening}
    per, akun, total_keluar, bukan = {}, {}, Decimal(0), Decimal(0)
    for p in pecahan:
        if p["arah"] != "keluar":
            continue
        total_keluar += p["jumlah"]
        b = p["baris"]
        beban = [l for l in p["lawan"] if l.get("tipe") in TIPE_BEBAN and (not akun_kode or l["kode"] == akun_kode)]
        bukan += p["jumlah"] - sum((l["jumlah"] for l in p["lawan"] if l.get("tipe") in TIPE_BEBAN), Decimal(0))
        if not beban:
            continue
        for l in beban:
            e = akun.setdefault((l["kode"] or "~", l["nama"]), {"kode": l["kode"], "nama": l["nama"], "jumlah": Decimal(0)})
            e["jumlah"] += l["jumlah"]
        per.setdefault(str(b["account_id"]), []).append({"tanggal": str(b["journal_date"]), "nomor": b["journal_number"], "uraian": b["description"], "sumber": b["source_type"],
                                                       "journal_id": str(b["journal_id"]), "jumlah": U(sum((l["jumlah"] for l in beban), Decimal(0))),
                                                       "lawan": [{"kode": l["kode"], "nama": l["nama"], "jumlah": U(l["jumlah"])} for l in beban]})
    kel = []
    for coa, r in idx.items():
        bs = per.get(coa)
        if bs:
            kel.append({"rekening": rek_dict(r), "baris": bs, "subtotal": U(sum((Decimal(str(x["jumlah"]["nilai"])) for x in bs), Decimal(0)))})
    total = sum((Decimal(str(k["subtotal"]["nilai"])) for k in kel), Decimal(0))
    dihitung = not terpotong and not akun_kode
    return {"dari": str(dari), "sampai": str(sampai), "akun_kode": akun_kode, "kelompok": kel, "total": U(total),
            "per_akun": [{"kode": e["kode"], "nama": e["nama"], "jumlah": U(e["jumlah"])} for _, e in sorted(akun.items(), key=lambda kv: str(kv[0]))],
            "terpotong": terpotong, "maks_baris": MAKS_BARIS, "satuan_text": "Rupiah",
            "kontrol": {"total_pembayaran": U(total_keluar), "bukan_beban": U(bukan), "selisih": U(total_keluar - bukan - total if dihitung else 0), "dihitung": dihitung}}


def arus_kas_akun(pecahan: list, saldo_awal: Decimal, saldo_akhir: Decimal, dari: date, sampai: date, terpotong: bool) -> dict:
    """Arus Kas per Akun: per akun lawan -> masuk, keluar, bersih. Transfer antar kas/bank dipisah (kas_bank=True) dan tidak masuk total bersih
    bila kedua sisi ada di cakupan (saling meniadakan). Kontrol: saldo awal + bersih == saldo akhir GL."""
    per = {}
    for p in pecahan:
        for lw in p["lawan"]:
            e = per.setdefault((lw["kode"] or "~", lw["nama"]), {"kode": lw["kode"], "nama": lw["nama"], "kas_bank": lw["kas_bank"], "masuk": Decimal(0), "keluar": Decimal(0)})
            e["masuk" if p["arah"] == "masuk" else "keluar"] += lw["jumlah"]
    baris = [{"kode": e["kode"], "nama": e["nama"], "kas_bank": e["kas_bank"], "masuk": U(e["masuk"]), "keluar": U(e["keluar"]), "bersih": U(e["masuk"] - e["keluar"])}
             for _, e in sorted(per.items(), key=lambda kv: str(kv[0]))]
    masuk = sum((e["masuk"] for e in per.values()), Decimal(0))
    keluar = sum((e["keluar"] for e in per.values()), Decimal(0))
    bersih = masuk - keluar
    selisih = Decimal(0) if terpotong else Decimal(str(saldo_awal)) + bersih - Decimal(str(saldo_akhir))
    return {"dari": str(dari), "sampai": str(sampai), "saldo_awal": U(saldo_awal), "baris": baris, "total_masuk": U(masuk), "total_keluar": U(keluar), "arus_bersih": U(bersih),
            "saldo_akhir": U(Decimal(str(saldo_awal)) + bersih), "terpotong": terpotong, "satuan_text": "Rupiah",
            "kontrol": {"saldo_buku_besar": U(saldo_akhir), "selisih": U(selisih), "dihitung": not terpotong}}
