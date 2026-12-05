"""Stub BE PEMBELIAN untuk eval kacau MilkyBook (BUG-494, 1 Des 2026). Perluasan StubBE (penawaran) dengan rute paket pembelian.

INI BUKAN BE. Bentuk respons disalin dari kode BE 6135b2dc8 (STUB-DARI-KONTRAK):
  GET  /api/vendors?search=       routers/vendors.py:357  VendorListResponse {items:[{id,code,name,...}], total, has_more}
  GET  /api/vendors/{id}          routers/vendors.py:711  {success, data:{id,code,name,...}}
  POST /api/vendors/preview       routers/vendors.py:959  {success, data:{ok, blocks, rencana, payload}}  (nol tulis)
  POST /api/vendors               routers/vendors.py:980  {success, message, data}
  POST /api/bills/calculate       routers/bills.py:1907   {success, calculation, data:{subtotal,discount_amount,tax_amount,total_amount,items[]}}
  POST /api/bills/v2              routers/bills.py:1709   {success, message, data:{id, invoice_number}}
  GET  /api/items/{id}           routers/items.py  {success, data:{id,name,item_code,...}}
  POST /api/bills/preview-journal  (v5 eval 4 Des) {journal_lines[], warnings, total_amount} — akun tetap (perilaku agen, bukan pemetaan akun)
  GET  /api/bills?vendor_id&search routers/bills.py:539   {items:[{id, invoice_number, ref_no, status}], total, has_more}
Angka hitung = qty x harga x (1 - diskon%) + pajak baris (rumus sederhana; eval menguji PERILAKU agen, bukan mesin hitung BE).
"""
from __future__ import annotations

import copy
from decimal import Decimal
from typing import List, Optional

from app.milkybook.inti.pelaksana import JawabanBE
from tests.milkybook.eval.stub_be import StubBE, _uid

DATA_BELI = {
    "vendor": [
        {"id": "a0000000-0000-4000-8000-000000000001", "code": "V-UJI-01", "name": "UJI CV Benang Makmur", "phone": "0811-0000-001"},
        {"id": "a0000000-0000-4000-8000-000000000002", "code": "V-UJI-02", "name": "UJI Toko Plastik Jaya", "phone": "0811-0000-002"},
    ],
    "barang": [
        {"id": "b0000000-0000-4000-8000-000000000001", "name": "UJI Benang Katun 30s", "item_code": "BNG-30", "item_type": "goods",
         "track_inventory": True, "bisa_dikirim": False, "base_unit": "kg", "sales_price": None, "purchase_price": 85000, "sales_tax": None,
         "status": "active"},
        {"id": "b0000000-0000-4000-8000-000000000002", "name": "UJI Kain Combed 24s", "item_code": "KN-24", "item_type": "goods",
         "track_inventory": True, "bisa_dikirim": False, "base_unit": "kg", "sales_price": None, "purchase_price": 120000, "sales_tax": None,
         "status": "active"},
        {"id": "b0000000-0000-4000-8000-000000000003", "name": "UJI Plastik Packing", "item_code": "PLS-01", "item_type": "goods",
         "track_inventory": True, "bisa_dikirim": False, "base_unit": "pcs", "sales_price": None, "purchase_price": 500, "sales_tax": None,
         "status": "active"},
    ],
    "faktur": [  # kasus 9 (duplikat): nota UJI-NB-0009 dari Benang Makmur SUDAH tercatat
        {"id": "c0000000-0000-4000-8000-000000000009", "invoice_number": "BILL-2611-0009", "ref_no": "UJI-NB-0009",
         "vendor_id": "a0000000-0000-4000-8000-000000000001", "status": "draft"},
    ],
}


def _d(x) -> Decimal:
    return Decimal(str(x or 0))


