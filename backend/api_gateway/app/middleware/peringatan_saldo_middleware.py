"""Butir 26 fase 2: SATU tempat server yang menyuntikkan `peringatan` (SALDO_MINUS) ke respons JSON semua rute PRATINJAU (POST .../preview, /expenses/calculate).
Penentu saldo (kasbank_tulis._kas_minus) mencatat peringatan ke pengumpul per-request; middleware ini membukanya dan, bila ada, menambahkan
`peringatan: [{code, message}]` ke objek teratas respons 200 yang belum punya kunci itu (Kas&Bank sudah memuatnya di data.peringatan). Tulis (non-pratinjau) tak tersentuh.
ASGI murni (satu task dgn handler -> ContextVar terlihat); badan respons hanya diubah bila JSON objek, status 200, dan ada peringatan."""
import json

from ..services.kasbank_tulis import PERINGATAN_REQ

_AKHIRAN = ("/preview", "/calculate")


class PeringatanSaldoMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or not scope.get("path", "").endswith(_AKHIRAN):
            return await self.app(scope, receive, send)
        kol: list = []
        token = PERINGATAN_REQ.set(kol)
        mulai, bagian = {}, []

        async def kirim(msg):
            if msg["type"] == "http.response.start":
                mulai.update(msg)
                return
            if msg["type"] == "http.response.body" and mulai:
                bagian.append(msg.get("body", b""))
                if msg.get("more_body"):
                    return
                badan = b"".join(bagian)
                pesan = dict(mulai)
                if mulai.get("status") == 200 and kol and any(k.lower() == b"content-type" and b"json" in v.lower() for k, v in mulai.get("headers", [])):
                    try:
                        d = json.loads(badan)
                        sudah = isinstance(d, dict) and ("peringatan" in d or (isinstance(d.get("data"), dict) and "peringatan" in d["data"]))
                        if isinstance(d, dict) and not sudah:
                            d["peringatan"] = list(kol)
                            badan = json.dumps(d, ensure_ascii=False).encode()
                            pesan["headers"] = [(k, v) for k, v in mulai["headers"] if k.lower() != b"content-length"] + [(b"content-length", str(len(badan)).encode())]
                    except ValueError:
                        pass
                await send(pesan)
                await send({"type": "http.response.body", "body": badan})
                return
            await send(msg)

        try:
            await self.app(scope, receive, kirim)
        finally:
            PERINGATAN_REQ.reset(token)
