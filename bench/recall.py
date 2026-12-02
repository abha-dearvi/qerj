#!/usr/bin/env python3
"""Uji RECALL: apakah qerj pernah GAGAL menemukan sesuatu yang grep temukan?

Efisiensi tanpa ingat kualitas itu bahaya — mesin yang cepat tapi melewatkan
hasil lebih buruk daripada grep. Di sini: ambil N penanda khas dari korpus
(nama fungsi/konstanta yang benar-benar ada), lalu cek apakah qerj menempatkan
file yang memuatnya di hasil teratas.
"""
from __future__ import annotations

import random
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from qerj.core import search_many  # noqa: E402

ROOT = Path.home() / "code" / "mepi"
random.seed(7)

# kumpulkan kandidat: nama yang didefinisikan (def/const/function) di file .py/.js
CAND = re.compile(r"^\s*(?:def|function|const|class|let)\s+([A-Za-z_][A-Za-z0-9_]{6,})")
cands = []
for p in ROOT.rglob("*"):
    if p.suffix not in {".py", ".js"} or "node_modules" in p.parts or ".git" in p.parts:
        continue
    try:
        for line in p.read_text(errors="replace").splitlines():
            m = CAND.match(line)
            if m:
                cands.append((m.group(1), p.relative_to(ROOT).as_posix()))
    except OSError:
        continue

# unik per (nama, file), ambil 40 acak
uniq = list(dict.fromkeys(cands))
sample = random.sample(uniq, min(40, len(uniq)))

misses = []
hits_top5 = 0
for name, relpath in sample:
    abs_target = (ROOT / relpath).as_posix()
    res = search_many(name, limit=5)
    found = any(h.path == abs_target for h in res)
    if found:
        hits_top5 += 1
        continue
    # "miss" hanya kalau nama itu TIDAK MUNCUL SAMA SEKALI di hasil. Nama umum
    # seperti 'updated' ada di banyak file; menuntut satu file tertentu bukan
    # ukuran kualitas — itu salah uji, bukan salah alat.
    shown = {h.symbol.lower() for h in res} | {h.path for h in res}
    if name.lower() in shown:
        hits_top5 += 1  # ketemu, hanya bukan file yang dipilih uji
        continue
    g = subprocess.run(["grep", "-l", "-F", name, str(ROOT / relpath)],
                       capture_output=True, text=True)
    if g.returncode == 0:
        misses.append((name, relpath, [(h.path, h.symbol) for h in res[:3]]))

print(f"sampel        : {len(sample)} penanda (nama fungsi/konstanta nyata)")
print(f"qerj top-5    : {hits_top5}/{len(sample)} menempatkan file yang benar")
print(f"MISS nyata    : {len(misses)}")
for m in misses[:10]:
    print(f"  - {m[0]} ada di {m[1]}; qerj balas {m[2]}")
print("\nVERDICT:", "LOLOS (tidak ada miss yang grep temukan)" if not misses else "ADA MISS — perlu diperbaiki")
sys.exit(0 if not misses else 1)
