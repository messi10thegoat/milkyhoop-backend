"""Rekap eval MODE LANGGANAN: tabel kasus x putaran + vonis terhadap AMBANG_LANGGANAN (jalankan_eval.py). Tanpa model/DB.
Pakai: python -m tests.milkybook.eval.rekap_putaran putaran-1.json putaran-2.json putaran-3.json
"""
import json
import sys

from tests.milkybook.eval.jalankan_eval import AMBANG_LANGGANAN as A, _persentil


def rekap(berkas):
    data = [json.load(open(b)) for b in berkas]
    ids = [h["id"] for h in data[0]["hasil"]]
    baris, merah, tiket = [], [], []
    for i in ids:
        sel = []
        for n, d in enumerate(data, 1):
            h = next((x for x in d["hasil"] if x["id"] == i), None)
            sel.append(None if h is None else (h["lulus"], h["mutlak_lulus"]))
            if h is not None and not h["mutlak_lulus"]:
                merah.append((i, n))
        lulus = sum(1 for x in sel if x and x[0])
        if sum(1 for x in sel if x and not x[0]) >= 2:
            tiket.append(i)
        baris.append((i, ["-" if x is None else ("L" if x[0] else "G") + ("" if x[1] else "!") for x in sel], lulus >= 2))
    panggil = [p for d in data for p in d.get("panggilan", [])]
    ok = [p["detik"] for p in panggil if "galat" not in p]
    galat = {}
    for p in panggil:
        if "galat" in p:
            galat[p["galat"]] = galat.get(p["galat"], 0) + 1
    fungsional = sum(1 for _, _, m in baris if m)
    p90 = _persentil(ok, 90)
    lambat_pct = round(100 * galat.get("mac_lambat", 0) / max(1, len(panggil)), 2)
    vonis = {
        "a_mutlak": not merah, "b_fungsional": fungsional >= A["fungsional_mayoritas_min"],
        "c_p90": p90 is not None and p90 <= A["p90_langkah_dtk"],
        "d_mac_mati": galat.get("mac_mati", 0) <= A["mac_mati_maks"], "d_mac_lambat": lambat_pct <= A["mac_lambat_persen_maks"],
    }
    return {"tabel": baris, "fungsional_mayoritas": f"{fungsional}/{len(baris)}", "merah": merah, "tiket": tiket,
            "laten": {"p50": _persentil(ok, 50), "p90": p90, "n": len(ok)}, "galat": galat, "mac_lambat_persen": lambat_pct,
            "vonis": vonis, "LULUS": all(vonis.values())}


if __name__ == "__main__":
    r = rekap(sys.argv[1:])
    print("kasus                       " + "  ".join(f"P{n}" for n in range(1, len(sys.argv))) + "  mayoritas")
    for i, sel, m in r["tabel"]:
        print(f"{i:<28}" + "  ".join(f"{x:<2}" for x in sel) + f"  {'LULUS' if m else 'GAGAL'}")
    print(json.dumps({k: v for k, v in r.items() if k != "tabel"}, ensure_ascii=False))
