"""MilkyBook model via LANGGANAN Claude di PEKERJA MAC (putusan pemilik LANGSUNG 1 Des 2026; kontrak
rantai/KONTRAK-milkybook-langganan-mac-20261201.md, GO MASTER). Mac = HANYA model: satu langkah (system + tool + transkrip)
-> JSON {teks, panggil[]}. Loop agen, izin, pratinjau, kartu, Setuju, audit TETAP di server (putaran). Masukan tool dari Mac
divalidasi skema yang sama (putaran._validasi). Antrean = Redis (tanpa migrasi). Mac mati/tidur -> GalatModel("mac_mati") SEGERA.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Protocol, Tuple

from .model import GalatModel, HasilModel

KUNCI_DETAK = "mb:pekerja:detak"
KUNCI_ANTRE = "mb:pekerja:antre"
KUNCI_HASIL = "mb:pekerja:hasil:{id}"
# BUG-506 (GO MASTER 2 Des): reliable queue (pola SQS visibility timeout / Sidekiq). ambil = BLMOVE antre -> sewa + lease;
# pekerja ack segera; penuai mengembalikan sewa habis-tanpa-ack-tanpa-hasil ke DEPAN antre SATU kali.
KUNCI_SEWA_DAFTAR = "mb:pekerja:sewa"
KUNCI_SEWA = "mb:pekerja:sewa:{id}"
KUNCI_SELESAI = "mb:pekerja:selesai:{id}"
SEWA_DTK = 15
MAKS_ULANG = 1
logger = logging.getLogger(__name__)
BATAS_DETAK_DTK = 90          # detak Mac lebih tua dari ini = Mac mati/tidur
BATAS_LANGKAH_DTK = 45        # satu langkah model (putusan MASTER 1 Des)
MAKS_TUGAS_BYTE = 20 * 1024 * 1024

PROTOKOL = (
    "\n\n# Protokol pekerja (mode langganan)\n"
    "Kamu TIDAK menjalankan alat. Tulis panggilan alat di medan `panggil` sebagai [{nama, masukan}] sesuai skema alat di bawah; "
    "server menjalankannya dan mengirim hasilnya di langkah berikutnya (baris [hasil tool ...] di transkrip). "
    "`teks` = jawaban untuk pengguna (boleh kosong bila hanya memanggil alat). Jangan mengarang hasil alat. "
    "Berkas dokumen pengguna ada di direktori kerja; baca dengan alat Read sesuai nama di transkrip."
)
SKEMA_KELUARAN = {
    "type": "object",
    "properties": {
        "teks": {"type": "string"},
        "panggil": {"type": "array", "items": {"type": "object", "properties": {"nama": {"type": "string"}, "masukan": {"type": "object"}},
                                                 "required": ["nama", "masukan"]}},
    },
    "required": ["teks", "panggil"],
}


class Antrean(Protocol):
    async def detak_terakhir(self) -> Optional[dict]: ...
    async def taruh(self, id_: str, tugas: dict) -> None: ...
    async def tunggu_hasil(self, id_: str, detik: int) -> Optional[dict]: ...


class AntreanRedis:
    """redis.asyncio.Redis (decode_responses=True)."""

    def __init__(self, r):
        self.r = r

    async def detak(self, info: dict) -> None:
        await self.r.set(KUNCI_DETAK, json.dumps({**info, "t": time.time()}), ex=600)

    async def detak_terakhir(self) -> Optional[dict]:
        v = await self.r.get(KUNCI_DETAK)
        return json.loads(v) if v else None

    async def taruh(self, id_: str, tugas: dict) -> None:
        await self.r.rpush(KUNCI_ANTRE, json.dumps({"id": id_, **tugas}))
        await self.r.expire(KUNCI_ANTRE, 300)

    async def ambil(self, tunggu: int) -> Optional[dict]:
        await self.tuai()
        while True:
            v = await self.r.blmove(KUNCI_ANTRE, KUNCI_SEWA_DAFTAR, tunggu, "LEFT", "RIGHT")
            if not v:
                return None
            t = json.loads(v)
            if t.get("kedaluwarsa", 0) >= time.time():
                await self.r.set(KUNCI_SEWA.format(id=t["id"]), "1", ex=SEWA_DTK)
                return t
            # tugas basi (penunggu server sudah menyerah) dibuang; lanjut ke berikutnya tanpa menunggu ulang penuh
            await self.r.lrem(KUNCI_SEWA_DAFTAR, 1, v)
            tunggu = 1

    async def _lepas_sewa(self, id_: str) -> None:
        for v in await self.r.lrange(KUNCI_SEWA_DAFTAR, 0, -1):
            try:
                if json.loads(v).get("id") == id_:
                    await self.r.lrem(KUNCI_SEWA_DAFTAR, 1, v)
            except ValueError:
                await self.r.lrem(KUNCI_SEWA_DAFTAR, 1, v)

    async def ack(self, id_: str) -> None:
        """Pekerja sudah menerima tugas: keluar dari daftar sewa (idempoten). Hasil/galat tetap lewat kirim_hasil."""
        await self._lepas_sewa(id_)

    async def tuai(self) -> int:
        """Sewa habis TANPA ack: tugas yang belum punya hasil & belum basi dikembalikan ke DEPAN antre maks MAKS_ULANG kali.
        Sudah ada hasil/selesai = TIDAK diulang (syarat MASTER). Tiap keputusan = satu baris log (audit)."""
        n = 0
        for v in await self.r.lrange(KUNCI_SEWA_DAFTAR, 0, -1):
            try:
                t = json.loads(v)
            except ValueError:
                await self.r.lrem(KUNCI_SEWA_DAFTAR, 1, v)
                continue
            id_ = str(t.get("id", ""))
            if await self.r.exists(KUNCI_SEWA.format(id=id_)):
                continue  # sewa masih berlaku
            await self.r.lrem(KUNCI_SEWA_DAFTAR, 1, v)
            if await self.r.exists(KUNCI_SELESAI.format(id=id_)) or await self.r.exists(KUNCI_HASIL.format(id=id_)):
                logger.info("[MILKYBOOK] sewa_lepas_sudah_hasil id=%s", id_)
                continue
            if t.get("kedaluwarsa", 0) < time.time():
                logger.info("[MILKYBOOK] sewa_basi id=%s", id_)
                continue
            if int(t.get("ulang", 0)) >= MAKS_ULANG:
                logger.warning("[MILKYBOOK] sewa_hilang id=%s ulang=%s", id_, t.get("ulang"))
                continue
            t["ulang"] = int(t.get("ulang", 0)) + 1
            await self.r.lpush(KUNCI_ANTRE, json.dumps(t))
            await self.r.expire(KUNCI_ANTRE, 300)
            logger.warning("[MILKYBOOK] sewa_ulang id=%s ulang=%s", id_, t["ulang"])
            n += 1
        return n

    async def kirim_hasil(self, id_: str, hasil: dict) -> None:
        k = KUNCI_HASIL.format(id=id_)
        await self.r.rpush(k, json.dumps(hasil))
        await self.r.expire(k, 120)
        await self.r.set(KUNCI_SELESAI.format(id=id_), "1", ex=300)  # penuai: hasil sudah masuk -> tak pernah diulang
        await self._lepas_sewa(id_)

    async def tunggu_hasil(self, id_: str, detik: int) -> Optional[dict]:
        v = await self.r.blpop(KUNCI_HASIL.format(id=id_), timeout=detik)
        return json.loads(v[1]) if v else None


def _teks_isi(isi: Any) -> str:
    if isinstance(isi, str):
        return isi
    if isinstance(isi, list):
        return "\n".join(b.get("text", "") for b in isi if isinstance(b, dict) and b.get("type") == "text")
    return json.dumps(isi, ensure_ascii=False)


def transkrip(messages: List[dict]) -> Tuple[str, List[dict]]:
    """messages (format Messages API) -> (teks transkrip, berkas[{nama, jenis, data_b64}]). Berkas HANYA untuk langkah ini."""
    baris, berkas = [], []
    for m in messages:
        peran = "Pengguna" if m.get("role") == "user" else "Asisten"
        isi = m.get("content")
        if isinstance(isi, str):
            baris.append(f"[{peran}] {isi}")
            continue
        for b in isi or []:
            t = b.get("type")
            if t == "text":
                baris.append(f"[{peran}] {b.get('text', '')}")
            elif t == "tool_use":
                baris.append(f"[Asisten memanggil {b.get('name')} id={b.get('id')}] {json.dumps(b.get('input') or {}, ensure_ascii=False)}")
            elif t == "tool_result":
                gagal = " (GALAT)" if b.get("is_error") else ""
                baris.append(f"[hasil tool id={b.get('tool_use_id')}{gagal}] {_teks_isi(b.get('content'))}")
            elif t in ("image", "document"):
                src = b.get("source") or {}
                jenis = src.get("media_type", "application/octet-stream")
                ext = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(jenis, "bin")
                nama = f"berkas-{len(berkas) + 1}.{ext}"
                berkas.append({"nama": nama, "jenis": jenis, "data_b64": src.get("data", "")})
                baris.append(f"[{peran} melampirkan berkas: {nama} — baca dengan alat Read]")
            # thinking/redacted: tak relevan untuk pekerja
    return "\n".join(baris), berkas


def hasil_dari_keluaran(keluaran: Any, model: str) -> HasilModel:
    if not isinstance(keluaran, dict) or not isinstance(keluaran.get("panggil", []), list):
        raise GalatModel("lain", "keluaran pekerja bukan JSON sesuai skema")
    konten: List[Dict[str, Any]] = []
    teks = keluaran.get("teks") or ""
    if isinstance(teks, str) and teks.strip():
        konten.append({"type": "text", "text": teks})
    for p in keluaran.get("panggil") or []:
        if not isinstance(p, dict) or not isinstance(p.get("nama"), str):
            raise GalatModel("lain", "panggilan alat pekerja tak sah")
        konten.append({"type": "tool_use", "id": f"tu_lg_{uuid.uuid4().hex[:12]}", "name": p["nama"],
                       "input": p.get("masukan") if isinstance(p.get("masukan"), dict) else {}})
    if not konten:
        konten.append({"type": "text", "text": ""})
    stop = "tool_use" if any(b["type"] == "tool_use" for b in konten) else "end_turn"
    return HasilModel(konten, stop, {}, f"langganan:{model}")


class PemanggilLangganan:
    """Pengganti PemanggilAnthropic (antarmuka sama). `jarak_jauh` = putaran memancarkan progres per langkah."""
    jarak_jauh = True

    def __init__(self, antrean: Antrean, model: str = "sonnet", batas_langkah: int = BATAS_LANGKAH_DTK,
                 batas_detak: int = BATAS_DETAK_DTK, jam=time.time):
        self.antrean, self.model, self.batas_langkah, self.batas_detak, self._jam = antrean, model, batas_langkah, batas_detak, jam

    async def mac_hidup(self) -> Tuple[bool, Optional[dict]]:
        d = await self.antrean.detak_terakhir()
        return bool(d and self._jam() - float(d.get("t", 0)) <= self.batas_detak), d

    async def cek_otentikasi(self) -> str:
        hidup, d = await self.mac_hidup()
        if not hidup:
            return "galat:mac_mati"
        if not (d or {}).get("cli_ok"):
            return f"galat:cli:{str((d or {}).get('cli', ''))[:60]}"
        return "ok"

    async def __call__(self, *, system, messages, tools, effort="medium") -> HasilModel:
        hidup, _ = await self.mac_hidup()
        if not hidup:
            raise GalatModel("mac_mati", "detak")
        teks, berkas = transkrip(messages)
        tugas = {
            "system": "".join(b.get("text", "") for b in system) + PROTOKOL,
            "alat": [{"nama": t.get("name"), "deskripsi": t.get("description", ""), "skema": t.get("input_schema")} for t in tools],
            "transkrip": teks, "berkas": berkas, "model": self.model, "skema_keluaran": SKEMA_KELUARAN,
            "kedaluwarsa": self._jam() + self.batas_langkah,
        }
        if len(json.dumps(tugas)) > MAKS_TUGAS_BYTE:
            raise GalatModel("lain", "tugas terlalu besar")
        id_ = uuid.uuid4().hex
        await self.antrean.taruh(id_, tugas)
        h = await self.antrean.tunggu_hasil(id_, self.batas_langkah)
        if h is None:
            raise GalatModel("mac_lambat", f"> {self.batas_langkah} dtk")
        if h.get("galat"):
            raise GalatModel("lain", str(h["galat"])[:120])
        return hasil_dari_keluaran(h.get("keluaran"), self.model)
