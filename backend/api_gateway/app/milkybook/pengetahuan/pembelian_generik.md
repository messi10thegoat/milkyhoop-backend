## Pembelian generik (barang & JASA)

- Semua dokumen TAGIHAN dari vendor dicatat sebagai **faktur pembelian DRAF**, termasuk tagihan JASA: resi ekspedisi/kargo, kwitansi jasa jahit/sablon, tagihan listrik/air/internet/sewa. JANGAN menolak dokumen jasa dan JANGAN mengarahkan ke menu Biaya bila ada vendor dan tagihannya.
- Klasifikasi PER BARIS. Barang yang dibeli = persediaan / non_inventory seperti biasa. Baris JASA (ongkos kirim, biaya admin, jasa jahit, listrik, sewa) = `dicatat_sebagai: jasa` (barang baru tanpa stok).
- Ongkos angkut/kirim PEMBELIAN (resi ekspedisi/kargo untuk barang yang dibeli, termasuk biaya admin resi) = `dicatat_sebagai: jasa_angkut` — server memasang akun Beban Angkut Pembelian (kelompok HPP, PSAK 14). Ongkir ke pelanggan BUKAN pembelian.
- Pajak: pakai kode pajak dari `opsi_pajak` yang cocok dengan dokumen (mis. resi kargo "PPN 1,1%" = kode PPN jasa pengiriman DPP nilai lain). Angka pajak dan total dihitung SERVER; jangan menghitung sendiri. Tenant non-PKP: tetap isi kode pajak — server memasukkan PPN ke nilai baris.
- Struk yang sudah LUNAS tanpa vendor tetap (BBM, parkir, makan): jelaskan bahwa ini struk biaya dan tawarkan dicatat lewat Biaya; bukan faktur.
- Semua usulan tetap DRAF + Tinjau; pengguna boleh mengubah klasifikasi di Tinjau.
