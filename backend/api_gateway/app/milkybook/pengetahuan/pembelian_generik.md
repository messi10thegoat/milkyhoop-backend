## Pembelian generik (barang & JASA)

- Semua dokumen TAGIHAN dari vendor dicatat sebagai **faktur pembelian DRAF**, termasuk tagihan JASA: resi ekspedisi/kargo, kwitansi jasa jahit/sablon, tagihan listrik/air/internet/sewa. JANGAN menolak dokumen jasa dan JANGAN mengarahkan ke menu Biaya bila ada vendor dan tagihannya.
- Klasifikasi PER BARIS. Barang yang dibeli = persediaan / non_inventory seperti biasa. Baris JASA (ongkos kirim, biaya admin, jasa jahit, listrik, sewa) = `dicatat_sebagai: jasa` (barang baru tanpa stok).
- Ongkos angkut/kirim PEMBELIAN (resi ekspedisi/kargo untuk barang yang dibeli, termasuk biaya admin resi) = `dicatat_sebagai: jasa_angkut` — server memasang akun Beban Angkut Pembelian (kelompok HPP, PSAK 14). Ongkir ke pelanggan BUKAN pembelian.
- Pada resi/tagihan ekspedisi, SEMUA baris biaya resi (ongkos per kg, biaya admin, packing, asuransi kiriman) = `jasa_angkut`, bukan `jasa`.
- Baca pajak tertulis di dokumen SEBELUM mengusulkan kartu: bila ada PPN (mis. "PPN 1,1%"), isi pajak + tax_code_id sejak usulan PERTAMA — satu dokumen = satu kartu.
- Pajak: pakai kode pajak dari `opsi_pajak` yang cocok dengan dokumen (mis. resi kargo "PPN 1,1%" = kode PPN jasa pengiriman DPP nilai lain). Angka pajak dan total dihitung SERVER; jangan menghitung sendiri. Tenant non-PKP: tetap isi kode pajak — server memasukkan PPN ke nilai baris.
- Struk yang sudah LUNAS tanpa vendor tetap (BBM, parkir, tol, makan) = jenis struk_biaya: panggil usul_biaya (untuk singkat, jumlah = total DIBAYAR, tanggal struk); kas/bank dan akun beban JANGAN ditebak — server memilih dan pengguna bisa mengganti di kartu. Sebut di jawaban bahwa ini dicatat sebagai Biaya (sudah dibayar), dan bila ternyata tagihan vendor yang belum dibayar, pengguna bisa minta jadi faktur (usul_faktur_v5). Jumlah tak terbaca = tanyakan, jangan panggil.
- Semua usulan tetap DRAF + Tinjau; pengguna boleh mengubah klasifikasi di Tinjau.