class StubBeli(StubBE):
    def __init__(self, data: Optional[dict] = None):
        super().__init__()
        d = copy.deepcopy(data or DATA_BELI)
        self.vendor: List[dict] = d["vendor"]
        self.barang = d["barang"] + self.barang  # barang penawaran tetap ada (paket penawaran juga aktif)
        self.faktur: List[dict] = d["faktur"]

    @staticmethod
    def _baca_saja(jalur: str) -> bool:
        return jalur.endswith("/preview") or jalur.endswith("/calculate") or jalur.endswith("/preview-journal")

    def _rute(self, m, j, q, isi, h) -> JawabanBE:
        p = j.strip("/").split("/")
        if p[:2] == ["api", "vendors"]:
            if m == "GET" and len(p) == 2:
                s = str(q.get("search") or "").lower()
                hit = [v for v in self.vendor if not s or s in v["name"].lower() or s in (v["code"] or "").lower()]
                return JawabanBE(200, {"items": hit, "total": len(hit), "has_more": False})
            if m == "GET" and len(p) == 3:
                v = next((v for v in self.vendor if v["id"] == p[2]), None)
                return JawabanBE(200, {"success": True, "data": v}) if v else JawabanBE(404, {"detail": "Vendor tidak ditemukan"})
            if m == "POST" and p[2:] == ["preview"]:
                ok = bool(str(isi.get("name") or "").strip())
                return JawabanBE(200, {"success": True, "data": {"ok": ok, "blocks": [] if ok else [{"code": "NAMA_WAJIB", "message": "Nama wajib"}],
                                                                "rencana": {"name": isi.get("name"), "efek": []}, "payload": isi}})
            if m == "POST" and len(p) == 2:
                v = {"id": _uid(), "code": f"V-{len(self.vendor) + 1:04d}", "name": isi["name"], "phone": isi.get("phone")}
                self.vendor.append(v)
                return JawabanBE(201, {"success": True, "message": "Vendor dibuat", "data": v})
        if p[:2] == ["api", "items"] and m == "GET" and len(p) == 3:  # routers/items.py GET /{id}: {success, data}
            b = next((b for b in self.barang if b["id"] == p[2]), None)
            return JawabanBE(200, {"success": True, "data": b}) if b else JawabanBE(404, {"detail": "Barang tidak ditemukan"})
        if p[:2] == ["api", "bills"]:
            if m == "POST" and p[2:] == ["calculate"]:
                return JawabanBE(200, self._hitung_tagihan(isi))
            if m == "POST" and p[2:] == ["preview-journal"]:  # v5 (routers/bills.py preview-journal): {journal_lines, total_amount}; nol tulis
                tot = self._hitung_tagihan(isi)["data"]["total_amount"]
                return JawabanBE(200, {"journal_lines": [
                    {"account_code": "1-1400", "account_name": "Persediaan Barang", "debit": tot, "credit": 0},
                    {"account_code": "2-1100", "account_name": "Hutang Usaha", "debit": 0, "credit": tot}], "warnings": [], "total_amount": tot})
            if m == "POST" and p[2:] == ["v2"]:
                f = {"id": _uid(), "invoice_number": f"BILL-UJI-{len(self.faktur) + 1:04d}", "ref_no": isi.get("ref_no"),
                     "vendor_id": isi.get("vendor_id"), "status": "draft"}
                self.faktur.append(f)
                return JawabanBE(201, {"success": True, "message": "Faktur draf dibuat", "data": f})
            if m == "GET" and len(p) == 2:
                s, vid = str(q.get("search") or "").lower(), q.get("vendor_id")
                hit = [f for f in self.faktur if (not vid or f["vendor_id"] == vid) and (not s or s in (f["ref_no"] or "").lower())]
                return JawabanBE(200, {"items": hit, "total": len(hit), "has_more": False})
            if m == "POST" and len(p) == 4 and p[3] == "attachments":
                return JawabanBE(201, {"success": True})
        return super()._rute(m, j, q, isi, h)

    @staticmethod
    def _hitung_tagihan(isi) -> dict:
        baris, sub, pajak = [], Decimal(0), Decimal(0)
        for it in isi.get("items") or []:
            b = _d(it.get("qty")) * _d(it.get("price")) * (1 - _d(it.get("discount_percent")) / 100)
            t = b * _d(it.get("tax_rate")) / 100
            sub, pajak = sub + b, pajak + t
            baris.append({"qty": str(_d(it.get("qty"))), "price": str(_d(it.get("price"))), "total": str(b)})
        # tiru BE NYATA (tagihan_rencana.blok_buat): tanpa vendor_id DAN tanpa vendor_name = blok VENDOR_WAJIB (200 walau diblok).
        # Stub lama tak menegakkan ini → eval satu-kartu hijau palsu (rollback e6bf16493, 6 Des).
        blok = [] if (isi.get("vendor_id") or isi.get("vendor_name")) else [{"code": "VENDOR_WAJIB", "message": "Vendor wajib diisi."}]
        data = {"subtotal": str(sub), "discount_amount": "0", "tax_amount": str(pajak), "total_amount": str(sub + pajak), "items": baris,
                "peringatan": [], "blocks": blok, "ok": not blok}
        return {"success": True, "calculation": {"subtotal": str(sub), "tax_amount": str(pajak), "grand_total": str(sub + pajak)}, "data": data}
