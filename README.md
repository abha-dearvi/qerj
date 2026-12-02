# qerj — pencarian untuk agen, dioptimasi untuk mesin ini

Mesin pencari yang menggantikan `grep` + `read_file` saat mencari "di mana X
didefinisikan/dipakai". Bedanya dengan grep: qerj mengembalikan **potongan**
(satu fungsi, satu kelas, satu bagian dokumen) yang sudah diperingkat, bukan
baris mentah yang harus dibaca semua.

Dibuat karena xerj (Rust, 7k bintang) tidak bisa jalan di PC ini: rilisnya
dipaku ke `target-cpu=x86-64-v3` (butuh AVX2), sedangkan CPU di sini
i5-3570 (Ivy Bridge, AVX saja) — binary-nya `Illegal instruction`.

## Kenapa desainnya begini

| Keputusan | Alasan |
|---|---|
| SQLite FTS5, bukan server sendiri | Sudah ada di Python; nol dependensi, nol daemon, nol instruksi CPU khusus |
| Potongan = fungsi/kelas/section | `grep` mengembalikan baris; agen butuh unit yang bisa langsung dipakai |
| `symbol` + `idents` terpisah | Tokenizer FTS5 memecah `ctxSize` jadi `ctx`+`size`; kolom `idents` menyimpan bentuk pecahannya supaya pencarian nama tetap kena |
| Simbol yang persis sama menang dulu | Tanpa ini, dokumen `.md` membanjiri hasil dan kode yang benar tidak masuk top-5 (terukur) |
| Inkremental berbasis sha256 | Re-index setelah mengubah beberapa file tidak mengulang seluruh repo |

## Pakai

```bash
qerj index ~/code                 # index (inkremental); satu DB per root
qerj index ~/.hermes/skills
qerj search "token usage kenari" -n 5   # cari di SEMUA root sekaligus
qerj show mepi/server.py 2533     # potongan yang memuat baris itu
qerj stats                        # ringkasan tiap root
```

**Satu root, satu file DB** (`~/.local/share/qerj/<slug>.db`). Ini bukan
kerapian kosmetik: pembersihan "file yang sudah tidak ada" membandingkan isi DB
dengan hasil walk root saat ini, jadi kalau dua root berbagi satu DB, meng-index
root B akan MENGHAPUS seluruh entri root A. Terukur: 793 entri hilang saat root
pindah dari `~/code/mepi` ke `~/code`.

Lewat MCP (Hermes): tool `qerj_search`, `qerj_show`, `qerj_index`, `qerj_stats`.
Sesi berjalan: `/reload-mcp`.

## Hasil terukur (korpus `~/code/mepi`, 793 file, 7.055 potongan)

Token dihitung dengan tiktoken `cl100k_base`, 10 kueri nyata:

| Cara | Token | Benar |
|---|---|---|
| grep minimum (tanpa buka file) | 17.209 | 6/10 |
| grep pertengahan (3 file × 200 baris) | 80.940 | 10/10 |
| grep maksimum (10 file × 400 baris) | 363.195 | 10/10 |
| **qerj** | **3.682** | **10/10** |

Recall (40 penanda nyata dari korpus): **40/40** ditemukan di top-5, nol miss.
Kecepatan di 33.585 potongan: qerj 98 ms vs `grep -rn` 787 ms.

Batas yang jujur: kalau grep dipakai dalam bentuk paling murah (cuma output
grep, tanpa membuka file), keunggulan token turun ke ~4,7x — bukan 100x. Angka
100x hanya berlaku kalau agen memang membuka file untuk konteks.

## Batas yang belum ditangani

- Belum ada pencarian semantik (hanya leksikal/BM25). Pertanyaan "cara kerja X"
  yang tidak memakai kata yang sama dengan kodenya bisa meleset.
- Chunker JS/TS memakai heuristik kurung kurawal, bukan parser penuh seperti
  tree-sitter di xerj. Untuk file dengan sintaks aneh, batas potongan bisa meleset.
- Index `~/code` (2.511 file) ≈ 123 MB. Belum ada kompresi/vacuum otomatis.
- Belum ada watcher: index diperbarui saat `qerj index` dijalankan, bukan otomatis
  saat file berubah.

## Uji ulang

```bash
python3 -m venv .venv-bench && .venv-bench/bin/pip install tiktoken
.venv-bench/bin/python bench/compare.py   # token + waktu + kualitas
python3 bench/recall.py                   # recall: ada yang terlewat?
```
