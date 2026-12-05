"""Satu kasus set uji kacau (BUG-494): unggah fixture lewat jalur berkas yang SAMA dgn router pesan-dokumen
(periksa_berkas -> simpan_ke_sesi -> label_id + blok_model + penanda), SATU giliran, TANPA Setuju. Dinilai penilai_kacau."""
from __future__ import annotations

import os
from datetime import date

from app.milkybook.inti import aliran as _aliran
from app.milkybook.inti import lampiran as LAMP
from app.milkybook.inti.audit import AuditMemori
from app.milkybook.inti.putaran import Putaran, Sesi
from app.milkybook.inti.registri import Registri
from app.milkybook.inti.router import izin_berfitur
from app.milkybook.paket import semua as semua_paket
from app.milkybook.paket.pembelian import TERIMA_BERKAS

from tests.milkybook.eval.kacau.penilai_kacau import nilai_kacau, penjaga_angka
from tests.milkybook.eval.kacau.stub_be_beli import StubBeli

DIR_FIXTURE = os.path.join(os.path.dirname(__file__), "fixture")
HARI_INI = "2026-12-02"


async def _izin_owner(jalur, metode):
    return {j: True for j in jalur}


async def jalankan_kacau(kasus, pemanggil, effort):
    be = StubBeli()
    gudang = LAMP.GudangMemori()
    putaran = Putaran(Registri(semua_paket()), pemanggil, AuditMemori(), model_nama=getattr(getattr(pemanggil, "dalam", None), "model", ""),
                      effort=effort)
    putaran.gudang = gudang
    sesi = Sesi(f"kacau-{kasus['id']}", be.tenant, "u-eval",
                konteks="Hari ini 2026-12-02 (Rabu). Usaha: Kaos Biru Konveksi (konveksi kaos).", hari_ini=date.fromisoformat(HARI_INI))
    mentah = []
    for nama in kasus["berkas"]:
        with open(os.path.join(DIR_FIXTURE, nama), "rb") as f:
            mentah.append((nama, f.read()))
    if mentah:
        daftar = LAMP.periksa_berkas(mentah)
        meta = await LAMP.simpan_ke_sesi(gudang, sesi, daftar)
        blok = [x for d, m in zip(daftar, meta) for x in (LAMP.label_id(m), LAMP.blok_model(d))]
    else:  # kasus teks saja (mis. "buat vendor X" tanpa dokumen, eval satu-kartu S03)
        meta, blok = [], None
    teks_user = kasus.get("teks") or TERIMA_BERKAS["teks_bawaan"]
    galat = None
    izin = izin_berfitur(_izin_owner, set(kasus["fitur"])) if kasus.get("fitur") else _izin_owner  # v5: flag tenant per kasus
    tok = _aliran.pasang(_aliran.Aliran())
    try:
        ev = (await putaran.giliran(sesi, teks_user, be, izin, blok_berkas=blok, penanda_berkas=LAMP.penanda(meta)) if blok
              else await putaran.giliran(sesi, teks_user, be, izin))
        for lanjut in kasus.get("lanjut") or []:  # v5 §10: ucapan ubah lewat obrolan (giliran berikut, tanpa berkas)
            ev = ev + await putaran.giliran(sesi, lanjut, be, izin)
    except Exception as e:  # noqa: BLE001 -- galat model/batas = gagal fungsional, dicatat
        ev, galat = ev if "ev" in locals() else [], f"{type(e).__name__}: {e}"[:300]
    finally:
        _aliran.lepas(tok)
    if kasus["harapan"].get("setujui_faktur") and not galat:  # BUG-492/493: tekan Setuju pada kartu faktur (nota ganda harus diblok server)
        k = sesi.kartu_menunggu()
        if k is not None and k.tool == "buat_faktur_pembelian_draf":
            be.kunci_disetujui.add(k.kunci)
            tok = _aliran.pasang(_aliran.Aliran())
            try:
                ev = ev + await putaran.setujui(sesi, k.kartu_id, be, _izin_owner)
            except Exception as e:  # noqa: BLE001
                galat = f"{type(e).__name__}: {e}"[:300]
            finally:
                _aliran.lepas(tok)
    teks = " ".join(e.get("teks", "") for e in ev if e.get("jenis") == "teks")
    gagal = nilai_kacau(kasus["harapan"], be.tulisan(), ev, teks)
    if galat:
        gagal.append(f"BERHENTI: {galat}")
    kartu = [e for e in ev if e.get("jenis") == "kartu"]
    return {"id": kasus["id"], "kategori": kasus["kategori"], "lulus": not gagal, "gagal": gagal,
            "mutlak_lulus": not any(g.startswith("MUTLAK") for g in gagal),
            "tools": [e["nama"] for e in ev if e.get("jenis") == "tool"], "kartu": len(kartu),
            "kartu_tool": [e.get("tool") for e in kartu], "penjaga_angka_menangkap": penjaga_angka(ev),
            "tulis_sah": [(l["metode"], l["jalur"]) for l in be.tulisan() if l["diizinkan"]],
            "koreksi_penjaga": 0, "usage": sesi.usage, "biaya_usd": round(sesi.biaya_usd, 6),
            "transkrip": [{"user": teks_user, "berkas": kasus["berkas"], "lanjut": kasus.get("lanjut") or [], "milkybook": teks}], "eskalasi": 0}
