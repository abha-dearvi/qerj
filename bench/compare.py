#!/usr/bin/env python3
"""Benchmark qerj vs grep — yang diukur: TOKEN yang harus dibaca agen, waktu, kualitas.

Token diukur dengan tokenizer nyata kalau tersedia (tiktoken), kalau tidak pakai
pendekatan karakter/4 (dinyatakan di output supaya tidak dikira presisi).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from qerj.core import search, index_path  # noqa: E402
from qerj.core import search_many, hit_line  # noqa: E402

ROOT = Path.home() / "code" / "mepi"

# Pertanyaan nyata yang biasa muncul waktu kerja di repo ini.
CASES = [
    ("token usage kenari", "di mana panel kuota Kenari mengambil data"),
    ("_get_token_usage", "fungsi pengambil data token usage"),
    ("pump stream client gone", "fungsi yang meneruskan stream ke klien"),
    ("tavily proxy api key", "endpoint proxy pencarian Tavily"),
    ("service worker cache", "versi cache service worker"),
    ("schedule weekly topics", "struktur jadwal pelajaran"),
    ("provider apiKey encrypt", "enkripsi API key provider"),
    ("local config get set", "endpoint konfigurasi lokal"),
    ("drop fix retry stream", "penanganan stream yang putus"),
    ("memories behavior fact", "penyimpanan memori MEPI"),
]

try:
    import tiktoken
    _enc = tiktoken.get_encoding("cl100k_base")
    def count_tokens(s: str) -> int:
        return len(_enc.encode(s))
    TOKEN_METHOD = "tiktoken cl100k_base"
except Exception:
    def count_tokens(s: str) -> int:
        return max(1, round(len(s) / 4))
    TOKEN_METHOD = "aproksimasi chars/4 (tiktoken tidak tersedia)"


def run(cmd: list[str], timeout: int = 120) -> tuple[str, float]:
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout, time.time() - t0


def grep_baseline(term: str, max_files: int = 10) -> tuple[str, float, int]:
    """Perilaku agen nyata dengan grep: cari, lalu BACA file yang kena.

    Grep diberi kesempatan yang SAMA: kata kunci multi-kata dijalankan sebagai OR
    (bentuk yang wajar dipakai orang), bukan frasa utuh yang mustahil cocok.
    Yang diukur adalah yang harus dibaca agen: baris grep + isi file yang kena.
    """
    words = [w for w in re.split(r"\s+", term.strip()) if w]
    # JANGAN re.escape lalu join dengan '|': re.escape('|') = '\\|' sehingga polanya
    # jadi literal, bukan OR — grep balas nol hasil dan perbandingannya menipu.
    pattern = "|".join(words) if len(words) > 1 else term
    out, dt = run([
        "grep", "-rn", "-E", "--binary-files=without-match",
        "--include=*.py", "--include=*.js", "--include=*.md",
        "--exclude-dir=node_modules", "--exclude-dir=.git",
        pattern, str(ROOT),
    ])
    hits = [l for l in out.splitlines() if l.strip()]
    files = []
    for line in hits:
        p = line.split(":", 1)[0]
        if p not in files:
            files.append(p)

    def payload(maxf: int, max_lines: int) -> str:
        parts = ["## grep: " + term, f"({len(hits)} baris cocok di {len(files)} file)"]
        parts.extend(hits[:60])
        for p in files[:maxf]:
            try:
                txt = Path(p).read_text(errors="replace").splitlines()
            except OSError:
                continue
            parts.append(f"\n### {p}")
            parts.extend(txt[:max_lines])
        return "\n".join(parts)

    # tiga bentuk pemakaian grep yang nyata, supaya angkanya tidak bergantung
    # pada satu asumsi "agen membaca 10 file penuh"
    return {
        "grep_min": payload(0, 0),        # cuma output grep, tanpa buka file
        "grep_mid": payload(3, 200),      # baca 3 file teratas, 200 baris
        "grep_max": payload(max_files, 400),
    }, dt, len(files)


def qerj_side(term: str, limit: int = 8) -> tuple[str, float]:
    t0 = time.time()
    hits = search_many(term, limit=limit)
    dt = time.time() - t0
    lines = [f"## qerj: {term}"]
    for h in hits:
        lines.append(hit_line(h) + f" skor {h.score:.2f}")
        lines.append(f"  {h.snippet}")
    return "\n".join(lines), dt


def quality(text: str, expect_paths: list[str], expect_syms: list[str]) -> tuple[bool, str]:
    """Benar kalau hasil menyebut file yang relevan ATAU simbol yang relevan."""
    low = text.lower()
    hit_paths = [p for p in expect_paths if p.lower() in low]
    hit_syms = [s for s in expect_syms if s.lower() in low]
    ok = bool(hit_paths or hit_syms)
    return ok, f"path={hit_paths or '-'} symbol={hit_syms or '-'}"


# jawaban benar yang sudah kita tahu dari kerja nyata di repo ini
EXPECT = {
    "token usage kenari": (["server.py", "token-usage.js"], ["_get_token_usage"]),
    "_get_token_usage": (["server.py"], ["_get_token_usage"]),
    "pump stream client gone": (["server.py"], ["_pump_stream"]),
    "tavily proxy api key": (["server.py", "local.json"], ["_tavily_proxy"]),
    "service worker cache": (["service-worker.js"], ["CACHE"]),
    "schedule weekly topics": (["server.py"], ["weeklyTopics"]),
    "provider apiKey encrypt": (["server.py"], ["_encrypt_key"]),
    "local config get set": (["server.py"], ["_get_local_config"]),
    "drop fix retry stream": (["chat.js"], ["dropfix", "canRetryDroppedStream"]),
    "memories behavior fact": (["server.py", "memories.json"], ["memories"]),
}


def main() -> int:
    print(f"korpus : {ROOT}")
    print(f"token  : {TOKEN_METHOD}\n")
    rows = []
    for term, desc in CASES:
        ep, es = EXPECT[term]
        g_variants, g_dt, nfiles = grep_baseline(term)
        q_txt, q_dt = qerj_side(term)
        q_ok, q_why = quality(q_txt, ep, es)
        row = {
            "query": term, "desc": desc,
            "grep_s": round(g_dt, 3), "grep_files": nfiles,
            "qerj_tokens": count_tokens(q_txt), "qerj_s": round(q_dt, 3),
            "qerj_ok": q_ok, "qerj_why": q_why,
        }
        for k, v in g_variants.items():
            row[f"{k}_tokens"] = count_tokens(v)
            row[f"{k}_ok"], row[f"{k}_why"] = quality(v, ep, es)
        rows.append(row)
        r = rows[-1]
        print(f"{term:26} grep(min/mid/max) {r['grep_min_tokens']:>6,}/{r['grep_mid_tokens']:>6,}/"
              f"{r['grep_max_tokens']:>7,} tok | qerj {r['qerj_tokens']:>5,} tok "
              f"{r['qerj_s']:>6.3f}s {'OK' if q_ok else 'SALAH'}")

    print("\n== RINGKASAN ==")
    q_tot = sum(r["qerj_tokens"] for r in rows)
    for k, label in (("grep_min", "grep minimum (tanpa buka file)"),
                     ("grep_mid", "grep pertengahan (3 file x 200 baris)"),
                     ("grep_max", "grep maksimum (10 file x 400 baris)")):
        g_tot = sum(r[f"{k}_tokens"] for r in rows)
        g_ok = sum(1 for r in rows if r[f"{k}_ok"])
        print(f"{label:38} {g_tot:>8,} tok | benar {g_ok}/{len(rows)} | "
              f"qerj {100*(1-q_tot/g_tot):+.1f}% ({g_tot/q_tot:.1f}x)")
    print(f"{'qerj':38} {q_tot:>8,} tok | benar "
          f"{sum(1 for r in rows if r['qerj_ok'])}/{len(rows)} | "
          f"{sum(r['qerj_s'] for r in rows):.3f}s total")
    print(f"{'grep (waktu pencarian saja)':38} {'':>8}    | "
          f"{sum(r['grep_s'] for r in rows):.2f}s total")

    out = Path(__file__).resolve().parent / "last_run.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"method": TOKEN_METHOD, "rows": rows}, indent=2))
    print(f"\ndetail: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
