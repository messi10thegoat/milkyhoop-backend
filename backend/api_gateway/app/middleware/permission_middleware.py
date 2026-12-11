"""
Permission Middleware - Route-based RBAC Enforcement

Checks permissions based on URL pattern and HTTP method.
Applied globally to all routes matching the patterns.

IRON LAW COMPLIANCE:
- Law 0: Separation of Concerns - Permission layer separate from business logic
- Law 10: AI Safety - All permission decisions logged
- Law 12: Audit Immutability - Denials logged for audit
"""
import logging
import re
from typing import List, Tuple, Optional
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from backend.api_gateway.app.services.policy_engine_client import get_policy_engine

logger = logging.getLogger(__name__)


# Route patterns mapped to (module, action)
# Format: (url_pattern_regex, http_methods, module, action)
ROUTE_PERMISSIONS: List[Tuple[str, List[str], str, str]] = [
    # Sales Invoices
    (r"^/api/sales-invoices/summary$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/calculate$", ["POST"], "sales_invoice", "R"),
    (r"^/api/sales-orders/calculate$", ["POST"], "sales_order", "R"),  # 3d pratinjau
    # Milkybook (24 Okt 2026, CONVERSATIONAL, paket aktivasi): percakapan = membaca/mengusulkan; setiap aksi BE di baliknya
    # dijalankan sebagai permintaan internal dengan token pengguna dan diperiksa pola rutenya sendiri. Huruf masuk = quote R (pilot).
    (r"^/api/milkybook/(sesi|sesi/[^/]+/pesan|kartu/[^/]+/(setuju|tolak|ubah|urungkan))$", ["POST"], "quote", "R"),  # urungkan v5 = salin izin rute kartu sejenis (butir 6); hapus draf tetap lewat izin DELETE /api/bills pengguna
    # F (PEMILIK LANGSUNG 1 Des, tabel 14 peran): unggah dokumen = izin MODUL TUJUAN paket penerima berkas (pembelian = Faktur Pembelian C).
    (r"^/api/milkybook/sesi/[^/]+/pesan-dokumen$", ["POST"], "purchase_invoice", "C"),
    (r"^/api/milkybook/antrean$", ["POST"], "purchase_invoice", "C"),  # MB-U7 unggah banyak nota (latar) = salinan pesan-dokumen (butir 6, GO MASTER 7 Des); flag milkybook_antrean_v1 dicek di handler (mati = 404)
    (r"^/api/milkybook/antrean$", ["GET"], "quote", "R"),  # MB-U7 daftar antrean "Tinjau (N)" = salinan GET /sesi (butir 6, GO MASTER 7 Des)
    (r"^/api/milkybook/sesi/[^/]+$", ["GET"], "quote", "R"),  # #7 pulihkan percakapan (READ-authz: GET tak terpetakan = tertutup)
    (r"^/api/milkybook/sesi/[^/]+/lampiran/[^/]+/pratinjau$", ["GET"], "quote", "R"),  # thumbnail riwayat = izin pulihkan (salin)
    (r"^/api/milkybook/sesi/[^/]+/antre/[^/]+$", ["DELETE"], "quote", "R"),  # #10 Esc: batalkan pesan antre (izin = pesan)
    (r"^/api/milkybook/sesi/[^/]+/berhenti$", ["POST"], "quote", "R"),  # tombol stop (izin = pesan)
    (r"^/api/milkybook/sesi$", ["GET"], "quote", "R"),  # daftar percakapan
    (r"^/api/milkybook/manifest$", ["GET"], "quote", "R"),
    (r"^/api/milkybook/kesehatan-model$", ["GET"], "tenant_settings", "U"),  # PROBE-MODEL: admin = izin PATCH /api/settings (butir 6)  # manifest paket (aksi unggah) — izin = daftar percakapan (butir 6)
    (r"^/api/milkybook/sesi/[^/]+$", ["PATCH"], "quote", "R"),  # ganti nama / arsip percakapan
    (r"^/api/milkybook/v2/pelanggan$", ["GET"], "customer", "R"),
    (r"^/api/milkybook/v2/barang$", ["GET"], "item", "R"),  # v2 cari barang + harga master + ukuran (flag milkybook_v2)
    (r"^/api/milkybook/v2/percakapan$", ["GET", "POST"], "quote", "R"),  # v2 draf per percakapan (V469): milik pengguna, izin = obrolan
    (r"^/api/milkybook/v2/percakapan/[^/]+$", ["GET", "PUT"], "quote", "R"),
    (r"^/api/milkybook/v2/tafsir$", ["POST"], "quote", "R"),  # v2 cadangan LLM (P5): baca saja, izin = obrolan
    (r"^/api/milkybook/v2/pengingat(/[^/]+/baca)?$", ["GET", "POST"], "purchase_invoice", "R"),  # v5 t3 pengingat jatuh tempo FPB: izin = baca faktur pembelian (salin rute FPB sejenis, butir 6)
    (r"^/api/milkybook/v2/biaya/pratinjau$", ["GET"], "expense", "R"),  # v2 kartu tinjau catat biaya (baca)
    (r"^/api/milkybook/v2/biaya$", ["POST"], "expense", "C"),  # v2 catat biaya = POST /expenses posted; izin P dicek di handler
    (r"^/api/milkybook/v2/penawaran$", ["POST"], "quote", "C"),  # buat atomik; master baru dicek izin customer/item C di handler  # v2 cari pelanggan berfakta (flag milkybook_v2)
    (r"^/api/quotes/calculate$", ["POST"], "quote", "R"),  # Penawaran CW pratinjau, nol tulis
    (r"^/api/quotes/[^/]+/edit/preview$", ["POST"], "quote", "U"),  # pratinjau ubah penawaran (13 Okt), izin = PATCH
    (r"^/api/quotes/[^/]+/delete/preview$", ["POST"], "quote", "D"),  # QA-AGEN 25 Okt: pratinjau hapus satu penawaran, izin = DELETE
    # Aksi massal daftar (U1b F1, 5 Okt): ekspor CSV = BACA (izin R modul), DI ATAS pola POST umum (= C). Pengiriman = izin faktur.
    (r"^/api/sales-orders/bulk/export$", ["POST"], "sales_order", "R"),
    # F2: izin = izin aksi tunggalnya (confirm = POST SO = C; hapus = DELETE SO = D); pratinjau ikut tulisnya
    (r"^/api/sales-orders/bulk/(confirm|confirm/preview)$", ["POST"], "sales_order", "C"),
    (r"^/api/sales-orders/bulk/(delete|delete/preview)$", ["POST"], "sales_order", "D"),
    (r"^/api/quotes/bulk/export$", ["POST"], "quote", "R"),
    # F3: izin = izin aksi tunggalnya (kirim = POST penawaran = C; hapus = DELETE penawaran = D); pratinjau ikut tulisnya
    (r"^/api/quotes/bulk/(send|send/preview)$", ["POST"], "quote", "C"),
    (r"^/api/quotes/bulk/(delete|delete/preview)$", ["POST"], "quote", "D"),
    (r"^/api/proformas/bulk/export$", ["POST"], "proforma", "R"),
    # F4: izin = izin /cancel tunggal (POST proforma = C); pratinjau ikut tulisnya. TIDAK ada rute terbit massal.
    (r"^/api/proformas/bulk/(cancel|cancel/preview)$", ["POST"], "proforma", "C"),
    (r"^/api/sales-invoices/bulk/export$", ["POST"], "sales_invoice", "R"),
    (r"^/api/customer-deposits/bulk/export$", ["POST"], "customer_deposit", "R"),
    (r"^/api/receive-payments/bulk/export$", ["POST"], "receive_payment", "R"),
    (r"^/api/deliveries/bulk/export$", ["POST"], "sales_invoice", "R"),
    (r"^/api/credit-notes/bulk/export$", ["POST"], "credit_note", "R"),
    # F5: PDF massal = izin PDF tunggal (R modul); tautan bagikan massal (+pratinjau) = izin share tunggal (E modul)
    (r"^/api/sales-orders/bulk/pdf$", ["POST"], "sales_order", "R"),
    (r"^/api/sales-orders/bulk/(share|share/preview)$", ["POST"], "sales_order", "E"),
    (r"^/api/quotes/bulk/pdf$", ["POST"], "quote", "R"),
    (r"^/api/quotes/bulk/(share|share/preview)$", ["POST"], "quote", "E"),
    (r"^/api/proformas/bulk/pdf$", ["POST"], "proforma", "R"),
    (r"^/api/proformas/bulk/(share|share/preview)$", ["POST"], "proforma", "E"),
    (r"^/api/sales-invoices/bulk/pdf$", ["POST"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/bulk/(share|share/preview)$", ["POST"], "sales_invoice", "E"),
    (r"^/api/customer-deposits/bulk/pdf$", ["POST"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/bulk/(share|share/preview)$", ["POST"], "customer_deposit", "E"),
    (r"^/api/receive-payments/bulk/pdf$", ["POST"], "receive_payment", "R"),
    (r"^/api/receive-payments/bulk/(share|share/preview)$", ["POST"], "receive_payment", "E"),
    (r"^/api/deliveries/bulk/pdf$", ["POST"], "sales_invoice", "R"),
    (r"^/api/deliveries/bulk/(share|share/preview)$", ["POST"], "sales_invoice", "E"),
    (r"^/api/credit-notes/bulk/pdf$", ["POST"], "credit_note", "R"),
    (r"^/api/credit-notes/bulk/(share|share/preview)$", ["POST"], "credit_note", "E"),
    # B1a Pembelian (28 Okt): ekspor CSV + PDF massal = BACA (izin R modul == GET /documents/<kind>/{id}/pdf); TANPA bagikan massal
    (r"^/api/purchase-orders/bulk/(export|pdf)$", ["POST"], "purchase_order", "R"),
    # L7 (31 Okt): bagikan massal Pembelian (+pratinjau) = izin share tunggal (E modul), sama dengan Penjualan F5
    (r"^/api/purchase-orders/bulk/(share|share/preview)$", ["POST"], "purchase_order", "E"),
    (r"^/api/bills/bulk/(share|share/preview)$", ["POST"], "purchase_invoice", "E"),
    # L7 lanjutan (1 Nov): modul izin == PDF tunggal/massal jenis itu (GRN = purchase_order)
    (r"^/api/goods-receipts/bulk/(share|share/preview)$", ["POST"], "purchase_order", "E"),
    (r"^/api/bill-payments/bulk/(share|share/preview)$", ["POST"], "send_payment", "E"),
    (r"^/api/vendor-deposits/bulk/(share|share/preview)$", ["POST"], "vendor_deposit", "E"),
    (r"^/api/vendor-credits/bulk/(share|share/preview)$", ["POST"], "debit_note", "E"),
    # B1b-1 (28 Okt): PO aksi massal = izin aksi tunggalnya (/{id}/send P, /{id}/cancel V, DELETE /{id} D), pratinjau = tulisnya
    (r"^/api/purchase-orders/bulk/(send|send/preview)$", ["POST"], "purchase_order", "P"),
    (r"^/api/purchase-orders/bulk/(cancel|cancel/preview)$", ["POST"], "purchase_order", "V"),
    (r"^/api/purchase-orders/bulk/(delete|delete/preview)$", ["POST"], "purchase_order", "D"),
    # B1b-2 (29 Okt): hapus draf massal Pembelian = izin DELETE /{id} tunggal modulnya (D); pratinjau = tulisnya
    (r"^/api/bills/bulk/(delete|delete/preview)$", ["POST"], "purchase_invoice", "D"),
    (r"^/api/bill-payments/bulk/(delete|delete/preview)$", ["POST"], "send_payment", "D"),
    (r"^/api/vendor-deposits/bulk/(delete|delete/preview)$", ["POST"], "vendor_deposit", "D"),
    (r"^/api/vendor-credits/bulk/(delete|delete/preview)$", ["POST"], "debit_note", "D"),
    (r"^/api/goods-receipts/bulk/(export|pdf)$", ["POST"], "purchase_order", "R"),  # izin GRN = modul purchase_order (== PDF GRN)
    (r"^/api/bills/bulk/(export|pdf)$", ["POST"], "purchase_invoice", "R"),
    (r"^/api/bill-payments/bulk/(export|pdf)$", ["POST"], "send_payment", "R"),
    (r"^/api/vendor-deposits/bulk/(export|pdf)$", ["POST"], "vendor_deposit", "R"),
    (r"^/api/vendor-credits/bulk/(export|pdf)$", ["POST"], "debit_note", "R"),
    # L1 lampiran SO (24 Sep 2026) -- eksplisit, di atas pola umum SO. Tanpa
    # baris ini POST .../attachments jatuh ke `^/api/sales-orders` POST = "C":
    # menambah lampiran ke SO yang SUDAH ADA = mengubahnya ("U").
    (r"^/api/sales-orders/[^/]+/attachments$", ["POST"], "sales_order", "U"),
    (r"^/api/sales-orders/[^/]+/attachments$", ["GET"], "sales_order", "R"),
    (r"^/api/sales-orders/[^/]+/attachments/[^/]+/download$", ["GET"], "sales_order", "R"),
    (r"^/api/sales-orders/[^/]+/attachments/[^/]+$", ["DELETE"], "sales_order", "D"),
    # W-20261013-LAMPIRAN-SO: tab Lampiran panel SO (seluruh keluarga SO). Rute ini = baca SO; tiap GRUP
    # dokumen anak disaring lagi di handler dgn izin rute /download modulnya (izin_rute_pengguna di bawah).
    (r"^/api/sales-orders/[^/]+/lampiran$", ["GET"], "sales_order", "R"),
    # LAMPIRAN-TANPA-SO (15 Okt 2026): GET /api/lampiran/{jenis}/{id} -- izin rute = R modul jenis dokumen itu (SJ = modul faktur,
    # sama dengan /api/deliveries); tiap GRUP disaring lagi di handler (susun_dengan_izin). Jenis lain -> tak terpetakan = TERTUTUP.
    (r"^/api/lampiran/sales_order/[^/]+$", ["GET"], "sales_order", "R"),
    (r"^/api/lampiran/sales_invoice/[^/]+$", ["GET"], "sales_invoice", "R"),
    (r"^/api/lampiran/receive_payment/[^/]+$", ["GET"], "receive_payment", "R"),
    (r"^/api/lampiran/customer_deposit/[^/]+$", ["GET"], "customer_deposit", "R"),
    (r"^/api/lampiran/proforma/[^/]+$", ["GET"], "proforma", "R"),
    (r"^/api/lampiran/delivery/[^/]+$", ["GET"], "sales_invoice", "R"),
    (r"^/api/lampiran/credit_note/[^/]+$", ["GET"], "credit_note", "R"),
    (r"^/api/lampiran/quote/[^/]+$", ["GET"], "quote", "R"),
    # LAMPIRAN-PEMBELIAN F1 (30 Okt 2026): keluarga FPB <-> PK
    (r"^/api/lampiran/bill/[^/]+$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/lampiran/payment_out/[^/]+$", ["GET"], "send_payment", "R"),
    # LAMPIRAN-PEMBELIAN F2a (30 Okt 2026): keluarga PO / Nota Debit + rute pabrik lampiran keduanya (pola NK: tambah lampiran = U)
    (r"^/api/lampiran/purchase_order/[^/]+$", ["GET"], "purchase_order", "R"),
    (r"^/api/lampiran/vendor_credit/[^/]+$", ["GET"], "debit_note", "R"),
    # LAMPIRAN-BACA-KASBANK (10 Nov 2026): Kas&Bank = R kas_bank; kasbon = R payroll (+ pay-group per dokumen di handler -> 404)
    (r"^/api/lampiran/bank_transaction/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/lampiran/bank_transfer/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/lampiran/employee_advance/[^/]+$", ["GET"], "payroll", "R"),
    (r"^/api/lampiran/expense/[^/]+$", ["GET"], "expense", "R"),   # B8b: sama dgn GET /api/expenses/{id}/attachments
    (r"^/api/purchase-orders/[^/]+/attachments$", ["POST"], "purchase_order", "U"),
    (r"^/api/purchase-orders/[^/]+/attachments$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase-orders/[^/]+/attachments/[^/]+/download$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase-orders/[^/]+/attachments/[^/]+$", ["DELETE"], "purchase_order", "D"),
    (r"^/api/vendor-credits/[^/]+/attachments$", ["POST"], "debit_note", "U"),
    (r"^/api/vendor-credits/[^/]+/attachments$", ["GET"], "debit_note", "R"),
    (r"^/api/vendor-credits/[^/]+/attachments/[^/]+/download$", ["GET"], "debit_note", "R"),
    (r"^/api/vendor-credits/[^/]+/attachments/[^/]+$", ["DELETE"], "debit_note", "D"),
    # LAMPIRAN-PEMBELIAN F2b (31 Okt 2026): GRN (izin = modul purchase_order, sama dgn rute GRN lain) + Uang Muka Pembelian
    (r"^/api/lampiran/goods_receipt/[^/]+$", ["GET"], "purchase_order", "R"),
    (r"^/api/lampiran/vendor_deposit/[^/]+$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/goods-receipts/[^/]+/attachments$", ["POST"], "purchase_order", "U"),
    (r"^/api/goods-receipts/[^/]+/attachments$", ["GET"], "purchase_order", "R"),
    (r"^/api/goods-receipts/[^/]+/attachments/[^/]+/download$", ["GET"], "purchase_order", "R"),
    (r"^/api/goods-receipts/[^/]+/attachments/[^/]+$", ["DELETE"], "purchase_order", "D"),
    (r"^/api/vendor-deposits/[^/]+/attachments$", ["POST"], "vendor_deposit", "U"),
    (r"^/api/vendor-deposits/[^/]+/attachments$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+/attachments/[^/]+/download$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+/attachments/[^/]+$", ["DELETE"], "vendor_deposit", "D"),
    # LAMPIRAN-NK-QUOTE (15 Okt 2026): lampiran nota kredit & penawaran -- pola SO (tambah lampiran ke dokumen ada = U)
    (r"^/api/credit-notes/[^/]+/attachments$", ["POST"], "credit_note", "U"),
    (r"^/api/credit-notes/[^/]+/attachments$", ["GET"], "credit_note", "R"),
    (r"^/api/credit-notes/[^/]+/attachments/[^/]+/download$", ["GET"], "credit_note", "R"),
    (r"^/api/credit-notes/[^/]+/attachments/[^/]+$", ["DELETE"], "credit_note", "D"),
    (r"^/api/quotes/[^/]+/attachments$", ["POST"], "quote", "U"),
    (r"^/api/quotes/[^/]+/documents$", ["GET"], "quote", "R"),  # PENJUALAN-SERAGAM bundel penawaran (eksplisit; juga tercakup prefix ^/api/quotes)
    (r"^/api/quotes/[^/]+/attachments$", ["GET"], "quote", "R"),
    (r"^/api/quotes/[^/]+/attachments/[^/]+/download$", ["GET"], "quote", "R"),
    (r"^/api/quotes/[^/]+/attachments/[^/]+$", ["DELETE"], "quote", "D"),
    (r"^/api/sales-invoices$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices$", ["POST"], "sales_invoice", "C"),
    (r"^/api/sales-invoices/[^/]+$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/[^/]+$", ["PATCH", "PUT"], "sales_invoice", "U"),
    (r"^/api/sales-invoices/[^/]+$", ["DELETE"], "sales_invoice", "D"),
    (r"^/api/sales-invoices/[^/]+/post$", ["POST"], "sales_invoice", "P"),
    (r"^/api/sales-invoices/[^/]+/void$", ["POST"], "sales_invoice", "V"),
    # BUG-006: tautkan faktur lepas ke pesanan (tautan + hitung ulang qty SO, nol jurnal)
    (r"^/api/sales-invoices/[^/]+/link-order$", ["POST"], "sales_invoice", "U"),
    (r"^/api/sales-invoices/[^/]+/payments$", ["POST"], "receive_payment", "C"),
    (r"^/api/sales-invoices/[^/]+/pdf$", ["GET"], "sales_invoice", "E"),
    (r"^/api/sales-invoices/[^/]+/history$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/[^/]+/activity$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/[^/]+/journals$", ["GET"], "journal", "R"),
    # Bills / Purchase Invoices
    (r"^/api/bills/summary$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills$", ["POST"], "purchase_invoice", "C"),
    (r"^/api/bills/[^/]+$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/deposit-plan$", ["GET"], "purchase_invoice", "R"),  # izin-baca-peta (25 Nov)
    (r"^/api/bills/[^/]+$", ["PATCH", "PUT"], "purchase_invoice", "U"),
    (r"^/api/bills/[^/]+$", ["DELETE"], "purchase_invoice", "D"),
    (r"^/api/bills/[^/]+/post$", ["POST"], "purchase_invoice", "P"),
    (r"^/api/bills/[^/]+/void$", ["POST"], "purchase_invoice", "V"),
    # Receive Payments
    (r"^/api/receive-payments/summary$", ["GET"], "receive_payment", "R"),
    (r"^/api/receive-payments$", ["GET"], "receive_payment", "R"),
    (r"^/api/receive-payments$", ["POST"], "receive_payment", "C"),
    (r"^/api/receive-payments/preview$", ["POST"], "receive_payment", "C"),  # U-P4b-1: pratinjau buat = izin buat
    (r"^/api/receive-payments/[^/]+$", ["GET"], "receive_payment", "R"),
    (r"^/api/receive-payments/[^/]+$", ["PATCH", "PUT"], "receive_payment", "U"),
    (r"^/api/receive-payments/[^/]+$", ["DELETE"], "receive_payment", "D"),
    (r"^/api/receive-payments/[^/]+/post$", ["POST"], "receive_payment", "P"),
    (r"^/api/receive-payments/[^/]+/post/preview$", ["POST"], "receive_payment", "P"),  # U-P4b-2: = izin posting
    (r"^/api/receive-payments/[^/]+/delete/preview$", ["POST"], "receive_payment", "D"),  # U-P4b-2: = izin hapus
    (r"^/api/receive-payments/[^/]+/void$", ["POST"], "receive_payment", "V"),
    (r"^/api/receive-payments/[^/]+/void/preview$", ["POST"], "receive_payment", "V"),  # U3b 4 Okt 2026
    (r"^/api/receive-payments/[^/]+/history$", ["GET"], "receive_payment", "R"),  # U3b (GET tak-terpetakan = tertutup)
    # #53 "Lepas" alokasi (24 Sep 2026, putusan MASTER): menulis jurnal
    # PEMBALIK = setara void -> V. Sebelumnya tanpa pola: default-tertutup
    # (staf 403 PERMISSION_UNMAPPED, OWNER lolos) -> fitur mati untuk staf.
    (r"^/api/receive-payments/[^/]+/allocations/[^/]+/unapply$", ["POST"], "receive_payment", "V"),
    # Bill Payments / Send Payments
    (r"^/api/bill-payments/summary$", ["GET"], "send_payment", "R"),
    (r"^/api/bill-payments$", ["GET"], "send_payment", "R"),
    (r"^/api/bill-payments$", ["POST"], "send_payment", "C"),
    (r"^/api/bill-payments/preview$", ["POST"], "send_payment", "C"),  # PAY-PREVIEW U1 23 Okt 2026 (pratinjau buat = izin buat)
    (r"^/api/bill-payments/[^/]+$", ["GET"], "send_payment", "R"),
    (r"^/api/bill-payments/[^/]+$", ["PATCH", "PUT"], "send_payment", "U"),
    (r"^/api/bill-payments/[^/]+$", ["DELETE"], "send_payment", "D"),
    (r"^/api/bill-payments/[^/]+/post$", ["POST"], "send_payment", "P"),
    (r"^/api/bill-payments/[^/]+/void$", ["POST"], "send_payment", "V"),
    # AS-GP3 24 Okt 2026: pratinjau aksi = huruf penulisnya (void V, posting P, hapus D)
    (r"^/api/bill-payments/[^/]+/void/preview$", ["POST"], "send_payment", "V"),
    (r"^/api/bill-payments/[^/]+/post/preview$", ["POST"], "send_payment", "P"),
    (r"^/api/bill-payments/[^/]+/delete/preview$", ["POST"], "send_payment", "D"),
    (r"^/api/bill-payments/[^/]+/(documents|history)$", ["GET"], "send_payment", "R"),  # kontrak seragam 22 Okt 2026 (bundel + riwayat)
    # Customers
    (r"^/api/customer-categories$", ["GET"], "customer", "R"),  # BUG-338A kategori pelanggan: huruf ikut modul pelanggan
    (r"^/api/customer-categories$", ["POST"], "customer", "C"),
    (r"^/api/customer-categories/[^/]+$", ["PATCH"], "customer", "U"),
    (r"^/api/customer-categories/[^/]+$", ["DELETE"], "customer", "D"),
    (r"^/api/customer-categories/[^/]+/delete/preview$", ["POST"], "customer", "D"),  # pratinjau hapus = huruf SAMA dgn DELETE
    (r"^/api/customers/summary$", ["GET"], "customer", "R"),
    (r"^/api/customers$", ["GET"], "customer", "R"),
    (r"^/api/customers/preview$", ["POST"], "customer", "C"),  # AS-G14 pratinjau buat (huruf SAMA dgn buat)
    # K 9 Nov 2026: pratinjau ikut huruf tulisnya (ubah = PATCH U; hapus = DELETE D; status = /reactivate P -- alias PATCH /status ikut P,
    # tidak melonggarkan aktifkan)
    (r"^/api/customers/[^/]+/edit/preview$", ["POST"], "customer", "U"),
    (r"^/api/customers/[^/]+/delete/preview$", ["POST"], "customer", "D"),
    (r"^/api/customers/[^/]+/status(/preview)?$", ["PATCH", "POST"], "customer", "P"),
    (r"^/api/customers$", ["POST"], "customer", "C"),
    # V428 alamat per baris: ubah alamat = ubah master pelanggan (U), termasuk hapus alamat (bukan hapus pelanggan)
    (r"^/api/customers/bulk/price-list(/preview)?$", ["POST"], "customer", "U"),   # BUG-255 pasang daftar harga massal (pratinjau = huruf SAMA dgn tulis)
    (r"^/api/customers/[^/]+/addresses$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/price-history$", ["GET"], "sales_invoice", "R"),  # BUG-257: riwayat harga jual = baca faktur penjualan
    (r"^/api/customers/[^/]+/addresses$", ["POST"], "customer", "U"),
    (r"^/api/customers/[^/]+/addresses/[^/]+$", ["PATCH", "DELETE"], "customer", "U"),
    (r"^/api/customers/[^/]+/addresses/[^/]+/default$", ["POST"], "customer", "U"),
    (r"^/api/customers/[^/]+$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+$", ["PATCH", "PUT"], "customer", "U"),
    (r"^/api/customers/[^/]+$", ["DELETE"], "customer", "D"),
    # Vendors / Suppliers
    (r"^/api/vendors/summary$", ["GET"], "supplier", "R"),
    (r"^/api/vendors$", ["GET"], "supplier", "R"),
    (r"^/api/vendors$", ["POST"], "supplier", "C"),
    (r"^/api/vendors/preview$", ["POST"], "supplier", "C"),  # K 2a: pratinjau buat (huruf SAMA dgn buat)
    (r"^/api/vendors/[^/]+/edit/preview$", ["POST"], "supplier", "U"),
    (r"^/api/vendors/[^/]+/delete/preview$", ["POST"], "supplier", "D"),
    (r"^/api/bank-accounts/[^/]+/delete/preview$", ["POST"], "kas_bank", "D"),  # rek-r2: pratinjau hapus rekening = izin hapus
    (r"^/api/bank-accounts/[^/]+/mutasi-bank/[^/]+/batalkan-catatan(/preview)?$", ["POST"], "kas_bank", "V"),  # BF-1c2: batal catatan Bank Feed = izin void Kas & Bank
    # BUG-508 draf Uang Masuk/Keluar (flag kasbank_draf_v1; GO MASTER izin 6, 11 Des 2026): salin pola mutasi manual sejenis.
    (r"^/api/bank-accounts/[^/]+/drafts$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-accounts/[^/]+/drafts$", ["POST"], "kas_bank", "C"),          # simpan draf = buat
    (r"^/api/bank-accounts/[^/]+/drafts/[^/]+/post$", ["POST"], "kas_bank", "P"),  # posting draf = izin posting kas_bank
    (r"^/api/bank-accounts/[^/]+/drafts/[^/]+$", ["DELETE"], "kas_bank", "D"),  # buang draf = hapus
    (r"^/api/vendors/[^/]+/status/preview$", ["POST"], "supplier", "U"),  # = PATCH /status
    (r"^/api/vendors/[^/]+/rename\-impact$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+/mutasi$", ["GET"], "supplier", "R"),  # mutasi hutang (buku besar pembantu, 9 Nov 2026)
    (r"^/api/vendors/[^/]+$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+$", ["PATCH", "PUT"], "supplier", "U"),
    (r"^/api/vendors/[^/]+$", ["DELETE"], "supplier", "D"),
    # Items / Products
    # W3/U4 alias item per tenant (Q-009) -- eksplisit di atas /api/items/[^/]+ (tanpa ini
    # PUT jatuh ke item U). PUT = sales_order C: satu-satunya penulis kini form SO;
    # saat Faktur/Tagihan ikut memakai, perluas dengan tes sendiri.
    (r"^/api/items/aliases$", ["GET"], "item", "R"),
    (r"^/api/items/aliases$", ["PUT"], "sales_order", "C"),
    (r"^/api/items/summary$", ["GET"], "item", "R"),
    (r"^/api/items$", ["GET"], "item", "R"),
    (r"^/api/items/preview$", ["POST"], "item", "C"),  # AS-G14 pratinjau buat (huruf SAMA dgn buat)
    (r"^/api/items/form-bawaan$", ["GET"], "item", "R"),  # FORM BARANG CW: bawaan form Tambah Barang (baca)
    (r"^/api/items/impor/templat$", ["GET"], "item", "R"),  # BUG-021 impor barang
    (r"^/api/items/impor/ekspor$", ["GET"], "item", "R"),  # izin-baca-peta (25 Nov): ekspor = baca barang
    (r"^/api/items/impor(/baca|/pratinjau)?$", ["POST"], "item", "C"),  # pratinjau/baca = huruf SAMA dgn tulis
    (r"^/api/items$", ["POST"], "item", "C"),
    # BUG-159 B1 barang matriks/varian: baca = item R; buat/pratinjau/tambah varian = item C (pratinjau = huruf SAMA dgn tulis)
    (r"^/api/matrix-items$", ["GET"], "item", "R"),
    (r"^/api/matrix-items/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/matrix-items/[^/]+/variants$", ["GET"], "item", "R"),  # U-V1 baca varian (modul Barang, sama dgn detail induk)
    (r"^/api/matrix-items/[^/]+/harga(/preview)?$", ["POST"], "item", "U"),  # U-V2 Q3 terapkan harga induk->varian (== PUT /items/{id})
    (r"^/api/matrix-items(/preview)?$", ["POST"], "item", "C"),
    (r"^/api/matrix-items/[^/]+/variants(/preview)?$", ["POST"], "item", "C"),
    (r"^/api/items/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+$", ["PATCH", "PUT"], "item", "U"),
    (r"^/api/items/[^/]+/image$", ["POST", "DELETE"], "item", "U"),  # gambar barang == ubah barang (butir 6)
    (r"^/api/items/[^/]+/image$", ["GET"], "item", "R"),  # BUG-478 baca gambar == baca barang (butir 6)
    (r"^/api/items/[^/]+$", ["DELETE"], "item", "D"),
    (r"^/api/products", ["GET", "POST", "PATCH", "PUT", "DELETE"], "item", "R"),
    # Expenses
    (r"^/api/expenses/summary$", ["GET"], "expense", "R"),
    (r"^/api/expenses$", ["GET"], "expense", "R"),
    (r"^/api/expenses$", ["POST"], "expense", "C"),
    (r"^/api/expenses/[^/]+/salin$", ["POST"], "expense", "C"),  # salinan izin buat biaya
    (r"^/api/expenses/[^/]+$", ["GET"], "expense", "R"),
    (r"^/api/expenses/[^/]+$", ["PATCH", "PUT"], "expense", "U"),
    (r"^/api/expenses/[^/]+$", ["DELETE"], "expense", "D"),
    # --- Sub-jalur beban — DITAMBAHKAN 12 Sep 2026 -------------------
    # Lima modul lain sudah menutup pasangan {id}/post + {id}/void
    # (sales-invoices, bills, receive-payments, bill-payments, payroll).
    # Beban SATU-SATUNYA yang terlewat, sehingga dua endpoint PENULIS
    # JURNAL bisa dipanggil siapa pun yang terautentikasi di tenant --
    # termasuk peran Viewer. Terukur sebelum perbaikan: akun tanpa izin
    # EXPENSE menembus sampai ke handler (404 'Expense not found'),
    # sementara PATCH/DELETE menolak 403 dengan benar.
    (r"^/api/expenses/[^/]+/post$", ["POST"], "expense", "P"),
    (r"^/api/expenses/[^/]+/void$", ["POST"], "expense", "V"),
    (r"^/api/expenses/[^/]+/post/preview$", ["POST"], "expense", "P"),  # Biaya t2: pratinjau = izin tulisnya
    (r"^/api/expenses/[^/]+/void/preview$", ["POST"], "expense", "V"),
    (r"^/api/expenses/[^/]+/delete/preview$", ["POST"], "expense", "D"),  # B7: pratinjau hapus = izin tulisnya
    (r"^/api/expenses/preview$", ["POST"], "expense", "C"),  # B2: pratinjau buat = izin buat
    (r"^/api/expenses/[^/]+/edit/preview$", ["POST"], "expense", "U"),  # B2: pratinjau ubah = izin ubah
    (r"^/api/expenses/[^/]+/attachments$", ["POST"], "expense", "U"),
    # ================================================================
    # Sub-jalur & rute tulis yang TAK PERNAH terjaga — DITAMBAHKAN 12 Sep 2026.
    # Sumber: backend/docs/TEMUAN-sapuan-izin-20260912.md (sapuan dua arah).
    # Huruf aksi diturunkan dari PERILAKU handler (sumber utuh via inspect),
    # bukan dari ejaan jalur -- `preview-journal` terbukti BACA-SAJA meski
    # namanya mengandung "journal".
    # ⚠️ Modul bertanda (baru) belum punya baris role_permissions, jadi ia
    #    GAGAL-TERTUTUP: non-owner ditolak sampai pemilik memberi hibah.
    # ----------------------------------------------------------------
    # pratinjau = BACA (nol INSERT/UPDATE/DELETE; 2 dari 5 mendokumentasikannya)
    (r"^/api/bills/preview-journal$", ["POST"], "purchase_invoice", "R"),
    (r"^/api/bill-payments/preview-journal$", ["POST"], "send_payment", "R"),
    (r"^/api/expenses/preview-journal$", ["POST"], "expense", "R"),
    (r"^/api/sales-invoices/preview-journal$", ["POST"], "sales_invoice", "R"),
    (r"^/api/receive-payments/preview-journal$", ["POST"], "receive_payment", "R"),
    # penulis jurnal terkonfirmasi
    (r"^/api/journals/[^/]+$", ["DELETE"], "journal", "D"),
    # C5 transaksi berulang Kas & Bank (flag gelap kasbank_berulang_v1): salinan izin Uang Masuk/Keluar (kas_bank), butir 6
    (r"^/api/bank-recurring(/[^/]+)?$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-recurring/due$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-recurring$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-recurring/preview$", ["POST"], "kas_bank", "C"),  # B0d: pratinjau buat templat = izin buat (salinan rute buat)
    (r"^/api/bank-recurring/[^/]+/generate$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-recurring/[^/]+/(pause|resume|skip|stop)$", ["POST"], "kas_bank", "U"),
    (r"^/api/bank-recurring/[^/]+$", ["PATCH"], "kas_bank", "U"),
    (r"^/api/bank-recurring/[^/]+$", ["DELETE"], "kas_bank", "D"),
    (r"^/api/expense-recurring(/[^/]+)?$", ["GET"], "expense", "R"),     # B4: salinan izin biaya (butir 6)
    (r"^/api/expense-recurring/due$", ["GET"], "expense", "R"),
    (r"^/api/expense-recurring$", ["POST"], "expense", "C"),
    (r"^/api/expense-recurring/[^/]+/generate$", ["POST"], "expense", "C"),
    (r"^/api/expense-recurring/[^/]+/(pause|resume|skip|stop)$", ["POST"], "expense", "U"),
    (r"^/api/expense-recurring/[^/]+$", ["PATCH"], "expense", "U"),
    (r"^/api/expense-recurring/[^/]+$", ["DELETE"], "expense", "D"),
    # C4 setoran bank / dana belum disetor (flag gelap kasbank_setor_v1): salinan izin Uang Masuk (kas_bank), butir 6
    (r"^/api/bank-deposits(/[^/]+)?$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-deposits/pending$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-deposits$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-deposits/preview$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-deposits/[^/]+/void$", ["POST"], "kas_bank", "V"),
    (r"^/api/bank-transfers/[^/]+/submit-approval$", ["POST"], "kas_bank", "C"),  # C6a: ajukan persetujuan transfer draf; izin = buat transfer (salinan rute sejenis)
    (r"^/api/bank-transfers/[^/]+/post$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-transfers/[^/]+/post/preview$", ["POST"], "kas_bank", "P"),  # B8 pratinjau posting, izin = posting
    (r"^/api/bank-transfers/preview$", ["POST"], "kas_bank", "C"),  # B8 pratinjau buat transfer, izin = buat
    (r"^/api/bank-transfers/[^/]+/void$", ["POST"], "kas_bank", "V"),
    (r"^/api/bank-transactions/[^/]+/void$", ["POST"], "kas_bank", "V"),
    # LAMPIRAN 9 Nov 2026 (pabrik lampiran_induk, V493): unggah = U, baca/unduh = R, lepas = D -- pola lampiran PO/NK
    (r"^/api/bank-transactions/[^/]+/attachments$", ["POST"], "kas_bank", "U"),
    (r"^/api/bank-transactions/[^/]+/attachments/[^/]+$", ["DELETE"], "kas_bank", "D"),
    (r"^/api/bank-transfers/[^/]+/attachments$", ["POST"], "kas_bank", "U"),
    (r"^/api/bank-transfers/[^/]+/attachments$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-transfers/[^/]+/attachments/[^/]+/download$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-transfers/[^/]+/attachments/[^/]+$", ["DELETE"], "kas_bank", "D"),
    (r"^/api/employee-advances/[^/]+/attachments$", ["POST"], "payroll", "U"),
    (r"^/api/employee-advances/[^/]+/attachments$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/[^/]+/attachments/[^/]+/download$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/[^/]+/attachments/[^/]+$", ["DELETE"], "payroll", "D"),
    (r"^/api/payroll/[^/]+/attachments$", ["POST"], "payroll", "U"),
    (r"^/api/payroll/[^/]+/attachments$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+/attachments/[^/]+/download$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+/attachments/[^/]+$", ["DELETE"], "payroll", "D"),
    (r"^/api/payroll-payments/[^/]+/attachments$", ["POST"], "payroll", "U"),
    (r"^/api/payroll-payments/[^/]+/attachments$", ["GET"], "payroll", "R"),
    (r"^/api/payroll-payments/[^/]+/attachments/[^/]+/download$", ["GET"], "payroll", "R"),
    (r"^/api/payroll-payments/[^/]+/attachments/[^/]+$", ["DELETE"], "payroll", "D"),
    (r"^/api/receive-payments/[^/]+/attachments$", ["POST"], "receive_payment", "U"),
    (r"^/api/receive-payments/[^/]+/attachments/[^/]+$", ["DELETE"], "receive_payment", "D"),
    (r"^/api/bill-payments/[^/]+/attachments$", ["POST"], "send_payment", "U"),
    (r"^/api/bill-payments/[^/]+/attachments/[^/]+$", ["DELETE"], "send_payment", "D"),
    # Kas&Bank standar SO (9 Nov 2026): pratinjau batal = izin batal (V); baca daftar/detail/riwayat/dokumen = R
    (r"^/api/bank-transactions/[^/]+/void/preview$", ["POST"], "kas_bank", "V"),
    (r"^/api/bank-transfers/[^/]+/void/preview$", ["POST"], "kas_bank", "V"),
    (r"^/api/bank-transactions", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-transfers/[^/]+/(history|documents)$", ["GET"], "kas_bank", "R"),
    (r"^/api/sales-receipts/[^/]+/void$", ["POST"], "receive_payment", "V"),
    (r"^/api/customers/[^/]+/opening-balance/reverse$", ["POST"], "customer", "V"),
    (r"^/api/payroll-payments$", ["POST"], "payroll", "C"),
    (r"^/api/payroll-payments/[^/]+/post$", ["POST"], "payroll", "P"),
    (r"^/api/payroll-payments/[^/]+/void$", ["POST"], "payroll", "V"),
    (r"^/api/production/month-end-reconcile$", ["POST"], "journal", "P"),
    (r"^/api/production/month-end-reconcile/[^/]+/void$", ["POST"], "journal", "V"),
    (r"^/api/fixed-assets/post-depreciation$", ["POST"], "fixed_asset", "P"),  # (baru)
    # menulis lewat DELEGASI ke service (tulis=0 di handler, tapi bukan baca)
    (r"^/api/bills/[^/]+/payments$", ["POST"], "send_payment", "C"),
    (r"^/api/bills/[^/]+/payments/preview$", ["POST"], "send_payment", "C"),  # PAY-PREVIEW U1
    (r"^/api/sales-invoices/[^/]+/fulfill$", ["POST"], "sales_invoice", "P"),
    (r"^/api/sales-invoices/[^/]+/fulfill/preview$", ["POST"], "sales_invoice", "P"),  # BUG-430: salinan izin /fulfill (butir 6)
    # Rute CW (26 Sep+): PRATINJAU = izin yang SAMA dengan tulisnya (1 Okt 2026, insiden ADMIN grapgrap
    # 403 PERMISSION_UNMAPPED di halaman Pembayaran). Dijaga test_izin_rute_pratinjau: tiap .../preview
    # harus terpetakan = izin rute tulisnya. Pola ber-$ dan DI ATAS prefiks ^/api/sales-orders (= C).
    (r"^/api/sales-invoices/[^/]+/receive-payment/preview$", ["POST"], "receive_payment", "C"),
    (r"^/api/sales-invoices/[^/]+/void/preview$", ["POST"], "sales_invoice", "V"),
    (r"^/api/sales-invoices/[^/]+/post/preview$", ["POST"], "sales_invoice", "P"),  # U-SI-TERBIT B1: huruf == POST /post
    (r"^/api/sales-invoices/[^/]+/recognize-non-stock-revenue$", ["POST"], "sales_invoice", "P"),
    (r"^/api/sales-orders/[^/]+/receive-payment/preview$", ["POST"], "receive_payment", "C"),
    # Kirim barang SO menulis lewat _execute_fulfillment faktur = izin /sales-invoices/{id}/fulfill.
    (r"^/api/sales-orders/[^/]+/fulfill$", ["POST"], "sales_invoice", "P"),
    (r"^/api/sales-orders/[^/]+/fulfill/preview$", ["POST"], "sales_invoice", "P"),
    # R1 irisan 1 (12 Okt 2026): Surat Jalan dari SO tanpa faktur + void mandiri (modul sama dgn kirim lewat faktur)
    (r"^/api/sales-orders/[^/]+/delivery-notes(/preview)?$", ["POST"], "sales_invoice", "P"),
    (r"^/api/deliveries/[^/]+/void(/preview)?$", ["POST"], "sales_invoice", "V"),
    (r"^/api/delivery-notes/pending-invoice$", ["GET"], "sales_invoice", "R"),
    # Ubah SO terkonfirmasi (4 Okt 2026): pratinjau = izin PATCH /sales-orders/{id} (sales_order U), bukan prefiks POST = C.
    (r"^/api/sales-orders/[^/]+/edit/preview$", ["POST"], "sales_order", "U"),
    # Fase lokasi pesanan (7 Okt 2026): ubah/hapus + pratinjau = izin ubah pesanan (U), bukan prefiks POST = C.
    (r"^/api/sales-orders/[^/]+/fase-lokasi(/preview)?$", ["POST"], "sales_order", "U"),
    # Terbitkan SPK / kode order (12 Okt 2026) = ubah pesanan, bukan buat (prefiks ^/api/sales-orders POST = C)
    (r"^/api/sales-orders/[^/]+/kode-order(/preview)?$", ["POST"], "sales_order", "U"),
    (r"^/api/employee-advances/preview$", ["POST"], "payroll", "C"),
    (r"^/api/employee-advances/[^/]+/void/preview$", ["POST"], "payroll", "V"),
    # P3 SO-dokumen (1 Okt 2026): render dokumen = izin BACA modul dokumennya (sama dengan rute /pdf lama). DI ATAS
    # READ_DEFAULT_OPEN_ALLOWLIST ^/api/documents (multi-doctype) -- tanpa pola ini render terbuka bagi semua anggota.
    # Kwitansi uang muka: handler menambah customer_deposit R (satu rute, dua sumber kwitansi).
    (r"^/api/documents/rekap/[^/]+/(html|pdf)$", ["GET"], "sales_order", "R"),
    (r"^/api/documents/quotation/[^/]+/(html|pdf)$", ["GET"], "quote", "R"),
    (r"^/api/documents/proforma/[^/]+/(html|pdf)$", ["GET"], "proforma", "R"),
    (r"^/api/documents/receipt/[^/]+/(html|pdf)$", ["GET"], "receive_payment", "R"),
    (r"^/api/documents/delivery/[^/]+/(html|pdf)$", ["GET"], "sales_invoice", "R"),
    (r"^/api/documents/credit_note/[^/]+/(html|pdf)$", ["GET"], "credit_note", "R"),
    (r"^/api/documents/invoice/[^/]+/(html|pdf)$", ["GET"], "sales_invoice", "R"),
    (r"^/api/documents/purchase_order/[^/]+/(html|pdf)$", ["GET"], "purchase_order", "R"),
    (r"^/api/documents/bill/[^/]+/(html|pdf)$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/documents/payment_out/[^/]+/(html|pdf)$", ["GET"], "send_payment", "R"),
    (r"^/api/documents/debit_note/[^/]+/(html|pdf)$", ["GET"], "debit_note", "R"),
    (r"^/api/documents/vendor_deposit/[^/]+/(html|pdf)$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/documents/goods_receipt/[^/]+/(html|pdf)$", ["GET"], "purchase_order", "R"),  # izin GRN = modul purchase_order (sama bundel GRN)
    (r"^/api/documents/receipts/pdf$", ["GET"], "receive_payment", "R"),
    (r"^/api/sales-orders/[^/]+/documents$", ["GET"], "sales_order", "R"),
    (r"^/api/sales-invoices/[^/]+/documents$", ["GET"], "sales_invoice", "R"),  # S1-U2 bundel faktur
    (r"^/api/receive-payments/[^/]+/documents$", ["GET"], "receive_payment", "R"),  # PENJUALAN-SERAGAM bundel penerimaan
    (r"^/api/deliveries/[^/]+/documents$", ["GET"], "sales_invoice", "R"),  # PENJUALAN-SERAGAM bundel Surat Jalan (izin = modul deliveries lain)
    (r"^/api/customer-deposits/[^/]+/documents$", ["GET"], "customer_deposit", "R"),  # S2-UM b bundel uang muka
    (r"^/api/credit-notes/[^/]+/documents$", ["GET"], "credit_note", "R"),  # S2-NK b bundel nota kredit
    # P5 tautan publik: membagikan = EKSPOR dokumen itu (E), daftar tautan = baca (R). Kwitansi uang muka: + E
    # customer_deposit di handler.
    (r"^/api/documents/rekap/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "sales_order", "E"),
    (r"^/api/documents/quotation/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "quote", "E"),
    (r"^/api/documents/proforma/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "proforma", "E"),
    (r"^/api/documents/receipt/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "receive_payment", "E"),
    (r"^/api/documents/(delivery|invoice)/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "sales_invoice", "E"),
    (r"^/api/documents/credit_note/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "credit_note", "E"),
    (r"^/api/documents/rekap/[^/]+/shares$", ["GET"], "sales_order", "R"),
    (r"^/api/documents/quotation/[^/]+/shares$", ["GET"], "quote", "R"),
    (r"^/api/documents/proforma/[^/]+/shares$", ["GET"], "proforma", "R"),
    (r"^/api/documents/receipt/[^/]+/shares$", ["GET"], "receive_payment", "R"),
    (r"^/api/documents/(delivery|invoice)/[^/]+/shares$", ["GET"], "sales_invoice", "R"),
    (r"^/api/documents/credit_note/[^/]+/shares$", ["GET"], "credit_note", "R"),
    # L7 Pembelian (31 Okt): eksplisit DI ATAS pola penampung sales_order (tanpanya share PO dijaga izin Penjualan)
    (r"^/api/documents/purchase_order/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "purchase_order", "E"),
    (r"^/api/documents/bill/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "purchase_invoice", "E"),
    (r"^/api/documents/purchase_order/[^/]+/shares$", ["GET"], "purchase_order", "R"),
    (r"^/api/documents/bill/[^/]+/shares$", ["GET"], "purchase_invoice", "R"),
    # L7 lanjutan (1 Nov): GRN/PK/UMP/ND -- modul == PDF tunggal jenis itu; GET /shares eksplisit (READ /api/documents terbuka tanpa pola)
    (r"^/api/documents/goods_receipt/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "purchase_order", "E"),
    (r"^/api/documents/payment_out/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "send_payment", "E"),
    (r"^/api/documents/vendor_deposit/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "vendor_deposit", "E"),
    (r"^/api/documents/debit_note/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "debit_note", "E"),
    (r"^/api/documents/goods_receipt/[^/]+/shares$", ["GET"], "purchase_order", "R"),
    (r"^/api/documents/payment_out/[^/]+/shares$", ["GET"], "send_payment", "R"),
    (r"^/api/documents/vendor_deposit/[^/]+/shares$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/documents/debit_note/[^/]+/shares$", ["GET"], "debit_note", "R"),
    # Jenis tak dikenal: handler menolak 404 SEBELUM menulis apa pun; pola penampung ini hanya supaya rute tulis tak
    # pernah jatuh ke default-tertutup tanpa pola (penjaga test_pagar_rute_izin). Jenis sah dipetakan di atas.
    (r"^/api/documents/[^/]+/[^/]+/(share|share/preview|shares/[^/]+/revoke)$", ["POST"], "sales_order", "E"),
    # Rute lama yang DIPANGGIL FE tapi tak terpetakan (1 Okt 2026, putusan pemilik LANGSUNG di sesi BACKEND:
    # "buka akses admin untuk semua modul kecuali infrastruktur") -> izin modul yang sama dengan tulis padanannya.
    (r"^/api/transactions/purchase$", ["POST"], "bill", "C"),
    (r"^/api/transactions/sales$", ["POST"], "sales_invoice", "C"),
    (r"^/api/inventory/products$", ["POST"], "product", "C"),
    (r"^/api/inventory/stok\-baris$", ["POST"], "item", "R"),  # B1 BUG-049/075: POST baca-saja (badan daftar barang)
    (r"^/api/inventory/products/[^/]+/adjust$", ["POST"], "stock_adjust", "C"),
    (r"^/api/inventory/stok\-minimum/[^/]+$", ["PUT"], "item", "U"),  # MN-1 minimum per gudang = ubah master barang
    (r"^/api/inventory/stok\-minimum/[^/]+/preview$", ["POST"], "item", "U"),  # MN-1 pratinjau = izin sama dgn PUT
    (r"^/api/members/add-points$", ["POST"], "customer", "U"),
    (r"^/api/payment-requests/[^/]+/mark-paid$", ["POST"], "payment_request", "P"),
    (r"^/api/payment-requests/[^/]+/cancel$", ["POST"], "payment_request", "U"),
    # menulis data, tanpa jurnal
    (r"^/api/fiscal-years/[^/]+/close$", ["POST"], "period", "P"),
    (r"^/api/purchase-orders/[^/]+/close$", ["POST"], "purchase_order", "U"),
    (r"^/api/approval-requests/[^/]+/approve$", ["POST"], "approval_inbox", "A"),
    # Audit izin usul D (25 Sep 2026): TOLAK = izin yang sama dengan SETUJU. Dulu tanpa
    # pola -> default-tertutup: approver staf bisa menyetujui tapi TAK bisa menolak.
    # Handler tetap memeriksa bahwa pemanggil approver level ini.
    (r"^/api/approval-requests/[^/]+/reject$", ["POST"], "approval_inbox", "A"),
    (r"^/api/expense-claims/[^/]+/approve$", ["POST"], "expense", "A"),
    (r"^/api/budgets/[^/]+/approve$", ["POST"], "budget", "A"),  # (baru)
    (r"^/api/budgets/[^/]+/close$", ["POST"], "budget", "U"),  # (baru)
    (r"^/api/intercompany/reconcile$", ["POST"], "intercompany", "U"),  # (baru)
    (r"^/api/branches/transfers/[^/]+/settle$", ["POST"], "warehouse", "U"),
    (r"^/api/tables/sessions/[^/]+/close$", ["POST"], "tables", "U"),  # (baru)
    # ⚠️ BELUM DIPASTIKAN: 0 tulis, 0 delegasi terdeteksi dari 72 baris sumber.
    #    Diberi R (paling tak membatasi). Kalau ternyata ia menulis, naikkan.
    (r"^/api/bank-reconciliation/sessions/[^/]+/agentic-reconcile$", ["POST"], "kas_bank", "R"),
    # ================================================================
    # Payroll
    (r"^/api/payroll/summary$", ["GET"], "payroll", "R"),
    (r"^/api/payroll$", ["GET"], "payroll", "R"),
    (r"^/api/payroll$", ["POST"], "payroll", "C"),
    (r"^/api/payroll/[^/]+/salin$", ["POST"], "payroll", "C"),  # salinan izin buat run
    (r"^/api/payroll/[^/]+$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+$", ["PATCH", "PUT"], "payroll", "U"),
    (r"^/api/payroll/[^/]+$", ["DELETE"], "payroll", "D"),
    (r"^/api/payroll/[^/]+/submit$", ["POST"], "payroll", "U"),
    (r"^/api/payroll/[^/]+/approve$", ["POST"], "payroll", "A"),
    (r"^/api/payroll/[^/]+/reject$", ["POST"], "payroll", "A"),
    (r"^/api/payroll/[^/]+/post$", ["POST"], "payroll", "P"),
    (r"^/api/payroll/[^/]+/post/preview$", ["POST"], "payroll", "P"),  # salinan izin /post
    (r"^/api/payroll/[^/]+/void$", ["POST"], "payroll", "V"),
    (r"^/api/payroll/[^/]+/journal-entries$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+/allocations$", ["GET"], "payroll", "R"),
    # Reports: ekspor (E) WAJIB di atas baca (R) -- pencocokan = aturan PERTAMA (putusan pemilik LANGSUNG 6 Des, opsi A;
    # V531 memberi E ke 7 preset yang dulu R saja, jadi akses tak berubah saat aturan ini aktif)
    (r"^/api/reports/.*/export$", ["GET", "POST"], "reports", "E"),
    (r"^/api/reports", ["GET"], "reports", "R"),
    # Journals
    (r"^/api/journals$", ["GET"], "journal", "R"),
    (r"^/api/journals/export$", ["GET"], "journal", "R"),  # ekspor jurnal: salinan persis GET /api/journals (butir 6, GO MASTER 2 Des)
    (r"^/api/journals$", ["POST"], "journal", "C"),
    # Reklas persediaan->HPP: handler OWNER-only EKSPLISIT (journals.py
    # reclassify_bill_inventory_endpoint). Pola ini hanya lapis pertama
    # (menulis jurnal = C); staf ber-izin journal C tetap ditolak handler.
    (r"^/api/journals/reclassify-bill-inventory$", ["POST"], "journal", "C"),
    (r"^/api/journals/reclassify-bill-cogs-class$", ["POST"], "journal", "C"),  # RECLASS-COGS-CLASS 30 Okt 2026 (+ OWNER di handler)
    (r"^/api/journals/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/journals/[^/]+$", ["PUT"], "journal", "C"),                    # ubah DRAF (BUG-526, GO pemilik): salinan persis POST /api/journals
    (r"^/api/journals/[^/]+/(history|documents)$", ["GET"], "journal", "R"),  # salinan GET /api/journals/{id} (butir 6)
    (r"^/api/journals/[^/]+/post$", ["POST"], "journal", "P"),
    (r"^/api/journals/[^/]+/reverse$", ["POST"], "journal", "V"),
    # =========================================================================
    # Customer & Vendor Deposits (Uang Muka) — B1 security fix.
    # These routes were UNMAPPED = unguarded: an unmapped route falls through the
    # middleware (fail-open), so ANY authenticated user could apply/refund/void a
    # deposit. Mapping them moves deposits onto the policy-engine (fail-closed).
    #
    # ACTION-CHOICE RATIONALE — do NOT "simplify" these; each is deliberate:
    #   refund -> V (NOT C/P): a refund is a NEW cash-OUT transaction. It is gated
    #       at the void tier ON PURPOSE — paying money out must require more
    #       privilege than receiving it. Downgrading refund to C or P silently
    #       weakens the cash-out gate.
    #   apply  -> P: applying a deposit POSTS a DEPOSIT_APPLICATION journal, so it
    #       is a posting action (same tier as posting an invoice/payment).
    #   post   -> P: draft -> posted is also a posting action.
    #   void / reverse-application -> V ; create (terima) -> C ; read -> R ;
    #   update draft -> U ; delete draft -> D.
    #   A (approve) is intentionally NOT used: the deposit lifecycle has no
    #   /approve endpoint (verified — customer: post/apply/refund/void/reverse;
    #   vendor: post/apply/refund/void).
    #
    # CONSEQUENCE: OWNER keeps access (unconditional policy-engine bypass); ALL
    # non-owner roles (incl. admin/accountant business roles) are DENIED until
    # CUSTOMER_DEPOSIT / VENDOR_DEPOSIT grants are seeded (Tim & Akses UI = follow-up).
    # This is the intended security posture, not a regression.
    (r"^/api/customer-deposits$", ["POST"], "customer_deposit", "C"),
    (r"^/api/customer-deposits/preview$", ["POST"], "customer_deposit", "C"),  # DP-PRATINJAU (huruf SAMA dgn POST buat)
    (r"^/api/customer-deposits$", ["GET"], "customer_deposit", "R"),
    (r"^/api/sales-invoices/[^/]+/deposit-plan$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales-invoices/[^/]+/delete-impact$", ["GET"], "sales_invoice", "R"),
    # Pengingat anomali (G.17): gerbang rute = baca faktur; tiap pemeriksaan disaring lagi
    # per modul di handler (SO -> sales_order, uang muka -> customer_deposit).
    (r"^/api/anomalies$", ["GET"], "sales_invoice", "R"),
    (r"^/api/customer-deposits/summary$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/customer/[^/]+$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/[^/]+/pdf$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/[^/]+/post$", ["POST"], "customer_deposit", "P"),
    (r"^/api/customer-deposits/[^/]+/apply$", ["POST"], "customer_deposit", "P"),
    (r"^/api/customer-deposits/[^/]+/applications/[^/]+/reverse$", ["POST"], "customer_deposit", "V"),
    (r"^/api/customer-deposits/[^/]+/applications/[^/]+/reverse/preview$", ["POST"], "customer_deposit", "V"),
    (r"^/api/customer-deposits/[^/]+/refund$", ["POST"], "customer_deposit", "V"),
    (r"^/api/customer-deposits/[^/]+/void$", ["POST"], "customer_deposit", "V"),
    # U3a (4 Okt 2026): pratinjau = izin rute tulisnya; riwayat = baca (GET tak-terpetakan = tertutup)
    (r"^/api/customer-deposits/[^/]+/apply/preview$", ["POST"], "customer_deposit", "P"),
    (r"^/api/customer-deposits/[^/]+/refund/preview$", ["POST"], "customer_deposit", "V"),
    (r"^/api/customer-deposits/[^/]+/void/preview$", ["POST"], "customer_deposit", "V"),
    (r"^/api/customer-deposits/[^/]+/edit/preview$", ["POST"], "customer_deposit", "U"),  # AS-G10 pratinjau ubah (huruf SAMA dgn PATCH)
    # P1 (11 Okt 2026): pindah uang muka ke proforma lain = atribusi seperti terapkan -> izin P (aksi + pratinjau)
    (r"^/api/customer-deposits/[^/]+/move-proforma$", ["POST"], "customer_deposit", "P"),
    (r"^/api/customer-deposits/[^/]+/move-proforma/preview$", ["POST"], "customer_deposit", "P"),
    (r"^/api/customer-deposits/[^/]+/history$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/[^/]+$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer-deposits/[^/]+$", ["PATCH", "PUT"], "customer_deposit", "U"),
    (r"^/api/customer-deposits/[^/]+$", ["DELETE"], "customer_deposit", "D"),
    (r"^/api/vendor-deposits$", ["POST"], "vendor_deposit", "C"),
    (r"^/api/vendor-deposits$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/summary$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+/documents$", ["GET"], "vendor_deposit", "R"),  # P-U3 bundel (eksplisit)
    (r"^/api/vendor-deposits/by-vendor/[^/]+$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/available/[^/]+$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+/post$", ["POST"], "vendor_deposit", "P"),
    (r"^/api/vendor-deposits/[^/]+/apply$", ["POST"], "vendor_deposit", "P"),
    (r"^/api/vendor-deposits/[^/]+/refund$", ["POST"], "vendor_deposit", "V"),
    (r"^/api/vendor-deposits/[^/]+/void$", ["POST"], "vendor_deposit", "V"),
    (r"^/api/vendor-deposits/[^/]+/applications/[^/]+/unapply$", ["POST"], "vendor_deposit", "V"),  # P-U3b lepas penerapan (setara void)
    # CW penuh UM Pembelian (22 Okt 2026): pratinjau = izin rute TULISNYA; riwayat & calon faktur = baca
    (r"^/api/vendor-deposits/preview$", ["POST"], "vendor_deposit", "C"),
    (r"^/api/vendor-deposits/[^/]+/post/preview$", ["POST"], "vendor_deposit", "P"),
    (r"^/api/vendor-deposits/[^/]+/apply/preview$", ["POST"], "vendor_deposit", "P"),
    (r"^/api/vendor-deposits/[^/]+/applications/[^/]+/unapply/preview$", ["POST"], "vendor_deposit", "V"),
    (r"^/api/vendor-deposits/[^/]+/refund/preview$", ["POST"], "vendor_deposit", "V"),
    (r"^/api/vendor-deposits/[^/]+/void/preview$", ["POST"], "vendor_deposit", "V"),
    (r"^/api/vendor-deposits/[^/]+/delete/preview$", ["POST"], "vendor_deposit", "D"),
    (r"^/api/vendor-deposits/[^/]+/edit/preview$", ["POST"], "vendor_deposit", "U"),  # AS-GP4 pratinjau ubah (huruf SAMA dgn PATCH)
    (r"^/api/vendor-deposits/[^/]+/history$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+/applicable-bills$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+$", ["GET"], "vendor_deposit", "R"),
    (r"^/api/vendor-deposits/[^/]+$", ["PATCH", "PUT"], "vendor_deposit", "U"),
    (r"^/api/vendor-deposits/[^/]+$", ["DELETE"], "vendor_deposit", "D"),
    # Chart of Accounts
    (r"^/api/accounts$", ["GET"], "chart_of_accounts", "R"),
    (r"^/api/accounts$", ["POST"], "chart_of_accounts", "C"),
    (r"^/api/accounts/[^/]+$", ["GET"], "chart_of_accounts", "R"),
    (r"^/api/accounts/[^/]+$", ["PATCH", "PUT"], "chart_of_accounts", "U"),
    (r"^/api/accounts/[^/]+$", ["DELETE"], "chart_of_accounts", "D"),
    # Bank Accounts (Kas & Bank)
    (r"^/api/bank-accounts", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-accounts", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-accounts/[^/]+", ["GET"], "kas_bank", "R"),
    (r"^/api/bank-accounts/[^/]+", ["PATCH", "PUT"], "kas_bank", "U"),
    (r"^/api/bank-accounts/[^/]+", ["DELETE"], "kas_bank", "D"),
    # Team Management
    (r"^/api/team-members$", ["GET"], "team_management", "R"),
    # DIPERBAIKI 12 Sep: tak ada POST /api/team-members. Rute nyatanya
    # /invite -- pintu masuk SETIAP anggota berikutnya, jadi celah di sini
    # mengalikan celah lainnya.
    (r"^/api/team-members/invite$", ["POST"], "team_management", "C"),
    (r"^/api/team-members/invitations/[^/]+/resend$", ["POST"], "team_management", "C"),
    (r"^/api/team-members/[^/]+$", ["GET"], "team_management", "R"),
    (r"^/api/team-members/[^/]+$", ["PATCH", "PUT"], "team_management", "U"),
    (r"^/api/team-members/[^/]+$", ["DELETE"], "team_management", "D"),
    # Payment Requests
    (r"^/api/payment-requests$", ["GET"], "payment_request", "R"),
    (r"^/api/payment-requests$", ["POST"], "payment_request", "C"),
    (r"^/api/payment-requests/[^/]+$", ["GET"], "payment_request", "R"),
    (r"^/api/payment-requests/[^/]+$", ["PATCH", "PUT"], "payment_request", "U"),
    (r"^/api/payment-requests/[^/]+$", ["DELETE"], "payment_request", "D"),
    (r"^/api/payment-requests/[^/]+/approve$", ["POST"], "payment_request", "A"),
    (r"^/api/payment-requests/[^/]+/reject$", ["POST"], "payment_request", "A"),
    # Approval Inbox
    # Employees
    (r"^/api/employees$", ["GET"], "employee", "R"),
    (r"^/api/employees$", ["POST"], "employee", "C"),
    (r"^/api/employees/impor(/baca|/pratinjau)?$", ["POST"], "employee", "C"),  # impor = salinan izin buat karyawan
    (r"^/api/employees/impor/templat$", ["GET"], "employee", "R"),
    (r"^/api/employees/[^/]+$", ["GET"], "employee", "R"),
    (r"^/api/employees/[^/]+$", ["PATCH", "PUT"], "employee", "U"),
    (r"^/api/employees/[^/]+$", ["DELETE"], "employee", "D"),
    # Salary Components
    (r"^/api/salary-components", ["GET"], "salary_component", "R"),
    (r"^/api/salary-components", ["POST"], "salary_component", "C"),
    (r"^/api/salary-components/[^/]+", ["PATCH", "PUT"], "salary_component", "U"),
    (r"^/api/salary-components/[^/]+", ["DELETE"], "salary_component", "D"),
    # BPJS
    # DIPERBAIKI 12 Sep: rute nyata /api/payroll-config/bpjs, bukan /api/bpjs.
    (r"^/api/payroll-config/bpjs$", ["GET"], "bpjs", "R"),
    (r"^/api/payroll-config/bpjs$", ["POST", "PATCH", "PUT"], "bpjs", "U"),
    # Pay Groups
    (r"^/api/pay-groups", ["GET"], "pay_group", "R"),
    (r"^/api/pay-groups", ["POST"], "pay_group", "C"),
    (r"^/api/pay-groups/[^/]+", ["PATCH", "PUT"], "pay_group", "U"),
    (r"^/api/pay-groups/[^/]+", ["DELETE"], "pay_group", "D"),
    # Quotes
    (r"^/api/quotes", ["GET"], "quote", "R"),
    (r"^/api/quotes", ["POST"], "quote", "C"),
    (r"^/api/quotes/[^/]+", ["GET"], "quote", "R"),
    (r"^/api/quotes/[^/]+", ["PATCH", "PUT"], "quote", "U"),
    (r"^/api/quotes/[^/]+", ["DELETE"], "quote", "D"),
    # Sales Orders
    (r"^/api/sales-orders", ["GET"], "sales_order", "R"),
    (r"^/api/sales-orders", ["POST"], "sales_order", "C"),
    (r"^/api/sales-orders/[^/]+", ["GET"], "sales_order", "R"),
    (r"^/api/sales-orders/[^/]+", ["PATCH", "PUT"], "sales_order", "U"),
    (r"^/api/sales-orders/[^/]+", ["DELETE"], "sales_order", "D"),
    # Credit Notes. U5-E (4 Okt 2026, pemilik LANGSUNG memilih "Pola standar"): aksi bertingkat PER LANGKAH (dulu semua
    # POST jatuh ke prefiks = C, jadi STORE_STAFF/SALES yang hanya punya C bisa menerbitkan/membatalkan NK). Pratinjau =
    # izin tulisnya (aturan pratinjau CW). Buat draf (POST /api/credit-notes, /preview) + create-tax-invoice tetap C
    # lewat prefiks di bawah. Pola SPESIFIK harus DI ATAS prefiks umum (urutan pertama-cocok).
    (r"^/api/credit-notes/[^/]+/(post|post/preview|refund|refund/preview)$", ["POST"], "credit_note", "P"),
    (r"^/api/credit-notes/[^/]+/(void|void/preview|unapply|unapply/preview)$", ["POST"], "credit_note", "V"),
    (r"^/api/credit-notes/[^/]+/(apply|apply/preview)$", ["POST"], "credit_note", "A"),
    (r"^/api/credit-notes", ["GET"], "credit_note", "R"),
    (r"^/api/credit-notes", ["POST"], "credit_note", "C"),
    (r"^/api/credit-notes/[^/]+", ["GET"], "credit_note", "R"),
    (r"^/api/credit-notes/[^/]+", ["PATCH", "PUT"], "credit_note", "U"),
    (r"^/api/credit-notes/[^/]+", ["DELETE"], "credit_note", "D"),
    # Vendor Credits / Debit Notes
    # U3a (22 Okt 2026): aksi nota debit = pola standar U5-E Nota Kredit (dulu SEMUA POST sub-rute jatuh ke 'C')
    # U3d (23 Okt 2026): pratinjau aksi nota debit = izin aksinya (kembar /credit-notes/{id}/*/preview); WAJIB sebelum pola POST umum
    (r"^/api/vendor-credits/[^/]+/(post|receive-refund)/preview$", ["POST"], "debit_note", "P"),
    (r"^/api/vendor-credits/[^/]+/(void|unapply)/preview$", ["POST"], "debit_note", "V"),
    (r"^/api/vendor-credits/[^/]+/apply/preview$", ["POST"], "debit_note", "A"),
    (r"^/api/vendor-credits/[^/]+/(post|receive-refund)$", ["POST"], "debit_note", "P"),
    (r"^/api/vendor-credits/[^/]+/(void|unapply)$", ["POST"], "debit_note", "V"),
    (r"^/api/vendor-credits/[^/]+/apply$", ["POST"], "debit_note", "A"),
    (r"^/api/vendor-credits", ["GET"], "debit_note", "R"),
    (r"^/api/vendor-credits", ["POST"], "debit_note", "C"),
    (r"^/api/vendor-credits/[^/]+", ["GET"], "debit_note", "R"),
    (r"^/api/vendor-credits/[^/]+", ["PATCH", "PUT"], "debit_note", "U"),
    (r"^/api/vendor-credits/[^/]+", ["DELETE"], "debit_note", "D"),
    # Units
    (r"^/api/units/[^/]+/edit/preview$", ["POST"], "unit", "U"),  # Satuan G3: pratinjau ubah = izin PATCH
    (r"^/api/units/[^/]+/status(/preview)?$", ["POST"], "unit", "D"),
    (r"^/api/units/[^/]+/merge(/preview)?$", ["POST"], "unit", "U"),  # Satuan G3-b: gabung (+ pratinjau) = izin ubah (menulis ulang teks master)  # Satuan G3: nonaktifkan (+ pratinjau) = izin DELETE lama (hapus lunak)
    (r"^/api/units", ["GET"], "unit", "R"),
    (r"^/api/units", ["POST"], "unit", "C"),
    (r"^/api/units/[^/]+", ["PATCH", "PUT"], "unit", "U"),
    (r"^/api/units/[^/]+", ["DELETE"], "unit", "D"),
    # Stock Adjustments
    # BUG-199 (putusan pemilik 13 Nov 2026, kontrak persediaan 9 Nov): izin Penyesuaian Stok PER AKSI di modul STOCK_ADJUST (dulu posting/void = C,
    # ubah/hapus = modul PRODUCT U/D): posting(+pratinjau) P, void(+pratinjau) V, ubah(+pratinjau) U, hapus(+pratinjau) D; buat/baca tetap C/R.
    # Pratinjau = huruf tulisnya (test_izin_rute_pratinjau). WAJIB di atas pola POST generik ^/api/stock-adjustments (C).
    (r"^/api/stock-adjustments/[^/]+/(post|post/preview)$", ["POST"], "stock_adjust", "P"),
    (r"^/api/stock-adjustments/[^/]+/(void|void/preview)$", ["POST"], "stock_adjust", "V"),
    (r"^/api/stock-adjustments/[^/]+/edit/preview$", ["POST"], "stock_adjust", "U"),
    (r"^/api/stock-adjustments/[^/]+/delete/preview$", ["POST"], "stock_adjust", "D"),
    (r"^/api/stock-adjustments", ["GET"], "stock_adjust", "R"),
    (r"^/api/stock-adjustments", ["POST"], "stock_adjust", "C"),
    (r"^/api/stock-adjustments/[^/]+", ["GET"], "stock_adjust", "R"),
    # Stok Opname (V509): izin modul STOCK_ADJUST. Posting(+pratinjau) P, void(+pratinjau) V, mulai/batal/isi hitung/ubah U, hapus D; buat C, baca R. Pola khusus DI ATAS yang generik.
    (r"^/api/stock-opnames/[^/]+/(post|post/preview)$", ["POST"], "stock_adjust", "P"),
    (r"^/api/stock-opnames/[^/]+/(void|void/preview)$", ["POST"], "stock_adjust", "V"),
    (r"^/api/stock-opnames/[^/]+/(mulai|mulai/preview|batal|batal/preview)$", ["POST"], "stock_adjust", "U"),
    (r"^/api/stock-opnames/[^/]+/baris$", ["PUT"], "stock_adjust", "U"),
    (r"^/api/stock-opnames/[^/]+$", ["DELETE"], "stock_adjust", "D"),
    (r"^/api/stock-opnames", ["GET"], "stock_adjust", "R"),
    (r"^/api/stock-opnames", ["POST"], "stock_adjust", "C"),
    # Warehouses
    (r"^/api/warehouses/preview$", ["POST"], "warehouse", "C"),  # G3: pratinjau BUAT
    (r"^/api/warehouses/[^/]+/(edit|status)/preview$", ["POST"], "warehouse", "U"),  # G3: pratinjau ubah/status
    (r"^/api/warehouses/[^/]+/set-default/preview$", ["POST"], "warehouse", "C"),  # G3: pratinjau utama = izin penulisnya (POST /set-default jatuh ke POST /warehouses = C; penjaga test_izin_rute_pratinjau)
    (r"^/api/warehouses/[^/]+/status$", ["POST"], "warehouse", "U"),  # G3: penulis aktif/nonaktif
    (r"^/api/warehouses/[^/]+/delete(/preview)?$", ["POST"], "warehouse", "D"),  # G-hapus: hapus permanen + pratinjau = izin SAMA dgn DELETE
    (r"^/api/warehouses", ["GET"], "warehouse", "R"),
    (r"^/api/warehouses", ["POST"], "warehouse", "C"),
    (r"^/api/warehouses/[^/]+", ["PATCH", "PUT"], "warehouse", "U"),
    (r"^/api/warehouses/[^/]+", ["DELETE"], "warehouse", "D"),
    # Manufacturing
    (r"^/api/bom", ["GET"], "bom", "R"),
    (r"^/api/bom/[^/]+/jadikan-utama$", ["POST"], "bom", "U"),   # BUG-189: izin ubah BOM (bukan C), SEBELUM pola luas di bawah
    (r"^/api/bom", ["POST"], "bom", "C"),
    (r"^/api/bom/[^/]+", ["GET"], "bom", "R"),
    (r"^/api/bom/[^/]+", ["PATCH", "PUT"], "bom", "U"),
    (r"^/api/bom/[^/]+", ["DELETE"], "bom", "D"),
    (r"^/api/production/work-orders", ["GET"], "work_order", "R"),
    (r"^/api/production/work-orders", ["POST"], "work_order", "C"),
    (r"^/api/production/work-orders/[^/]+", ["GET"], "work_order", "R"),
    (r"^/api/production/work-orders/[^/]+", ["PATCH", "PUT"], "work_order", "U"),
    (r"^/api/production/work-centers", ["GET"], "work_center", "R"),
    (r"^/api/production/work-centers", ["POST"], "work_center", "C"),
    (r"^/api/production/work-centers/[^/]+", ["PATCH", "PUT"], "work_center", "U"),
    (r"^/api/production/material-issues", ["GET"], "material_issue", "R"),
    (r"^/api/production/material-issues", ["POST"], "material_issue", "C"),
    (r"^/api/production/material-issues/[^/]+", ["GET"], "material_issue", "R"),
    (r"^/api/production/fg-receipts", ["GET"], "fg_receipt", "R"),
    (r"^/api/production/fg-receipts", ["POST"], "fg_receipt", "C"),
    (r"^/api/production/fg-receipts/[^/]+", ["GET"], "fg_receipt", "R"),
    # Ledger
    (r"^/api/ledger", ["GET"], "ledger", "R"),
    # Periods
    (r"^/api/periods", ["GET"], "period", "R"),
    (r"^/api/periods", ["POST"], "period", "C"),
    (r"^/api/periods/[^/]+/close", ["POST"], "period", "P"),
    # Tax
    (r"^/api/tax", ["GET"], "tax", "R"),
    (r"^/api/tax", ["POST"], "tax", "C"),
    (r"^/api/tax/[^/]+", ["PATCH", "PUT"], "tax", "U"),
    # Settings
    (r"^/api/settings", ["GET"], "tenant_settings", "R"),
    (r"^/api/settings", ["PATCH", "PUT"], "tenant_settings", "U"),
    (r"^/api/tenant/profile$", ["PUT", "PATCH"], "tenant_settings", "U"),
    (r"^/api/tenant/profile/logo$", ["POST", "DELETE"], "tenant_settings", "U"),
    # AR/AP Aging
    (r"^/api/ar", ["GET"], "ar_aging", "R"),
    (r"^/api/aging/ar", ["GET"], "ar_aging", "R"),
    (r"^/api/aging/ap", ["GET"], "send_payment", "R"),
    (r"^/api/approval-inbox", ["GET"], "approval_inbox", "R"),
    (r"^/api/approvals", ["GET"], "approval_inbox", "R"),
    # === 14 Sep 2026 sweep izin TAHAP 2: tulis modul pemindah uang yang dulu TANPA pola (lolos tanpa cek). ===
    # Dibangkitkan dari aturan tertulis (putusan pemilik: pakai 15 modul DB yang ada) oleh scripts/bangkit_pola_tahap2.py;
    # aksi: POST->C PUT/PATCH->U DELETE->D, verba jalur void|cancel|reject|bounce->V approve|confirm->A post|complete|...->P
    # export->E calculate|validate|preview->R. chat & document_intake SENGAJA belum dipola (otorisasi modul tujuan, terbuka).
    # bank_reconciliation
    (r"^/api/bank-reconciliation/sessions$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/auto-match$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/cancel$", ["POST"], "kas_bank", "V"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/complete$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/complete/preview$", ["POST"], "kas_bank", "P"),  # salin izin /complete (izin tetap 6)
    (r"^/api/bank-reconciliation/sessions/[^/]+/import$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/match$", ["POST"], "kas_bank", "P"),
    (r"^/api/bank-reconciliation/sessions/[^/]+/match/[^/]+$", ["DELETE"], "kas_bank", "D"),
    # bank_transfers
    (r"^/api/bank-transfers$", ["POST"], "kas_bank", "C"),
    (r"^/api/bank-transfers/[^/]+$", ["DELETE"], "kas_bank", "D"),
    (r"^/api/bank-transfers/[^/]+$", ["PATCH"], "kas_bank", "U"),
    # bills
    (r"^/api/bills/[^/]+/attachments$", ["POST"], "purchase_invoice", "C"),
    (r"^/api/bills/[^/]+/attachments/[^/]+$", ["DELETE"], "purchase_invoice", "D"),
    (r"^/api/bills/[^/]+/mark-paid$", ["PATCH"], "purchase_invoice", "P"),
    (r"^/api/bills/calculate$", ["POST"], "purchase_invoice", "R"),
    (r"^/api/bills/v2$", ["POST"], "purchase_invoice", "C"),
    (r"^/api/bills/v2/[^/]+$", ["PATCH"], "purchase_invoice", "U"),
    # budgets
    (r"^/api/budgets(/variance-alerts|/[^/]+(/summary|/vs-actual)?)?$", ["GET"], "reports", "R"),  # izin-baca-peta (25 Nov): baca anggaran = baca laporan
    (r"^/api/budgets$", ["POST"], "reports", "C"),
    (r"^/api/budgets/[^/]+$", ["DELETE"], "reports", "D"),
    (r"^/api/budgets/[^/]+$", ["PATCH"], "reports", "U"),
    (r"^/api/budgets/[^/]+/activate$", ["POST"], "reports", "P"),
    (r"^/api/budgets/[^/]+/duplicate$", ["POST"], "reports", "P"),
    (r"^/api/budgets/[^/]+/items$", ["POST"], "reports", "C"),
    (r"^/api/budgets/[^/]+/items/[^/]+$", ["DELETE"], "reports", "D"),
    # cheques
    (r"^/api/cheques/[^/]+$", ["DELETE"], "kas_bank", "D"),
    (r"^/api/cheques/[^/]+$", ["PATCH"], "kas_bank", "U"),
    (r"^/api/cheques/[^/]+/bounce$", ["POST"], "kas_bank", "V"),
    (r"^/api/cheques/[^/]+/cancel$", ["POST"], "kas_bank", "V"),
    (r"^/api/cheques/[^/]+/clear$", ["POST"], "kas_bank", "P"),
    # B1b giro: salinan persis izin clear (cairkan) / bounce (tolak) + pratinjau (butir 6)
    (r"^/api/cheques/[^/]+/cairkan$", ["POST"], "kas_bank", "P"),
    (r"^/api/cheques/[^/]+/cairkan/preview$", ["POST"], "kas_bank", "P"),
    (r"^/api/cheques/[^/]+/tolak$", ["POST"], "kas_bank", "V"),
    (r"^/api/cheques/[^/]+/tolak/preview$", ["POST"], "kas_bank", "V"),
    (r"^/api/cheques/[^/]+/deposit$", ["POST"], "kas_bank", "P"),
    (r"^/api/cheques/issue$", ["POST"], "kas_bank", "C"),
    (r"^/api/cheques/receive$", ["POST"], "kas_bank", "P"),
    # consolidation
    (r"^/api/consolidation/entities/[^/]+$", ["DELETE"], "journal", "D"),
    (r"^/api/consolidation/entities/[^/]+$", ["PATCH"], "journal", "U"),
    (r"^/api/consolidation/groups$", ["POST"], "journal", "C"),
    (r"^/api/consolidation/groups/[^/]+$", ["DELETE"], "journal", "D"),
    (r"^/api/consolidation/groups/[^/]+$", ["PATCH"], "journal", "U"),
    (r"^/api/consolidation/groups/[^/]+/auto-map$", ["POST"], "journal", "P"),
    (r"^/api/consolidation/groups/[^/]+/entities$", ["POST"], "journal", "C"),
    (r"^/api/consolidation/groups/[^/]+/intercompany$", ["POST"], "journal", "P"),
    (r"^/api/consolidation/groups/[^/]+/mappings$", ["POST"], "journal", "C"),
    (r"^/api/consolidation/runs$", ["POST"], "journal", "C"),
    (r"^/api/consolidation/runs/[^/]+/process$", ["POST"], "journal", "P"),
    # customer_deposits
    (r"^/api/customer-deposits/[^/]+/attachments$", ["POST"], "customer", "C"),
    (r"^/api/customer-deposits/[^/]+/attachments/[^/]+$", ["DELETE"], "customer", "D"),
    # customers
    (r"^/api/customers/[^/]+/opening-balance$", ["POST"], "customer", "C"),
    (r"^/api/customers/[^/]+/reactivate$", ["PATCH"], "customer", "P"),
    (r"^/api/customers/merge$", ["POST"], "customer", "C"),
    (r"^/api/customers/merge/preview$", ["POST"], "customer", "C"),  # K-D 9 Nov 2026: pratinjau ikut huruf tulisnya (= /merge, simetri vendor)
    # efaktur
    (r"^/api/efaktur/export$", ["POST"], "tax", "E"),
    (r"^/api/efaktur/validate$", ["POST"], "tax", "R"),
    # expense_extended
    (r"^/api/expense-claims$", ["POST"], "expense", "C"),
    (r"^/api/expense-claims/[^/]+$", ["DELETE"], "expense", "D"),
    (r"^/api/expense-claims/[^/]+/reimburse$", ["POST"], "expense", "P"),
    (r"^/api/expense-claims/[^/]+/reject$", ["POST"], "expense", "V"),
    (r"^/api/expense-claims/[^/]+/submit$", ["POST"], "expense", "P"),
    (r"^/api/expense-policy$", ["POST"], "expense", "C"),
    (r"^/api/expense-policy$", ["PUT"], "expense", "U"),
    (r"^/api/recurring-expenses$", ["POST"], "expense", "C"),
    (r"^/api/recurring-expenses/[^/]+$", ["DELETE"], "expense", "D"),
    (r"^/api/recurring-expenses/[^/]+$", ["PUT"], "expense", "U"),
    (r"^/api/recurring-expenses/[^/]+/toggle$", ["POST"], "expense", "P"),
    # expenses
    (r"^/api/expenses/[^/]+/attachments/[^/]+$", ["DELETE"], "expense", "D"),
    (r"^/api/expenses/calculate$", ["POST"], "expense", "R"),
    # fiscal_years
    (r"^/api/fiscal-years$", ["POST"], "journal", "C"),
    # fixed_assets
    (r"^/api/fixed-assets$", ["POST"], "journal", "C"),
    (r"^/api/fixed-assets/[^/]+$", ["DELETE"], "journal", "D"),
    (r"^/api/fixed-assets/[^/]+$", ["PATCH"], "journal", "U"),
    (r"^/api/fixed-assets/[^/]+/activate$", ["POST"], "journal", "P"),
    (r"^/api/fixed-assets/[^/]+/dispose$", ["POST"], "journal", "P"),
    (r"^/api/fixed-assets/[^/]+/maintenance$", ["POST"], "journal", "P"),
    (r"^/api/fixed-assets/[^/]+/sell$", ["POST"], "journal", "P"),
    (r"^/api/fixed-assets/categories$", ["POST"], "journal", "C"),
    (r"^/api/fixed-assets/categories/[^/]+$", ["DELETE"], "journal", "D"),
    (r"^/api/fixed-assets/categories/[^/]+$", ["PATCH"], "journal", "U"),
    # intercompany
    (r"^/api/intercompany/transactions$", ["POST"], "journal", "C"),
    (r"^/api/intercompany/transactions/[^/]+$", ["PATCH"], "journal", "U"),
    (r"^/api/intercompany/transactions/[^/]+/confirm$", ["POST"], "journal", "A"),
    (r"^/api/intercompany/transactions/[^/]+/reject$", ["POST"], "journal", "V"),
    # items
    # P3 Barang (13 Nov): pratinjau = huruf SAMA dgn tulisnya; status massal PATCH /items/status
    (r"^/api/items/bulk/(status|status/preview)$", ["POST"], "item", "U"),
    (r"^/api/items/[^/]+/status/preview$", ["POST"], "item", "U"),
    (r"^/api/items/[^/]+/edit/preview$", ["POST"], "item", "U"),
    (r"^/api/items/[^/]+/delete/preview$", ["POST"], "item", "D"),
    (r"^/api/items/[^/]+/duplicate/preview$", ["POST"], "item", "C"),
    (r"^/api/items/categories/delete/preview$", ["POST"], "item", "D"),
    (r"^/api/items/[^/]+/duplicate$", ["POST"], "item", "C"),  # duplikat = membuat barang baru: izin C (dulu P dari sapuan izin 14 Sep; P = izin penyesuaian stok barang)
    (r"^/api/items/[^/]+/status$", ["PATCH"], "item", "U"),
    (r"^/api/items/[^/]+/stock-adjustment$", ["POST"], "item", "P"),
    (r"^/api/items/[^/]+/stock-transfer$", ["POST"], "item", "P"),
    (r"^/api/items/bulk-import$", ["POST"], "item", "C"),
    (r"^/api/items/categories/summary$", ["GET"], "item", "R"),  # K-1 ringkasan master Kategori (baca)
    (r"^/api/items/categories/impor/templat$", ["GET"], "item", "R"),   # K-5 templat impor kategori
    (r"^/api/items/categories/impor(/baca|/pratinjau)?$", ["POST"], "item", "C"),   # K-5 impor kategori (baca/pratinjau = huruf SAMA dgn tulis)
    (r"^/api/items/categories/[^/]+$", ["GET"], "item", "R"),   # K-2 detail kategori
    (r"^/api/items/categories/[^/]+/history$", ["GET"], "item", "R"),   # K-2 riwayat kategori
    (r"^/api/items/categories/preview$", ["POST"], "item", "C"),   # K-2 pratinjau buat (huruf SAMA dgn buat)
    (r"^/api/items/categories/[^/]+/(rename|status|default|merge|parent|accounts)(/preview)?$", ["POST"], "item", "U"),   # K-2/K-3 ubah nama / aktif-nonaktif / bawaan / gabung (pratinjau = huruf SAMA dgn tulis)
    (r"^/api/items/categories/move(/preview)?$", ["POST"], "item", "U"),   # K-3 pindah barang massal (mengubah kategori barang = ubah barang)
    (r"^/api/items/categories$", ["POST"], "item", "C"),
    (r"^/api/items/categories$", ["DELETE"], "item", "D"),
    # -- Sapu baseline (rute master-data/settings harian Admin; modul resolve utk ADMIN) --
    (r"^/api/tax-codes/[^/]+$", ["PATCH"], "tax", "U"),
    (r"^/api/tax-codes/[^/]+$", ["DELETE"], "tax", "D"),
    (r"^/api/tax-groups/[^/]+$", ["PATCH"], "tax", "U"),
    (r"^/api/tax-groups/[^/]+$", ["DELETE"], "tax", "D"),
    (r"^/api/storage-locations$", ["POST"], "warehouse", "C"),
    (r"^/api/storage-locations/[^/]+$", ["PATCH"], "warehouse", "U"),
    (r"^/api/storage-locations/[^/]+$", ["DELETE"], "warehouse", "D"),
    (r"^/api/employees/[^/]+/salary-config$", ["PUT"], "employee", "U"),
    (r"^/api/tables/", ["POST"], "tables", "C"),
    (r"^/api/tables/", ["PUT"], "tables", "U"),
    # 1 Okt 2026 (putusan pemilik LANGSUNG di sesi BACKEND): setelan akuntansi = PENGATURAN, hanya pemilik
    # yang mengubah (ADMIN SETTINGS {R}, V353). Dulu report U -> pintu belakang ADMIN ke setelan yang sama
    # dengan PATCH /api/settings/accounting (tenant_settings U).
    (r"^/api/reports/accounting-settings$", ["PATCH"], "tenant_settings", "U"),
    (r"^/api/reports/aging-snapshot$", ["POST"], "report", "C"),
    (r"^/api/settings/aging-snapshot$", ["POST"], "report", "C"),
    (r"^/api/settings/accounting$", ["POST"], "tenant_settings", "U"),
    (r"^/api/settings/order-codes/preview$", ["POST"], "tenant_settings", "U"),
    (r"^/api/settings/order-codes/import$", ["POST"], "tenant_settings", "U"),  # V361 impor kode (PEMILIK di handler)  # V359 pratinjau (izin = tulisnya), nol tulis
    # -- [A] modul dihibahkan ADMIN (V258) --
    (r"^/api/branches", ["POST"], "branch", "C"),
    (r"^/api/branches", ["PUT", "PATCH"], "branch", "U"),
    (r"^/api/branches", ["DELETE"], "branch", "D"),
    (r"^/api/cost-centers", ["POST"], "cost_center", "C"),
    (r"^/api/cost-centers", ["PUT", "PATCH"], "cost_center", "U"),
    (r"^/api/cost-centers", ["DELETE"], "cost_center", "D"),
    # DAFTAR-HARGA (4 Nov 2026): harga saran form penjualan (baca, nol tulis). Satu jalur per modul PEMANGGIL -> izin = R modul
    # dokumen itu (staf yang hanya boleh baca SO/Penawaran tetap dapat harga), tanpa izin price_list.
    (r"^/api/price-lists/resolve/sales_order$", ["POST"], "sales_order", "R"),
    (r"^/api/price-lists/resolve/quote$", ["POST"], "quote", "R"),
    (r"^/api/price-lists/resolve/sales_invoice$", ["POST"], "sales_invoice", "R"),
    (r"^/api/price-lists/resolve/purchase_order$", ["POST"], "purchase_order", "R"),  # BUG-032-BE harga beli saran
    (r"^/api/price-lists/resolve/bill$", ["POST"], "purchase_invoice", "R"),
    (r"^/api/price-lists/[^/]+/items/[^/]+/edit/preview$", ["POST"], "price_list", "U"),  # pratinjau ubah baris == PATCH baris
    # D2 Daftar Harga (13 Nov): pratinjau = huruf SAMA dgn tulisnya; status/bawaan = ubah
    (r"^/api/price-lists/[^/]+/bulk/price(/preview)?$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/salin(/preview)?$", ["POST"], "price_list", "C"),  # BUG-256 salin daftar = membuat daftar (C); pratinjau = huruf SAMA dgn tulis
    (r"^/api/price-lists/[^/]+/import(/baca|/preview)?$", ["POST"], "price_list", "U"),  # BUG-251 impor harga Excel: baca/pratinjau = huruf SAMA dgn tulis  # D3: ubah harga massal, pratinjau = huruf tulisnya
    (r"^/api/price-lists/[^/]+/status/preview$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/status$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/default/preview$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/default$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/edit/preview$", ["POST"], "price_list", "U"),
    (r"^/api/price-lists/[^/]+/delete/preview$", ["POST"], "price_list", "D"),
    (r"^/api/price-lists/[^/]+/items/[^/]+/delete/preview$", ["POST"], "price_list", "D"),
    (r"^/api/price-lists", ["POST"], "price_list", "C"),
    (r"^/api/price-lists", ["PUT", "PATCH"], "price_list", "U"),
    (r"^/api/price-lists", ["DELETE"], "price_list", "D"),
    (r"^/api/currencies", ["POST"], "currency", "C"),
    (r"^/api/currencies", ["PUT", "PATCH"], "currency", "U"),
    (r"^/api/currencies", ["DELETE"], "currency", "D"),
    (r"^/api/recipes", ["POST"], "recipe", "C"),
    (r"^/api/recipes", ["PUT", "PATCH"], "recipe", "U"),
    (r"^/api/recipes", ["DELETE"], "recipe", "D"),
    (r"^/api/kds", ["POST"], "kds", "C"),
    (r"^/api/kds", ["PUT", "PATCH"], "kds", "U"),
    (r"^/api/kds", ["DELETE"], "kds", "D"),
    (r"^/api/proformas/[^/]+/update/preview$", ["POST"], "proforma", "U"),  # U2b: pratinjau ubah = izin ubah
    # Koreksi nominal proforma TERBIT (11 Okt 2026): rute = proforma:U; handler MENAMBAH proforma:C (= izin batal/terbit)
    (r"^/api/proformas/[^/]+/correct-amount(/preview)?$", ["POST"], "proforma", "U"),
    (r"^/api/proformas", ["POST"], "proforma", "C"),
    (r"^/api/proformas", ["PUT", "PATCH"], "proforma", "U"),
    (r"^/api/proformas", ["DELETE"], "proforma", "D"),
    (r"^/api/item-batches/[^/]+/ubah/preview$", ["POST"], "item_batch", "U"),  # Batch B: pratinjau ubah = huruf PATCH (di atas pola POST generik C)
    (r"^/api/item-batches", ["POST"], "item_batch", "C"),
    (r"^/api/item-batches", ["PUT", "PATCH"], "item_batch", "U"),
    (r"^/api/item-batches", ["DELETE"], "item_batch", "D"),
    (r"^/api/item-serials", ["POST"], "item_batch", "C"),
    (r"^/api/item-serials", ["PUT", "PATCH"], "item_batch", "U"),
    (r"^/api/item-serials", ["DELETE"], "item_batch", "D"),
    (r"^/api/product-djp-mapping", ["POST"], "tax", "C"),
    (r"^/api/product-djp-mapping", ["PUT", "PATCH"], "tax", "U"),
    (r"^/api/product-djp-mapping", ["DELETE"], "tax", "D"),
    # -- [C] tim (team_management -> USER_MANAGEMENT U; guard hierarki di handler) --
    (r"^/api/team-members/[^/]+/role$", ["PATCH"], "team_management", "U"),
    (r"^/api/team-members/[^/]+/overrides$", ["PATCH"], "team_management", "U"),
    # PARITAS-4b (V516): akses gudang per pengguna = izin SAMA dgn /overrides (butir 6); pratinjau = izin tulisnya
    (r"^/api/team-members/[^/]+/warehouse-access$", ["GET"], "team_management", "R"),
    (r"^/api/team-members/[^/]+/warehouse-access$", ["PUT"], "team_management", "U"),
    (r"^/api/team-members/[^/]+/warehouse-access/preview$", ["POST"], "team_management", "U"),
    # B5 (V521): salinan persis izin warehouse-access (butir 6; GO pemilik LANGSUNG 2 Des)
    (r"^/api/team-members/[^/]+/bank-account-access$", ["GET"], "team_management", "R"),
    (r"^/api/team-members/[^/]+/bank-account-access$", ["PUT"], "team_management", "U"),
    (r"^/api/team-members/[^/]+/bank-account-access/preview$", ["POST"], "team_management", "U"),
    (r"^/api/team-members/invitations/[^/]+$", ["DELETE"], "team_management", "U"),
    (r"^/api/items/units$", ["POST"], "item", "C"),
    # nsfp
    (r"^/api/nsfp-ranges$", ["POST"], "tax", "C"),
    (r"^/api/nsfp-ranges/[^/]+$", ["PATCH"], "tax", "U"),
    # opening_balance
    (r"^/api/opening-balance$", ["POST"], "journal", "C"),
    (r"^/api/opening-balance$", ["PUT"], "journal", "U"),
    (r"^/api/opening-balance/validate$", ["POST"], "journal", "R"),
    # payroll_runs
    (r"^/api/payroll/[^/]+/calculate$", ["POST"], "payroll", "R"),
    # periods
    (r"^/api/periods/[^/]+$", ["PUT"], "journal", "U"),
    # production
    (r"^/api/production$", ["POST"], "item", "C"),
    (r"^/api/production/[^/]+$", ["DELETE"], "item", "D"),
    (r"^/api/production/[^/]+$", ["PATCH"], "item", "U"),
    (r"^/api/production/[^/]+/cancel$", ["POST"], "item", "V"),
    (r"^/api/production/[^/]+/complete$", ["POST"], "item", "P"),
    (r"^/api/production/[^/]+/issue-materials$", ["POST"], "item", "P"),
    (r"^/api/production/[^/]+/labor$", ["POST"], "item", "P"),
    (r"^/api/production/[^/]+/release$", ["POST"], "item", "P"),
    (r"^/api/production/[^/]+/report-output$", ["POST"], "item", "P"),
    (r"^/api/production/[^/]+/start$", ["POST"], "item", "P"),
    # production_costing
    (r"^/api/production-costing/allocate-overhead$", ["POST"], "journal", "P"),
    (r"^/api/production-costing/cost-pools$", ["POST"], "journal", "C"),
    (r"^/api/production-costing/cost-pools/[^/]+/record-actual$", ["POST"], "journal", "P"),
    (r"^/api/production-costing/standard-costs$", ["POST"], "journal", "C"),
    (r"^/api/production-costing/standard-costs/calculate-from-bom/[^/]+$", ["POST"], "journal", "P"),
    # purchase_orders
    (r"^/api/purchase-orders$", ["POST"], "purchase_order", "C"),
    (r"^/api/purchase-orders/[^/]+$", ["DELETE"], "purchase_order", "D"),
    (r"^/api/purchase-orders/[^/]+$", ["PATCH"], "purchase_order", "U"),
    (r"^/api/purchase-orders/[^/]+/cancel$", ["POST"], "purchase_order", "V"),
    (r"^/api/purchase-orders/[^/]+/receive$", ["POST"], "purchase_order", "P"),
    (r"^/api/purchase-orders/[^/]+/send$", ["POST"], "purchase_order", "P"),
    (r"^/api/purchase-orders/[^/]+/to-bill$", ["POST"], "purchase_order", "P"),
    # kontrak PO tahap 2 (22 Okt 2026): pratinjau = izin rute TULISNYA (test_izin_rute_pratinjau); calculate = baca (pola SO /calculate)
    (r"^/api/purchase-orders/calculate$", ["POST"], "purchase_order", "R"),
    (r"^/api/purchase-orders/po-draft(/preview)?$", ["POST"], "purchase_order", "C"),  # PU-1: izin SAMA dgn buat PO (POST /purchase-orders = C)
    (r"^/api/purchase-orders/[^/]+/edit/preview$", ["POST"], "purchase_order", "U"),
    (r"^/api/purchase-orders/[^/]+/send/preview$", ["POST"], "purchase_order", "P"),
    (r"^/api/purchase-orders/[^/]+/receive/preview$", ["POST"], "purchase_order", "P"),
    (r"^/api/purchase-orders/[^/]+/close/preview$", ["POST"], "purchase_order", "U"),
    (r"^/api/purchase-orders/[^/]+/cancel/preview$", ["POST"], "purchase_order", "V"),
    (r"^/api/purchase-orders/[^/]+/delete/preview$", ["POST"], "purchase_order", "D"),
    (r"^/api/purchase-orders/[^/]+/to-bill/preview$", ["POST"], "purchase_order", "P"),
    # Penerimaan Barang (GRN, 23 Okt 2026): batal = V (pola cancel PO), pratinjau batal = V
    (r"^/api/goods-receipts/[^/]+/void$", ["POST"], "purchase_order", "V"),
    (r"^/api/goods-receipts/[^/]+/void/preview$", ["POST"], "purchase_order", "V"),
    # recurring_bills
    (r"^/api/recurring-bills$", ["POST"], "purchase_invoice", "C"),
    (r"^/api/recurring-bills/[^/]+$", ["DELETE"], "purchase_invoice", "D"),
    (r"^/api/recurring-bills/[^/]+$", ["PATCH"], "purchase_invoice", "U"),
    (r"^/api/recurring-bills/[^/]+/generate$", ["POST"], "purchase_invoice", "P"),
    (r"^/api/recurring-bills/[^/]+/pause$", ["POST"], "purchase_invoice", "P"),
    (r"^/api/recurring-bills/[^/]+/resume$", ["POST"], "purchase_invoice", "P"),
    (r"^/api/recurring-bills/process-due$", ["POST"], "purchase_invoice", "P"),
    # sales_invoices
    (r"^/api/sales-invoices/[^/]+/attachments$", ["POST"], "sales_invoice", "C"),
    (r"^/api/sales-invoices/[^/]+/attachments/[^/]+$", ["DELETE"], "sales_invoice", "D"),
    # sales_receipts
    (r"^/api/sales-receipts$", ["POST"], "sales_invoice", "C"),
    # stock_adjustments
    (r"^/api/stock-adjustments/[^/]+$", ["DELETE"], "stock_adjust", "D"),   # BUG-199: dulu item D (PRODUCT)
    (r"^/api/stock-adjustments/[^/]+$", ["PATCH"], "stock_adjust", "U"),    # BUG-199: dulu item U (PRODUCT)
    # stock_transfers
    (r"^/api/stock-transfers$", ["POST"], "item", "C"),
    (r"^/api/stock-transfers/[^/]+$", ["DELETE"], "item", "D"),
    (r"^/api/stock-transfers/[^/]+$", ["PATCH"], "item", "U"),
    (r"^/api/stock-transfers/[^/]+/cancel$", ["POST"], "item", "V"),
    (r"^/api/stock-transfers/preview$", ["POST"], "item", "C"),
    (r"^/api/stock-transfers/create-and-complete$", ["POST"], "item", "P"),
    (r"^/api/stock-transfers/[^/]+/(complete|complete/preview)$", ["POST"], "item", "P"),
    (r"^/api/stock-transfers/[^/]+/(void/preview|cancel/preview)$", ["POST"], "item", "V"),
    (r"^/api/stock-transfers/[^/]+/void$", ["POST"], "item", "V"),
    (r"^/api/stock-transfers/[^/]+/(receive|receive/preview)$", ["POST"], "item", "P"),
    (r"^/api/stock-transfers/[^/]+/(ship|ship/preview)$", ["POST"], "item", "P"),
    # Baca (12 Okt 2026, kebutuhan FE PB; GET tak-terpetakan = tertutup): modul item, aksi R.
    (r"^/api/stock-transfers$", ["GET"], "item", "R"),
    (r"^/api/stock-transfers/(summary|in-transit|variance)$", ["GET"], "item", "R"),
    (r"^/api/stock-transfers/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/stock-transfers/[^/]+/history$", ["GET"], "item", "R"),
    # tax_invoices
    (r"^/api/tax-invoices/[^/]+/status$", ["PATCH"], "tax", "U"),
    # vendors
    (r"^/api/vendors/[^/]+/opening-balance$", ["POST"], "supplier", "C"),
    (r"^/api/vendors/[^/]+/opening-balance/legacy/reverse(/preview)?$", ["POST"], "supplier", "C"),  # SA-KOREKSI 25 Okt: izin = saldo awal
    (r"^/api/vendors/[^/]+/status$", ["PATCH"], "supplier", "U"),
    (r"^/api/vendors/merge$", ["POST"], "supplier", "C"),
    (r"^/api/vendors/merge/preview$", ["POST"], "supplier", "C"),  # GABUNG-VENDOR 25 Okt: pratinjau, izin = /merge
    # === READ authorization (STEP 1, 2026-09-20) ===
    # 283 authenticated GET routes mapped to their resource's module (governing rule:
    # a GET inherits the module its own WRITE routes use). Behaviour: a user WITHOUT the
    # module now gets 403 on these reads; module-holders and OWNER (bypass) are unaffected.
    # Enumeration was introspection-proven complete (app.routes == OpenAPI). documents/
    # document-intake are deliberately NOT here (multi-doctype; see READ_DEFAULT_OPEN_ALLOWLIST).
    (r"^/api/accounts/[^/]+/balance$", ["GET"], "chart_of_accounts", "R"),
    (r"^/api/accounts/[^/]+/journal\-entries$", ["GET"], "chart_of_accounts", "R"),
    (r"^/api/approval\-delegates$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests/pending$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests/statistics$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests/submitted$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests/turnaround\-time$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-requests/[^/]+$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-workflows$", ["GET"], "approval_inbox", "R"),
    (r"^/api/approval\-workflows/[^/]+$", ["GET"], "approval_inbox", "R"),
    (r"^/api/audit\-logs$", ["GET"], "reports", "R"),
    (r"^/api/audit\-logs/entity/[^/]+/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/audit\-logs/search$", ["GET"], "reports", "R"),
    (r"^/api/audit\-logs/user/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/audit\-logs/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/audit/changes\-report$", ["GET"], "reports", "R"),
    (r"^/api/audit/failed\-logins$", ["GET"], "reports", "R"),
    (r"^/api/audit/login\-history$", ["GET"], "reports", "R"),
    (r"^/api/audit/retention\-policies$", ["GET"], "reports", "R"),
    (r"^/api/audit/sensitive\-access$", ["GET"], "reports", "R"),
    (r"^/api/audit/summary$", ["GET"], "reports", "R"),
    (r"^/api/audit/suspicious\-activity$", ["GET"], "reports", "R"),
    (r"^/api/audit/user\-activity\-report$", ["GET"], "reports", "R"),
    (r"^/api/bank\-reconciliation/accounts$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/history/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+/statements$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+/summary$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+/report$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+/report/detail$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-reconciliation/sessions/[^/]+/transactions$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-transfers$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-transfers/summary$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-transfers/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/bank\-transfers/[^/]+/journal\-entries$", ["GET"], "kas_bank", "R"),
    (r"^/api/bill\-payments/vendors/[^/]+/open\-bills$", ["GET"], "send_payment", "R"),
    (r"^/api/bill\-payments/[^/]+/activities$", ["GET"], "send_payment", "R"),
    (r"^/api/bill\-payments/[^/]+/attachments$", ["GET"], "send_payment", "R"),
    (r"^/api/bill\-payments/[^/]+/attachments/[^/]+/download$", ["GET"], "send_payment", "R"),  # Unit 1a
    (r"^/api/bill\-payments/[^/]+/documents$", ["GET"], "send_payment", "R"),
    (r"^/api/bill\-payments/[^/]+/journal\-entries$", ["GET"], "send_payment", "R"),
    (r"^/api/bill\-payments/[^/]+/transactions$", ["GET"], "send_payment", "R"),
    (r"^/api/bills/presets/[^/]+/apply$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/v2/[^/]+$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/activity$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/(documents|history)$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/edit/preview$", ["POST"], "purchase_invoice", "U"),
    (r"^/api/bills/[^/]+/post/preview$", ["POST"], "purchase_invoice", "P"),  # pratinjau aksi (22 Okt), izin = POST /post
    (r"^/api/bills/[^/]+/void/preview$", ["POST"], "purchase_invoice", "V"),  # izin = POST /void
    (r"^/api/bills/[^/]+/delete/preview$", ["POST"], "purchase_invoice", "D"),  # izin = DELETE /bills/{id}  # pratinjau ubah draf (22 Okt), izin = PATCH /bills/v2/{id}
    (r"^/api/bills/[^/]+/attachments$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/attachments/[^/]+/download$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/journals$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/bills/[^/]+/pdf$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/branches$", ["GET"], "branch", "R"),
    (r"^/api/branches/comparison$", ["GET"], "branch", "R"),
    (r"^/api/branches/ranking$", ["GET"], "branch", "R"),
    (r"^/api/branches/transfers$", ["GET"], "warehouse", "R"),
    (r"^/api/branches/transfers/[^/]+$", ["GET"], "warehouse", "R"),
    (r"^/api/branches/tree$", ["GET"], "branch", "R"),
    (r"^/api/branches/users/[^/]+/branches$", ["GET"], "branch", "R"),
    (r"^/api/branches/[^/]+$", ["GET"], "branch", "R"),
    (r"^/api/branches/[^/]+/permissions$", ["GET"], "branch", "R"),
    (r"^/api/branches/[^/]+/summary$", ["GET"], "branch", "R"),
    (r"^/api/branches/[^/]+/trial\-balance$", ["GET"], "branch", "R"),
    (r"^/api/cheques$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/aging$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/bounced$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/by\-customer/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/by\-vendor/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/due\-today$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/pending$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/summary$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/upcoming$", ["GET"], "kas_bank", "R"),
    (r"^/api/cheques/[^/]+$", ["GET"], "kas_bank", "R"),
    (r"^/api/consolidation/groups$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/groups/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/groups/[^/]+/intercompany$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/groups/[^/]+/mappings$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+/balance\-sheet$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+/eliminations$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+/export$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+/income\-statement$", ["GET"], "reports", "R"),
    (r"^/api/consolidation/runs/[^/]+/trial\-balance$", ["GET"], "reports", "R"),
    (r"^/api/cost\-centers$", ["GET"], "cost_center", "R"),
    (r"^/api/cost\-centers/comparison$", ["GET"], "cost_center", "R"),
    (r"^/api/cost\-centers/tree$", ["GET"], "cost_center", "R"),
    (r"^/api/cost\-centers/[^/]+$", ["GET"], "cost_center", "R"),
    (r"^/api/cost\-centers/[^/]+/summary$", ["GET"], "cost_center", "R"),
    (r"^/api/cost\-centers/[^/]+/transactions$", ["GET"], "cost_center", "R"),
    (r"^/api/currencies$", ["GET"], "currency", "R"),
    (r"^/api/currencies/exchange\-rates$", ["GET"], "currency", "R"),
    (r"^/api/currencies/exchange\-rates/convert$", ["GET"], "currency", "R"),
    (r"^/api/currencies/exchange\-rates/latest$", ["GET"], "currency", "R"),
    (r"^/api/currencies/forex/gain\-loss$", ["GET"], "currency", "R"),
    (r"^/api/currencies/[^/]+$", ["GET"], "currency", "R"),
    (r"^/api/customer\-deposits/[^/]+/attachments$", ["GET"], "customer_deposit", "R"),
    (r"^/api/customer\-deposits/[^/]+/attachments/[^/]+/download$", ["GET"], "customer_deposit", "R"),  # Unit 1a
    (r"^/api/customers/[^/]+/activity$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/history$", ["GET"], "customer", "R"),  # B4 riwayat (sumber sama dengan /activity)
    (r"^/api/customers/[^/]+/available\-deposits$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/balance$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/credit$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/journal\-entries$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/open\-invoices$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/transactions$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/rename\-impact$", ["GET"], "customer", "R"),
    (r"^/api/customers/[^/]+/mutasi$", ["GET"], "customer", "R"),  # mutasi piutang (buku besar pembantu, 9 Nov 2026)
    (r"^/api/deliveries$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/summary$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/[^/]+$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/[^/]+/pdf$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/[^/]+/history$", ["GET"], "sales_invoice", "R"),  # U4 riwayat Surat Jalan
    # Serah-terima Surat Jalan (11 Okt 2026): rute /api/deliveries memakai modul sales_invoice (seperti di atas).
    (r"^/api/deliveries/[^/]+/serah/preview$", ["POST"], "sales_invoice", "U"),  # AS-G4 pratinjau serah (huruf SAMA dgn PUT)
    (r"^/api/deliveries/[^/]+/serah$", ["PUT"], "sales_invoice", "U"),
    (r"^/api/deliveries/[^/]+/attachments$", ["POST"], "sales_invoice", "U"),
    (r"^/api/deliveries/[^/]+/attachments$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/[^/]+/attachments/[^/]+/download$", ["GET"], "sales_invoice", "R"),
    (r"^/api/deliveries/[^/]+/attachments/[^/]+$", ["DELETE"], "sales_invoice", "D"),
    # Cara serah & preferensi pengiriman = master data lokasi/pengiriman -> modul warehouse; bawaan pratinjau = sales_order R.
    (r"^/api/metode\-serah$", ["GET"], "warehouse", "R"),
    (r"^/api/metode\-serah$", ["POST"], "warehouse", "C"),
    (r"^/api/metode\-serah/[^/]+$", ["PATCH"], "warehouse", "U"),
    (r"^/api/pengiriman/preferensi$", ["GET"], "warehouse", "R"),
    (r"^/api/pengiriman/preferensi$", ["PUT"], "warehouse", "U"),
    (r"^/api/default\-dokumen/pengiriman$", ["GET"], "sales_order", "R"),
    (r"^/api/djp/kode\-barang\-jasa$", ["GET"], "tax", "R"),
    (r"^/api/djp/kode\-transaksi$", ["GET"], "tax", "R"),
    (r"^/api/djp/satuan\-ukur$", ["GET"], "tax", "R"),
    (r"^/api/efaktur/exports$", ["GET"], "tax", "R"),
    (r"^/api/employees/[^/]+/salary\-config$", ["GET"], "employee", "R"),
    (r"^/api/expense\-claims$", ["GET"], "expense", "R"),
    (r"^/api/expense\-claims/approval\-stats$", ["GET"], "expense", "R"),
    (r"^/api/expense\-claims/summary$", ["GET"], "expense", "R"),
    (r"^/api/expense\-claims/[^/]+$", ["GET"], "expense", "R"),
    (r"^/api/expense\-policy$", ["GET"], "expense", "R"),
    (r"^/api/expenses/[^/]+/attachments$", ["GET"], "expense", "R"),
    (r"^/api/expenses/[^/]+/attachments/[^/]+/download$", ["GET"], "expense", "R"),  # Unit 1b
    (r"^/api/expenses/[^/]+/journal\-entries$", ["GET"], "expense", "R"),
    (r"^/api/expenses/[^/]+/documents$", ["GET"], "expense", "R"),  # Biaya t2
    (r"^/api/expenses/[^/]+/history$", ["GET"], "expense", "R"),
    (r"^/api/financial\-ratios$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/alerts$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/benchmark$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/calculate$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/compare\-periods$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/dashboard$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/definitions$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/definitions/[^/]+$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/history$", ["GET"], "reports", "R"),
    (r"^/api/financial\-ratios/trend$", ["GET"], "reports", "R"),
    (r"^/api/fiscal\-years$", ["GET"], "period", "R"),
    (r"^/api/fiscal\-years/[^/]+$", ["GET"], "period", "R"),
    (r"^/api/fixed\-assets$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/by\-category$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/by\-location$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/categories$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/depreciation\-due$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/maintenance\-due$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/register$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/[^/]+/depreciation\-schedule$", ["GET"], "journal", "R"),
    (r"^/api/fixed\-assets/[^/]+/maintenance$", ["GET"], "journal", "R"),
    (r"^/api/insight$", ["GET"], "reports", "R"),
    (r"^/api/intercompany/aging$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/balances$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/balances/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/report$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/transactions$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/transactions/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/unreconciled$", ["GET"], "journal", "R"),
    (r"^/api/intercompany/variances$", ["GET"], "journal", "R"),
    (r"^/api/inventory/categories$", ["GET"], "item", "R"),
    (r"^/api/inventory/low\-stock$", ["GET"], "item", "R"),
    (r"^/api/inventory/reorder$", ["GET"], "item", "R"),
    (r"^/api/inventory/stok\-minimum/[^/]+$", ["GET"], "item", "R"),  # MN-1 minimum per gudang (baca)
    (r"^/api/inventory/product\-margins$", ["GET"], "item", "R"),
    (r"^/api/inventory/products$", ["GET"], "item", "R"),
    (r"^/api/inventory/products/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/inventory/products/[^/]+/stock\-card$", ["GET"], "item", "R"),
    (r"^/api/inventory/slow\-moving\-products$", ["GET"], "item", "R"),
    (r"^/api/inventory/summary$", ["GET"], "item", "R"),
    (r"^/api/inventory/top\-products$", ["GET"], "item", "R"),
    (r"^/api/invoices/purchase$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/item\-batches$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-batches/expired$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-batches/expiring$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-batches/items/[^/]+/batches/available$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-batches/[^/]+$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials/items/[^/]+/serials/available$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials/search$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials/warehouses/[^/]+/serials$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials/[^/]+$", ["GET"], "item_batch", "R"),
    (r"^/api/item\-serials/[^/]+/history$", ["GET"], "item_batch", "R"),
    (r"^/api/items/accounts/cogs$", ["GET"], "item", "R"),
    (r"^/api/items/accounts/inventory$", ["GET"], "item", "R"),
    (r"^/api/items/accounts/inventory_asset$", ["GET"], "item", "R"),
    (r"^/api/items/accounts/purchase$", ["GET"], "item", "R"),
    (r"^/api/items/accounts/sales$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+/activity$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+/history$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+/journal\-entries$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+/related$", ["GET"], "item", "R"),
    (r"^/api/items/[^/]+/transactions$", ["GET"], "item", "R"),
    (r"^/api/journals/by\-account/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/journals/by\-source/[^/]+/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/kasbank/accounts$", ["GET"], "kas_bank", "R"),
    (r"^/api/kasbank/accounts/[^/]+/summary$", ["GET"], "kas_bank", "R"),
    (r"^/api/kasbank/accounts/[^/]+/transactions$", ["GET"], "kas_bank", "R"),
    (r"^/api/kasbank/stats$", ["GET"], "kas_bank", "R"),
    (r"^/api/kds/alerts$", ["GET"], "kds", "R"),
    (r"^/api/kds/display/[^/]+$", ["GET"], "kds", "R"),
    (r"^/api/kds/metrics$", ["GET"], "kds", "R"),
    (r"^/api/kds/orders$", ["GET"], "kds", "R"),
    (r"^/api/kds/orders/[^/]+$", ["GET"], "kds", "R"),
    (r"^/api/kds/stations$", ["GET"], "kds", "R"),
    (r"^/api/kds/stations/[^/]+$", ["GET"], "kds", "R"),
    (r"^/api/members/list$", ["GET"], "team_management", "R"),
    (r"^/api/members/search$", ["GET"], "team_management", "R"),
    (r"^/api/members/[^/]+$", ["GET"], "team_management", "R"),
    (r"^/api/nsfp\-ranges$", ["GET"], "tax", "R"),
    (r"^/api/nsfp\-ranges/usage$", ["GET"], "tax", "R"),
    (r"^/api/opening\-balance$", ["GET"], "journal", "R"),
    (r"^/api/opening\-balance/summary$", ["GET"], "journal", "R"),
    (r"^/api/opening\-balance/[^/]+$", ["GET"], "journal", "R"),
    (r"^/api/payment\-out$", ["GET"], "send_payment", "R"),
    (r"^/api/payment\-requests/[^/]+/journal\-entries$", ["GET"], "payment_request", "R"),
    (r"^/api/payroll\-config$", ["GET"], "payroll", "R"),
    (r"^/api/payroll\-config/$", ["GET"], "payroll", "R"),
    (r"^/api/payroll\-config/reports/monthly\-recap$", ["GET"], "payroll", "R"),
    (r"^/api/payroll\-config/reports/rincian\-bulanan$", ["GET"], "payroll", "R"),  # salinan izin monthly-recap
    (r"^/api/payroll\-config/reports/rincian\-bulanan/export$", ["GET"], "payroll", "R"),  # salinan izin monthly-recap
    (r"^/api/payroll\-config/reports/rekap\-tahunan$", ["GET"], "payroll", "R"),  # BG-8: salinan izin monthly-recap
    (r"^/api/payroll\-config/reports/pembayaran\-gaji$", ["GET"], "payroll", "R"),  # BG-8: salinan izin monthly-recap
    (r"^/api/payroll\-config/reports/(rekap\-tahunan|pembayaran\-gaji)/export$", ["GET"], "payroll", "R"),  # salinan izin laporannya
    (r"^/api/payroll\-payments/by\-payroll/[^/]+$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+/slips$", ["GET"], "payroll", "R"),
    (r"^/api/payroll/[^/]+/history$", ["GET"], "payroll", "R"),  # salinan izin GET run
    (r"^/api/payroll/[^/]+/slips/pdf$", ["GET"], "payroll", "R"),  # salinan izin /slips
    (r"^/api/payroll/[^/]+/transfer/export$", ["GET"], "payroll", "R"),  # salinan izin /slips
    (r"^/api/price\-lists$", ["GET"], "price_list", "R"),
    (r"^/api/price\-lists/dropdown$", ["GET"], "price_list", "R"),
    (r"^/api/price\-lists/[^/]+$", ["GET"], "price_list", "R"),
    (r"^/api/price\-lists/[^/]+/riwayat$", ["GET"], "price_list", "R"),  # BUG-252 riwayat perubahan harga (baca)
    (r"^/api/price\-lists/[^/]+/export$", ["GET"], "price_list", "R"),  # BUG-251 ekspor harga
    (r"^/api/price\-lists/[^/]+/barang\-pilihan$", ["GET"], "price_list", "R"),  # BUG-254 pilihan barang (baca)
    (r"^/api/product\-djp\-mapping$", ["GET"], "tax", "R"),
    (r"^/api/production$", ["GET"], "item", "R"),
    (r"^/api/production\-costing/cost\-pools$", ["GET"], "work_order", "R"),
    (r"^/api/production\-costing/standard\-costs$", ["GET"], "work_order", "R"),
    (r"^/api/production\-costing/variance/[^/]+$", ["GET"], "work_order", "R"),
    (r"^/api/production/active$", ["GET"], "item", "R"),
    (r"^/api/production/orders$", ["GET"], "item", "R"),
    (r"^/api/production/schedule$", ["GET"], "item", "R"),
    (r"^/api/production/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/production/[^/]+/cost\-analysis$", ["GET"], "item", "R"),
    (r"^/api/proformas$", ["GET"], "proforma", "R"),
    (r"^/api/proformas/[^/]+/documents$", ["GET"], "proforma", "R"),  # PENJUALAN-SERAGAM bundel proforma
    (r"^/api/proformas/[^/]+$", ["GET"], "proforma", "R"),
    (r"^/api/proformas/[^/]+/pdf$", ["GET"], "proforma", "R"),
    (r"^/api/proformas/[^/]+/history$", ["GET"], "proforma", "R"),  # U2 CW 4 Okt 2026 (GET tak-terpetakan = tertutup)
    (r"^/api/purchase\-orders$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase-orders/[^/]+/documents$", ["GET"], "purchase_order", "R"),  # P-U2 bundel PO (eksplisit)
    (r"^/api/purchase-orders/[^/]+/history$", ["GET"], "purchase_order", "R"),  # riwayat PO (bentuk sama dgn SO)
    (r"^/api/goods-receipts$", ["GET"], "purchase_order", "R"),  # GRN daftar (23 Okt 2026)
    (r"^/api/goods-receipts/[^/]+$", ["GET"], "purchase_order", "R"),  # GRN detail
    (r"^/api/goods-receipts/[^/]+/(documents|history)$", ["GET"], "purchase_order", "R"),  # GRN seragam: bundel + riwayat (23 Okt 2026)
    (r"^/api/purchase\-orders/pending$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase\-orders/aggregate$", ["GET"], "purchase_order", "R"),  # #4 agregat (eksplisit, DI ATAS catch-all /[^/]+)
    (r"^/api/purchase\-orders/summary$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase\-orders/vendor/[^/]+$", ["GET"], "purchase_order", "R"),
    (r"^/api/purchase\-orders/[^/]+$", ["GET"], "purchase_order", "R"),
    (r"^/api/receive\-payments/[^/]+/attachments$", ["GET"], "receive_payment", "R"),
    (r"^/api/receive\-payments/[^/]+/attachments/[^/]+/download$", ["GET"], "receive_payment", "R"),  # Unit 1a
    (r"^/api/receive\-payments/[^/]+/journal\-entries$", ["GET"], "receive_payment", "R"),
    (r"^/api/receive\-payments/[^/]+/pdf$", ["GET"], "receive_payment", "R"),
    (r"^/api/recipes$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/categories$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/menu\-items$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/menu\-items/[^/]+$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/modifiers$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/recipes$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/recipes/[^/]+$", ["GET"], "recipe", "R"),
    (r"^/api/recipes/recipes/[^/]+/costing$", ["GET"], "recipe", "R"),
    (r"^/api/recurring\-bills$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/recurring\-bills/due$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/recurring\-bills/stats$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/recurring\-bills/[^/]+$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/recurring\-bills/[^/]+/history$", ["GET"], "purchase_invoice", "R"),
    (r"^/api/recurring\-expenses$", ["GET"], "expense", "R"),
    (r"^/api/recurring\-expenses/summary$", ["GET"], "expense", "R"),
    (r"^/api/recurring\-expenses/[^/]+$", ["GET"], "expense", "R"),
    (r"^/api/sales\-invoices/[^/]+/applicable\-deposits$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales\-invoices/[^/]+/attachments$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales\-invoices/[^/]+/attachments/[^/]+/download$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales\-invoices/[^/]+/fulfillments$", ["GET"], "sales_invoice", "R"),
    (r"^/api/sales\-receipts$", ["GET"], "receive_payment", "R"),
    (r"^/api/sales\-receipts/daily\-summary$", ["GET"], "receive_payment", "R"),
    (r"^/api/sales\-receipts/[^/]+$", ["GET"], "receive_payment", "R"),
    (r"^/api/salespersons$", ["GET"], "sales_invoice", "R"),
    (r"^/api/stock\-transfers$", ["GET"], "item", "R"),
    (r"^/api/stock\-transfers/in\-transit$", ["GET"], "item", "R"),
    (r"^/api/stock\-transfers/[^/]+$", ["GET"], "item", "R"),
    (r"^/api/storage\-locations$", ["GET"], "warehouse", "R"),
    (r"^/api/storage\-locations/dropdown$", ["GET"], "warehouse", "R"),
    (r"^/api/storage\-locations/tree$", ["GET"], "warehouse", "R"),
    (r"^/api/storage\-locations/[^/]+$", ["GET"], "warehouse", "R"),
    (r"^/api/suppliers/all$", ["GET"], "supplier", "R"),
    (r"^/api/suppliers/search$", ["GET"], "supplier", "R"),
    (r"^/api/tables$", ["GET"], "tables", "R"),
    (r"^/api/tables/areas$", ["GET"], "tables", "R"),
    (r"^/api/tables/floor\-plan/[^/]+$", ["GET"], "tables", "R"),
    (r"^/api/tables/reservations$", ["GET"], "tables", "R"),
    (r"^/api/tables/reservations/[^/]+$", ["GET"], "tables", "R"),
    (r"^/api/tables/sessions$", ["GET"], "tables", "R"),
    (r"^/api/tables/stats$", ["GET"], "tables", "R"),
    (r"^/api/tables/tables$", ["GET"], "tables", "R"),
    (r"^/api/tables/tables/[^/]+$", ["GET"], "tables", "R"),
    (r"^/api/tables/waitlist$", ["GET"], "tables", "R"),
    (r"^/api/team\-members/roles/list$", ["GET"], "team_management", "R"),
    (r"^/api/vendors/[^/]+/activity$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+/history$", ["GET"], "supplier", "R"),  # B4 riwayat (sumber sama dengan /activity)
    (r"^/api/vendors/[^/]+/balance$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+/journal\-entries$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+/open\-bills$", ["GET"], "supplier", "R"),
    (r"^/api/vendors/[^/]+/transactions$", ["GET"], "supplier", "R"),
    # Kasbon (employee advances) — module payroll (V281)
    (r"^/api/employee-advances$", ["POST"], "payroll", "C"),
    (r"^/api/employee-advances$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/balances$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/[^/]+/void$", ["POST"], "payroll", "V"),
    (r"^/api/employee-advances/summary$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/[^/]+$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/[^/]+/history$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/laporan/[^/]+$", ["GET"], "payroll", "R"),
    (r"^/api/employee-advances/laporan/[^/]+/export$", ["GET"], "payroll", "R"),
]

# F2 (PEMILIK LANGSUNG 1 Des, tabel 14 peran): rute agen MilkyBook BERSAMA = SALAH SATU izin modul paket aktif (penawaran R ATAU
# faktur pembelian C). Diperiksa SEBELUM ROUTE_PERMISSIONS; baris lama (quote R) tetap ada di sana sebagai cadangan/penanda pola tulis.
# Tool di balik percakapan tetap diperiksa per rute BE-nya sendiri (izin_rute_pengguna), jadi ATAU di sini tak memperluas TULIS apa pun.
MILKYBOOK_ATAU: Tuple[Tuple[str, str], ...] = (("quote", "R"), ("purchase_invoice", "C"))
ROUTE_PERMISSIONS_ATAU: List[Tuple[str, List[str], Tuple[Tuple[str, str], ...]]] = [
    (r"^/api/milkybook/(sesi|sesi/[^/]+/pesan|kartu/[^/]+/(setuju|tolak|ubah))$", ["POST"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/sesi/[^/]+$", ["GET", "PATCH"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/sesi/[^/]+/lampiran/[^/]+/pratinjau$", ["GET"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/sesi/[^/]+/antre/[^/]+$", ["DELETE"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/sesi/[^/]+/berhenti$", ["POST"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/sesi$", ["GET"], MILKYBOOK_ATAU),
    (r"^/api/milkybook/antrean$", ["GET"], MILKYBOOK_ATAU),  # MB-U7 = perlakuan GET /sesi (POST antrean = perlakuan pesan-dokumen: tak di peta ATAU)
    (r"^/api/milkybook/manifest$", ["GET"], MILKYBOOK_ATAU),
]
_ATAU_TERKOMPILASI = [(re.compile(p), m, alt) for p, m, alt in ROUTE_PERMISSIONS_ATAU]


def izin_atau_untuk_jalur(path: str, method: str) -> Optional[Tuple[Tuple[str, str], ...]]:
    """Alternatif (modul, aksi) bila rute termasuk ROUTE_PERMISSIONS_ATAU; None = pakai ROUTE_PERMISSIONS biasa."""
    for pola, metode, alt in _ATAU_TERKOMPILASI:
        if method in metode and pola.match(path):
            return alt
    return None


async def boleh_salah_satu(pe, ctx, alternatif) -> bool:
    for modul, aksi in alternatif:
        if await pe.can(ctx, aksi, modul):
            return True
    return False

# READ default-open allowlist — for the STEP 2 default-closed flip (not yet built).
# documents + document-intake are MULTI-DOCTYPE reads whose correct gate is per-doctype
# handler-side READ filtering (mirrors the per-doctype write check in WRITE_EXEMPT); that
# is deferred to its own unit. Listed explicitly so step 2 does NOT silently 403 the
# owner's Dokumen screen for staff. Added 2026-09-20.
READ_DEFAULT_OPEN_ALLOWLIST = [
    r"^/api/documents(/|$)",
    r"^/api/document-intake(/|$)",
    # --- STEP 2 leave-open set (added 2026-09-21), reviewed route-by-route with MASTER ---
    # Self-service: read of the caller's OWN profile / devices / sessions.
    r"^/api/user/",
    # 28 Sep 2026 (D2 sidebar): akun & usaha milik PEMANGGIL -- handler menyaring ke user_id JWT (keanggotaan aktif).
    r"^/api/me$",
    r"^/api/tenants/mine$",
    r"^/api/devices(/|$)",
    r"^/api/session/",
    # Pre-provision: invited / onboarding user acting BEFORE a role exists.
    r"^/api/invite/",
    r"^/api/onboarding/",
    # Chat: reads are session-scoped to the caller; business actions forward the JWT to the
    # target module (enforced there), mirroring WRITE_EXEMPT.
    r"^/api/v3/chat/",
    r"^/chat/",
    r"^/api/setup/chat",
    r"^/api/tenant/[^/]+/chat",
    # Tenant branding/info: broadly read (logo shown to everyone).
    r"^/api/tenant/profile",
    r"^/api/tenant/[^/]+/info",
    # 26 Sep 2026: hari ini zona tenant (tanggal bawaan dokumen) -- bukan data bisnis, dipakai semua peran.
    r"^/api/tenant/today$",
    # Cross-module surfaces that enforce per-module READ authz IN THE HANDLER (policy.can per
    # module, OWNER bypass, fail-closed) -- same shape as documents. Verified enforced
    # 2026-09-21: search (routers/search.py per-group _allowed) + SSE stream
    # (events.py _allowed_from_ctx). Middleware leaves them open; the handler filters results.
    r"^/api/search",
    r"^/api/events/stream",
]

# Routes that don't require permission checks
SKIP_PATTERNS = [
    r"^/api/milkybook/pekerja/(ambil|detak|hasil/[^/]+|ack/[^/]+)$",  # rute MESIN pekerja Mac MilkyBook (X-Pekerja-Token di rute; PEMILIK LANGSUNG 1 Des)
    r"^/api/auth",
    r"^/api/health",
    r"^/api/qr-auth",
    r"^/api/public",
    r"^/api/docs",
    r"^/api/openapi",
    r"^/api/dashboard",  # Dashboard has own FCL rules
    r"^/api/permissions",  # /me endpoint - self-service
    # 14 Sep 2026: dulu tertelan di komentar baris di atas (tak pernah aktif). Dipatok ke SATU rute yang ada, bukan
    # prefiks: prefiks akan diam-diam melewatkan cek untuk rute tulis peran yang kelak ditambahkan di bawahnya.
    r"^/api/team-members/roles/list$",  # Role list
    r"^/favicon",
    r"^/$",
    # 21 Sep 2026 (STEP 2 prep): infra/health probes must be OUT of the auth+permission path
    # entirely so they can NEVER 401 (monitoring + mh-restart.sh probes /healthz). SKIP, not
    # allowlist -- allowlist is after-auth and would 401 an unauthenticated probe.
    r"^/healthz$",
    r"^/health(/|$)",
    r"^/metrics$",
    r"^/ready$",
    r"^/version$",
    r"^/api/[^/]+/health(/|$)",
]

# 14 Sep 2026 TAHAP 3: WRITE tak terpetakan -> 403 (default tertutup). Himpunan ini adalah WRITE yang SENGAJA tak
# butuh izin modul, dengan alasan per baris. READ tak terpetakan TETAP terbuka (dicatat di tiket). Bukan SKIP:
# permintaan tetap butuh autentikasi; hanya cek IZIN MODUL yang dilewati untuk jalur-jalur ini.
WRITE_EXEMPT = [
    (r"^/api/milkybook/pekerja/(ambil|detak|hasil/[^/]+|ack/[^/]+)$", "rute MESIN pekerja Mac MilkyBook: tanpa pengguna; X-Pekerja-Token waktu-konstan di rute (PEMILIK LANGSUNG 1 Des)"),
    (r"^/api/session/logout", "sesi: pengguna mana pun boleh keluar (bukan tulis bisnis)"),
    (r"^/api/user/", "layanan-diri atas akun sendiri (profil, favorit)"),
    (r"^/api/onboarding/", "penyiapan tenant SEBELUM peran diprovisikan"),
    (r"^/api/invite/[^/]+/(accept|decline)$", "pengguna yang diundang bertindak sebelum punya peran"),
    (r"^/api/devices?($|/)", "manajemen perangkat/sesi milik sendiri"),
    (r"^/api/uploads/", "unggah berkas mentah; aksi bisnis hasilnya dicek di rute-nya sendiri"),
    # Audit izin usul D (25 Sep 2026): pengaju staf membatalkan pengajuannya SENDIRI. Bukan izin
    # modul -- pengaju belum tentu punya approval_inbox. Handler: status pending + tenant
    # pemanggil + requested_by == pemanggil (lain -> 403). Dulu default-tertutup -> staf tak bisa batal.
    (r"^/api/approval-requests/[^/]+/cancel$", "batal pengajuan: handler hanya mengizinkan PENGAJU (requested_by) di tenant-nya"),
    # Chat: endpoint chat TIDAK menulis data istimewa sendiri. Aksi keuangan dieksekusi dengan MENERUSKAN JWT
    # pengguna ke endpoint kernel (is_direct), tempat izin modul TUJUAN ditegakkan. Lihat TIKET-sweep-izin (c).
    (r"^/api/v3/chat/", "chat v3: aksi diteruskan ber-JWT ke modul tujuan (dicek di sana)"),
    (r"^/chat/", "chat (jalur lama, ber-JWT ke modul tujuan)"),
    (r"^/api/setup/chat", "chat penyiapan (ber-JWT)"),
    (r"^/api/tenant/[^/]+/chat", "chat per-tenant (ber-JWT)"),
    (r"^/[^/]+/chat$", "chat per-tenant publik (ber-JWT)"),
    # [B] intake/dokumen: gate lolos, izin ditegakkan di handler (anggota aktif + modul-tujuan per doc_type tersimpan)
    (r"^/api/document-intake/upload$", "intake: anggota aktif dicek di handler"),
    (r"^/api/document-intake/execute-batch$", "intake: izin per-item dicek di handler"),
    (r"^/api/document-intake/process$", "intake: OCR+klasifikasi, anggota aktif dicek di handler (1 Okt 2026)"),
    (r"^/api/document-intake/retry-all-failed$", "intake: izin per-dokumen dicek di handler (_saring_izin_per_dokumen, 1 Okt 2026)"),
    (r"^/api/document-intake/document/[^/]+/(confirm|execute|reject|retry)$", "intake: izin modul-tujuan/anggota dicek di handler"),
    (r"^/api/documents/upload$", "unggah dokumen: anggota aktif dicek di handler"),
    (r"^/api/documents/[^/]+/attach$", "lampir dokumen: anggota aktif dicek di handler"),
]


from ..services.role_resolution import MSG_INACTIVE, MSG_NOT_PROVISIONED


class PermissionMiddleware(BaseHTTPMiddleware):
    """
    Middleware that enforces RBAC permissions based on route patterns.
    """

    def __init__(self, app, skip_permission_check: bool = False):
        super().__init__(app)
        self.skip_permission_check = skip_permission_check
        self._compiled_routes = [
            (re.compile(pattern), methods, module, action)
            for pattern, methods, module, action in ROUTE_PERMISSIONS
        ]
        self._compiled_skip = [re.compile(p) for p in SKIP_PATTERNS]
        self._compiled_write_exempt = [re.compile(p) for p, _ in WRITE_EXEMPT]
        self._compiled_read_open = [re.compile(p) for p in READ_DEFAULT_OPEN_ALLOWLIST]
        self._write_methods = {"POST", "PUT", "PATCH", "DELETE"}

    async def dispatch(self, request: Request, call_next):
        # Skip OPTIONS requests (CORS preflight)
        if request.method == "OPTIONS":
            return await call_next(request)

        # Skip if permission checking is disabled
        if self.skip_permission_check:
            return await call_next(request)

        path = request.url.path
        method = request.method

        # Check if route should skip permission check
        for pattern in self._compiled_skip:
            if pattern.match(path):
                return await call_next(request)

        # Find matching permission rule
        required_permission = self._find_permission(path, method)

        if required_permission:
            module, action = required_permission

            # Check if user is authenticated
            if not hasattr(request.state, "user") or not request.state.user:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": "Silakan masuk terlebih dahulu.",
                        "code": "UNAUTHENTICATED",
                    },
                )

            user = request.state.user

            try:
                policy_engine = get_policy_engine()

                # Build user context
                context = await policy_engine.get_user_context(
                    user_id=user["user_id"],
                    tenant_id=user["tenant_id"],
                    subscription_role=user.get("role", "USER"),
                )

                # Keanggotaan dicabut -> jawaban yang JELAS, bukan "izin
                # kurang". Bedanya penting bagi pengguna: "kamu tak punya izin
                # untuk ini" menyuruh orang minta izin tambahan; "aksesmu
                # dinonaktifkan" menyuruh orang menghubungi pemilik bisnis.
                if not context.membership_active:
                    logger.warning(
                        f"Akses ditolak (keanggotaan nonaktif): "
                        f"user={user['user_id']} tenant={user['tenant_id']} path={path}"
                    )
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": {
                                "error_code": "MEMBERSHIP_INACTIVE",
                                "message": MSG_INACTIVE,
                            }
                        },
                    )

                # LAPIS 2 dari 2. can() juga menolak keadaan ini (return False),
                # tapi jawaban generik "izin kurang" salah menggambarkannya:
                # orangnya tidak kekurangan izin, ia tidak punya keanggotaan.
                #
                # 409, BUKAN 403 — konsisten dengan jawaban yang SUDAH tayang:
                # require_active_membership (pagar dashboard) mengembalikan 409
                # ROLE_NOT_PROVISIONED untuk pengguna yang sama. Kalau di sini
                # 403, satu pengguna mendapat DUA jawaban berbeda tergantung
                # rute — kelas cacat yang sama dengan 'active' vs 'ACTIVE' dan
                # 'INACTIVE' tanpa aturan: dua penulis memilih berbeda.
                if context.business_role_id is None and context.membership_active:
                    logger.warning(
                        f"Akses ditolak (tanpa baris peran): "
                        f"user={user['user_id']} tenant={user['tenant_id']} path={path}"
                    )
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": {
                                "error_code": "MEMBERSHIP_INACTIVE",
                                "message": MSG_NOT_PROVISIONED,
                            }
                        },
                    )

                # Check permission (F2: rute ATAU = salah satu izin modul paket aktif)
                alternatif = izin_atau_untuk_jalur(path, method)
                allowed = (await boleh_salah_satu(policy_engine, context, alternatif) if alternatif
                           else await policy_engine.can(context, action, module))

                if not allowed:
                    logger.warning(
                        f"Permission denied: user={user['user_id']} "
                        f"path={path} method={method} "
                        f"module={module} action={action} "
                        f"role={context.business_role_code}"
                    )

                    action_names = {
                        "C": "membuat",
                        "R": "melihat",
                        "U": "mengubah",
                        "D": "menghapus",
                        "V": "membatalkan",
                        "A": "menyetujui",
                        "P": "memposting",
                        "E": "mengekspor",
                    }

                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": "Akses ditolak.",
                            "message": f"Anda tidak punya izin untuk {action_names.get(action, action)} {module.replace('_', ' ')}.",
                            "code": "PERMISSION_DENIED",
                            "required_module": module,
                            "required_action": action,
                        },
                    )

                # Add context to request state for downstream use
                request.state.user["business_role_code"] = context.business_role_code
                request.state.user["business_role_id"] = context.business_role_id
                request.state.user["visibility_levels"] = context.visibility_levels
                request.state.user["approval_limit"] = context.approval_limit

            except Exception as e:
                # 14 Sep 2026 (sweep izin tahap 1): dulu FAIL-OPEN — galat apa pun di pemeriksa (engine belum siap,
                # DB putus) MENGIZINKAN permintaan yang seharusnya dicek. Kini ditolak. 72 jam log sebelum perubahan:
                # 0 kejadian "Permission check error", jadi tak ada alur hidup yang bergantung pada lolos-karena-galat.
                logger.error(
                    f"Permission check error -> DITOLAK: path={path} method={method} "
                    f"module={module} action={action} err={type(e).__name__}: {e}"
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "Pemeriksaan izin gagal, coba lagi sebentar lagi.",
                        "message": "Pemeriksaan izin gagal; coba lagi sebentar lagi.",
                        "code": "PERMISSION_CHECK_ERROR",
                    },
                )

        # 14 Sep 2026 TAHAP 3: default TERTUTUP untuk WRITE. Rute tulis TANPA pola & TIDAK di WRITE_EXEMPT:
        # OWNER tetap lolos (konsisten dgn bypass can()), non-owner -> 403 PERMISSION_UNMAPPED. READ tetap terbuka.
        elif method in self._write_methods and not any(p.match(path) for p in self._compiled_write_exempt):
            if not hasattr(request.state, "user") or not request.state.user:
                return JSONResponse(status_code=401, content={"error": "Silakan masuk terlebih dahulu.", "code": "UNAUTHENTICATED"})
            user = request.state.user
            try:
                context = await get_policy_engine().get_user_context(
                    user_id=user["user_id"], tenant_id=user["tenant_id"], subscription_role=user.get("role", "USER"),
                )
                if context.business_role_code == "OWNER":
                    request.state.user["business_role_code"] = context.business_role_code
                    request.state.user["business_role_id"] = context.business_role_id
                    return await call_next(request)
                if not context.membership_active:
                    return JSONResponse(status_code=403, content={"detail": {"error_code": "MEMBERSHIP_INACTIVE", "message": MSG_INACTIVE}})
                logger.warning(
                    f"WRITE tak terpetakan ditolak (default tertutup): user={user['user_id']} "
                    f"path={path} method={method} role={context.business_role_code}"
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "Akses ditolak.",
                        "message": "Aksi ini belum diberi izin untuk peran Anda. Hubungi pemilik usaha.",
                        "code": "PERMISSION_UNMAPPED",
                    },
                )
            except Exception as e:  # noqa: BLE001
                logger.error(f"PERMISSION_UNMAPPED check error -> DITOLAK: path={path} method={method} err={type(e).__name__}: {e}")
                return JSONResponse(status_code=403, content={"error": "Pemeriksaan izin gagal, coba lagi sebentar lagi.", "code": "PERMISSION_CHECK_ERROR"})

        # 21 Sep 2026 STEP 2: default-CLOSED for READ. Unmatched GET/HEAD NOT in the READ
        # leave-open allowlist -> OWNER passes (consistent with can() bypass), non-owner -> 403
        # PERMISSION_DENIED (the code the FE r105 access-state renders). Infra/health + self are
        # already returned by SKIP_PATTERNS above; documents/chat/search/etc stay open via the
        # allowlist. Mirrors the WRITE default-closed branch.
        elif method in ("GET", "HEAD") and not any(p.match(path) for p in self._compiled_read_open):
            if not hasattr(request.state, "user") or not request.state.user:
                return JSONResponse(status_code=401, content={"error": "Silakan masuk terlebih dahulu.", "code": "UNAUTHENTICATED"})
            user = request.state.user
            try:
                context = await get_policy_engine().get_user_context(
                    user_id=user["user_id"], tenant_id=user["tenant_id"], subscription_role=user.get("role", "USER"),
                )
                if context.business_role_code == "OWNER":
                    request.state.user["business_role_code"] = context.business_role_code
                    request.state.user["business_role_id"] = context.business_role_id
                    return await call_next(request)
                if not context.membership_active:
                    return JSONResponse(status_code=403, content={"detail": {"error_code": "MEMBERSHIP_INACTIVE", "message": MSG_INACTIVE}})
                logger.warning(
                    f"READ tak terpetakan ditolak (default tertutup STEP 2): user={user['user_id']} "
                    f"path={path} method={method} role={context.business_role_code}"
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "Akses ditolak.",
                        "message": "Anda belum diberi izin melihat data ini. Hubungi pemilik usaha.",
                        "code": "PERMISSION_DENIED",
                        "required_module": None,
                        "required_action": "R",
                    },
                )
            except Exception as e:  # noqa: BLE001
                logger.error(f"READ default-closed check error -> DITOLAK: path={path} method={method} err={type(e).__name__}: {e}")
                return JSONResponse(status_code=403, content={"error": "Pemeriksaan izin gagal, coba lagi sebentar lagi.", "code": "PERMISSION_CHECK_ERROR"})

        return await call_next(request)

    def _find_permission(self, path: str, method: str) -> Optional[Tuple[str, str]]:
        """Find the permission requirement for a given path and method."""
        for pattern, methods, module, action in self._compiled_routes:
            if method in methods and pattern.match(path):
                return (module, action)
        return None


def create_permission_middleware(skip_permission_check: bool = False):
    """Factory function to create permission middleware."""
    return lambda app: PermissionMiddleware(app, skip_permission_check)


# ---------------------------------------------------------------------------
# W-20261013-LAMPIRAN-SO: izin per RUTE untuk handler yang menggabungkan data
# beberapa modul (tab Lampiran panel SO). Sumbernya SATU: tabel ROUTE_PERMISSIONS
# + PolicyEngine yang SAMA dengan middleware (impor absolut di atas -- jangan
# impor ulang lewat path relatif: dua objek modul = dua singleton). Handler
# bertanya "boleh GET jalur X?" -> jawaban = jawaban middleware bila pengguna
# memanggil X langsung. Tak terpetakan -> hanya OWNER (= READ default tertutup).
# ---------------------------------------------------------------------------
_RUTE_IZIN_TERKOMPILASI = [
    (re.compile(pattern), methods, module, action)
    for pattern, methods, module, action in ROUTE_PERMISSIONS
]


def izin_untuk_jalur(path: str, method: str = "GET") -> Optional[Tuple[str, str]]:
    """(modul, aksi) pola PERTAMA yang cocok -- urutan sama dengan middleware."""
    for pattern, methods, module, action in _RUTE_IZIN_TERKOMPILASI:
        if method in methods and pattern.match(path):
            return (module, action)
    return None


async def izin_rute_pengguna(user: dict, jalur: List[str], method: str = "GET") -> dict:
    """{jalur: boleh?} untuk satu pengguna; konteks peran diambil SEKALI."""
    pe = get_policy_engine()
    ctx = await pe.get_user_context(
        user_id=user["user_id"],
        tenant_id=user["tenant_id"],
        subscription_role=user.get("role", "USER"),
    )
    hasil = {}
    for j in jalur:
        if not ctx.membership_active or ctx.business_role_id is None:
            hasil[j] = False
            continue
        alternatif = izin_atau_untuk_jalur(j, method)
        if alternatif:
            hasil[j] = await boleh_salah_satu(pe, ctx, alternatif)
            continue
        perlu = izin_untuk_jalur(j, method)
        if perlu is None:
            hasil[j] = ctx.business_role_code == "OWNER"
            continue
        modul, aksi = perlu
        hasil[j] = bool(await pe.can(ctx, aksi, modul))
    return hasil

