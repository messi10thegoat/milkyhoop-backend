"""Legacy /api/reports/neraca/{periode} + /laba-rugi/{periode} -> angka report_engine PSAK, BENTUK respons legacy TETAP
(GO pemilik LANGSUNG via MASTER 9 Des 21:2x; flag gelap laporan_legacy_psak_v1; rollback = flag mati).

Temuan rekon BE3 9 Des: legacy menghitung sendiri (neraca tak menghormati periode di data kaos, L-R legacy kehilangan beban
bersaldo negatif, OTHER_INCOME ikut total_pendapatan beda klasifikasi). Di sini SEMUA total = total PSAK; medan rinci legacy
hanya membagi total itu (pembulatan HALF_UP ke rupiah per medan; medan sisa menyerap selisih pembulatan -> Σ rinci == total,
pola footing Σ tampil). Tak ada aturan uang baru: mesin PSAK = satu-satunya sumber."""
from decimal import ROUND_HALF_UP, Decimal

FLAG = "laporan_legacy_psak_v1"
NOL = Decimal(0)


def _r(x) -> int:
    return int(Decimal(str(x)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _d(x) -> Decimal:
    return Decimal(str(x or 0))


def _bagi(akun: list, total, kelompok, sisa: str) -> dict:
    """akun[{account_code, account_name, balance}] -> {kelompok: int}; Σ == _r(total). kelompok(akun) -> nama; sisa menyerap."""
    tot = _d(total)
    s = sum((_d(a["balance"]) for a in akun), NOL)
    tanda = -1 if (s and tot and (s > 0) != (tot > 0)) else 1   # detail bertanda mentah (debit-kredit) vs total bertanda tampil
    g = {}
    for a in akun:
        k = kelompok(a)
        g[k] = g.get(k, NOL) + tanda * _d(a["balance"])
    out = {k: _r(v) for k, v in g.items() if k != sisa}
    out[sisa] = _r(tot) - sum(out.values())
    return out


def neraca(bs: dict, periode: str, tanggal: str, kategori) -> dict:
    """bs = generate_balance_sheet(...); kategori(code) -> kategori legacy (_NERACA_CAT_BY_CODE) atau None."""
    al = bs["aset_lancar"]
    kb = _bagi(al["kas_setara_kas"]["akun"], al["kas_setara_kas"]["total"], lambda a: "bank" if kategori(a["account_code"]) == "bank" else "kas", "kas")
    piutang, persediaan, dimuka = _r(al["piutang_usaha"]["total"]), _r(al["persediaan"]["total"]), _r(al["lainnya"]["total"])
    aset_lancar = {"kas": kb["kas"], "bank": kb.get("bank", 0), "persediaan": persediaan, "piutang_usaha": piutang,
                   "beban_dibayar_dimuka": dimuka, "uang_muka_pembelian": 0}
    aset_lancar["total"] = sum(aset_lancar.values())

    at = bs["aset_tidak_lancar"]["aset_tetap"]
    akum_akun = [a for a in at["akun"] if kategori(a["account_code"]) == "akumulasi_penyusutan" or "akumulasi" in (a["account_name"] or "").lower()]
    akum = _r(abs(sum((_d(a["balance"]) for a in akum_akun), NOL)))
    neto = _r(at["total"])
    bruto = neto + akum
    kode = {"1-20100": "tanah", "1-20200": "bangunan", "1-20300": "kendaraan"}
    gross = _bagi([a for a in at["akun"] if a not in akum_akun], bruto, lambda a: kode.get(a["account_code"], "peralatan"), "peralatan")
    tanah, bangunan, kendaraan, peralatan = (gross.get(k, 0) for k in ("tanah", "bangunan", "kendaraan", "peralatan"))
    ft = peralatan + kendaraan + bangunan
    ap = int(akum * peralatan / ft) if ft > 0 else 0
    ak = int(akum * kendaraan / ft) if ft > 0 else 0
    ab = akum - ap - ak if ft > 0 else 0
    aset_tetap = {"peralatan": peralatan, "akum_penyusutan_peralatan": ap, "kendaraan": kendaraan, "akum_penyusutan_kendaraan": ak,
                  "bangunan": bangunan, "akum_penyusutan_bangunan": ab, "tanah": tanah, "total": bruto, "total_neto": neto}

    jp = bs["liabilitas"]["jangka_pendek"]
    peta = {"hutang_pajak": "hutang_pajak", "ppn_keluaran": "hutang_pajak", "hutang_gaji": "hutang_gaji",
            "uang_muka_pelanggan": "uang_muka_pelanggan", "unearned_revenue": "uang_muka_pelanggan", "hutang_bank": "hutang_bank_jangka_pendek"}
    lain = _bagi(jp["lainnya"]["akun"], jp["lainnya"]["total"], lambda a: peta.get(kategori(a["account_code"]), "hutang_usaha"), "hutang_usaha")
    kjp = {"hutang_usaha": _r(jp["utang_usaha"]["total"]) + lain["hutang_usaha"], "hutang_bank_jangka_pendek": lain.get("hutang_bank_jangka_pendek", 0),
           "uang_muka_pelanggan": lain.get("uang_muka_pelanggan", 0), "hutang_pajak": lain.get("hutang_pajak", 0), "hutang_gaji": lain.get("hutang_gaji", 0)}
    kjp["total"] = sum(kjp.values())
    kjpp = {"hutang_bank": _r(bs["liabilitas"]["jangka_panjang"]["total"])}
    kjpp["total"] = kjpp["hutang_bank"]

    ek = bs["ekuitas"]
    modal, setor, berjalan = _r(ek["modal_disetor"]["total"]), _r(ek["lainnya"]["total"]), _r(ek["laba_tahun_berjalan"])
    total_ek = _r(ek["total"])
    ekuitas = {"modal_awal": modal, "setor_modal": setor, "prive": 0, "laba_ditahan": total_ek - modal - setor - berjalan,
               "laba_periode_berjalan": berjalan, "total": total_ek}

    total_aset = aset_lancar["total"] + neto
    total_kew = kjp["total"] + kjpp["total"]
    return {"periode": periode, "tanggal": tanggal, "aset_lancar": aset_lancar, "aset_tetap": aset_tetap, "total_aset": total_aset,
            "kewajiban_jangka_pendek": kjp, "kewajiban_jangka_panjang": kjpp, "total_kewajiban": total_kew, "ekuitas": ekuitas,
            "is_balanced": abs(total_aset - (total_kew + total_ek)) < 1000}


_KATA = (("beban_gaji", ("gaji", "salary", "payroll")), ("beban_sewa", ("sewa", "rent")),
         ("beban_listrik", ("listrik", "utilitas", "utility", "electricity")), ("beban_transportasi", ("transportasi", "transport")),
         ("beban_penyusutan", ("penyusutan", "depreciation", "amortization")))


def _kelompok_beban(a) -> str:
    n = (a.get("account_name") or "").lower()
    return next((k for k, kata in _KATA if any(w in n for w in kata)), "beban_lainnya")


def laba_rugi(m: dict, periode: str) -> dict:
    """m = income_statement.hitung_laba_rugi(...) (Decimal). Total PSAK: pendapatan usaha, HPP, beban usaha, pendapatan lain,
    beban lain (-> beban_bunga, satu-satunya medan beban di luar usaha di bentuk legacy), laba bersih."""
    penj, hpp = _r(m["revenue"]), _r(m["cogs_raw"])
    lain, beban_lain = _r(m["other_inc"]), _r(m["other_exp_raw"])
    beban = _bagi(m["opex_detail"], m["opex_raw"], _kelompok_beban, "beban_lainnya")
    total_beban = sum(beban.values())
    laba_kotor = penj - hpp
    laba_op = laba_kotor - total_beban
    total_pendapatan = penj + lain
    laba_bersih = _r(m["net"])   # laba bersih = PSAK dibulatkan; selisih pembulatan komponen diserap beban_lainnya (footing tetap)
    selisih = laba_op + lain - beban_lain - laba_bersih
    if selisih:
        beban["beban_lainnya"] = beban.get("beban_lainnya", 0) + selisih
        total_beban += selisih
        laba_op -= selisih
    r = {"periode": periode, "pendapatan_penjualan": penj, "diskon_penjualan": 0, "pendapatan_lainnya": lain,
         "total_pendapatan": total_pendapatan, "hpp": hpp, "laba_kotor": laba_kotor}
    for k, _ in _KATA:
        r[k] = beban.get(k, 0)
    r.update(beban_lainnya=beban.get("beban_lainnya", 0), total_beban=total_beban, laba_operasional=laba_op, pendapatan_bunga=0,
             beban_bunga=beban_lain, laba_bersih=laba_bersih,
             margin_laba_kotor=round(laba_kotor / total_pendapatan * 100, 2) if total_pendapatan > 0 else 0.0,
             margin_laba_bersih=round(laba_bersih / total_pendapatan * 100, 2) if total_pendapatan > 0 else 0.0)
    return r
