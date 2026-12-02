"""qerj core — index + search untuk agen, di atas SQLite FTS5.

Kenapa bukan grep: grep mengembalikan BARIS, jadi agen harus membaca semua baris
itu untuk tahu mana yang relevan. qerj memecah korpus jadi potongan bermakna
(satu fungsi, satu kelas, satu bagian markdown), mengindeksnya, lalu
mengembalikan potongan TERPERINGKAT saja — path + rentang baris + kutipan pendek.

Kenapa SQLite FTS5: sudah ada di Python (nol dependensi), nol instruksi CPU
khusus (PC ini Ivy Bridge, tanpa AVX2), dan index-nya satu file yang bisa
dipindah. Tidak ada server yang harus hidup.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import time

from .chunk_js import chunk_js
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS files (
  path       TEXT PRIMARY KEY,
  mtime      REAL NOT NULL,
  size       INTEGER NOT NULL,
  sha        TEXT NOT NULL,
  chunks     INTEGER NOT NULL DEFAULT 0,
  indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
  id         INTEGER PRIMARY KEY,
  path       TEXT NOT NULL,
  start_line INTEGER NOT NULL,
  end_line   INTEGER NOT NULL,
  kind       TEXT NOT NULL,
  symbol     TEXT NOT NULL DEFAULT '',
  idents     TEXT NOT NULL DEFAULT '',
  text       TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  text, path, symbol, idents,
  content='chunks', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, text, path, symbol, idents)
  VALUES (new.id, new.text, new.path, new.symbol, new.idents);
END;

CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text, path, symbol, idents)
  VALUES ('delete', old.id, old.text, old.path, old.symbol, old.idents);
END;

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Re-index menghapus potongan lama SATU FILE sekaligus (`DELETE FROM chunks
-- WHERE path = ?`). Tanpa index ini itu pemindaian SELURUH tabel. Terukur
-- 07-11-2026 di DB 405.686 baris: 0,68 detik per file (SCAN chunks) vs 0,001
-- detik dengan index (SEARCH ... COVERING INDEX), 1.134x. Artinya re-index
-- 5.931 file yang berubah butuh ~1 jam hanya untuk menghapus.
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
"""

# Ekstensi yang diindeks. Sengaja tidak memakai "semua file": korpus campuran
# (gambar, biner, node_modules) bikin index membengkak tanpa menambah jawaban.
TEXT_EXT = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".rs", ".go", ".java",
    ".c", ".h", ".cpp", ".hpp", ".sh", ".bash", ".zsh", ".sql", ".css", ".html",
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
}
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", "target", ".cache", ".mypy_cache", ".pytest_cache", "site-packages",
    "vendor", ".tox", "coverage", ".idea", ".vscode",
    # Hasil build yang namanya TIDAK persis "dist"/"build", jadi lolos dari
    # daftar di atas. Terukur 07-11-2026 di hermes-agent: 1.031 file di dua
    # folder ini menyumbang 2.670 MB dari total 2.885 MB teks di DB (93%),
    # karena bundel minified menaruh ribuan unit di SATU baris sehingga
    # ribuan chunk berisi teks yang sama. Isinya nama simbol hasil minify
    # (`e`, `t`, `n`), jadi tidak ada nilai cari sama sekali.
    "dist-webapp", "web_dist",
}
MAX_FILE_BYTES = 2_000_000   # 2 MB: di atas ini hampir selalu data, bukan kode
MAX_CHUNK_LINES = 120        # potongan lebih panjang dari ini dipecah
MAX_CHUNK_CHARS = 20_000     # batas KARAKTER per potongan. MAX_CHUNK_LINES saja
# tidak cukup: file minified punya SATU baris sepanjang ratusan KB, dan
# `_split_long` tidak bisa memotong per baris. Terukur 07-11-2026: 31.106 chunk
# (7,7% baris) berisi 2.432 MB (84% byte) karena teksnya >20 KB.
DEDUPE_MIN_CHARS = 2_000     # body >= ini baru didedupe dalam satu file (lihat chunk_file)

# Skor yang dipakai `search()` untuk menandai simbol cocok PERSIS. Nilainya
# konstanta, bukan bagian skala BM25 — lihat `search_many` soal kenapa itu
# masalah dan bagaimana diturunkan ke skala tiap root.
_EXACT_SENTINEL = 999.0
_EXACT_BOOST = 1.5           # exact menang atas BM25 terbaik, tidak menghapus sisanya
_SUBSTR_SENTINEL = 500.0     # penanda hasil fallback substring (LIKE)
_SUBSTR_FACTOR = 0.8         # substring: sinyal nyata, tapi lebih lemah dari token penuh

# Potongan markdown ('section') diberi penalti saat kueri bersifat DESKRIPTIF.
# Alasannya terukur: untuk 'token usage kenari' dan 'memories behavior fact',
# hasilnya dikuasai tiket dan CHANGELOG (5/8 dan 8/8 section) yang mengulang
# kata kueri, sementara kode yang benar-benar menjawab tidak masuk top-8.
# Kueri nama simbol TIDAK kena penalti — di situ kode memang sudah menang.
_SECTION_FACTOR = 0.6

# Duplikat: `~/code` berisi tiga salinan repo yang SAMA (mepi, mepi-refactor,
# mepi-cutover-test — sha256 isinya identik). Terukur 17-10: 54.4% chunk di
# root `code` adalah duplikat, dan untuk kueri 'token usage kenari' delapan
# dari sembilan slot teratas diisi tiga salinan file yang sama. Agen tidak
# butuh tiga jawaban identik; dia butuh satu, plus keragaman.
_DEDUP = True
MIN_CHUNK_CHARS = 24         # buang potongan sepele (import tunggal, "}")
SNIPPET_CHARS = 200


@dataclass
class Hit:
    path: str
    start_line: int
    end_line: int
    kind: str
    symbol: str
    score: float
    snippet: str
    root: str = ""        # nama DB asal (untuk hasil search_many)
    raw_score: float = 0.0  # skor mentah sebelum dinormalisasi

    def as_dict(self) -> dict:
        out = {
            "path": self.path, "start_line": self.start_line, "end_line": self.end_line,
            "kind": self.kind, "symbol": self.symbol,
            "score": round(self.score, 4), "snippet": self.snippet,
        }
        if self.root:
            out["root"] = self.root
        return out


# ── chunking ────────────────────────────────────────────────────────────────
# Tujuan: satu potongan = satu unit yang bisa langsung dipakai (fungsi, kelas,
# bagian dokumen). Ini yang membedakan "retrieve a function" dari "retrieve a line".

def _split_long(start: int, end: int, max_lines: int = MAX_CHUNK_LINES):
    """Pecah rentang panjang jadi beberapa rentang; baris terakhir tiap potongan
    diulang sebagai konteks supaya pembacaan tidak kehilangan sambungan."""
    if end - start + 1 <= max_lines:
        yield start, end
        return
    cur = start
    while cur <= end:
        stop = min(cur + max_lines - 1, end)
        yield cur, stop
        if stop == end:
            break
        cur = stop  # ulang satu baris


def _chunk_python(text: str, lines: list[str]):
    """Pakai AST: dapat batas fungsi/kelas yang PERSIS, bukan tebakan indentasi."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            end = getattr(node, "end_lineno", None) or node.lineno
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            for s, e in _split_long(start, end):
                out.append((s, e, kind, node.name))
    return out


# SETIAP deklarasi bernama adalah simbol yang dicari agen — bukan cuma fungsi.
# Terukur: chunker lama (yang hanya menangkap 'const x = function/(') melewatkan
# `const ctxSize = Number(...)`, sehingga 5/40 penanda nyata tidak bisa ditemukan
# lewat pencarian simbol.
_JS_DECL = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function\s*\*?\s*(?P<fn>[A-Za-z_$][\w$]*)"
    r"|class\s+(?P<cls>[A-Za-z_$][\w$]*)"
    r"|(?:const|let|var)\s+(?P<var>[A-Za-z_$][\w$]*)\s*=)"
)


def split_ident(name: str) -> list[str]:
    """ctxSize -> ['ctx', 'Size']; ICON_TRASH -> ['ICON', 'TRASH'].

    Kenapa perlu: tokenizer FTS5 memecah di batas huruf besar/kecil, jadi
    'ctxSize' terindeks sebagai 'ctx' + 'size' dan pencarian literal 'ctxSize'
    TIDAK cocok. Terukur: 6 dari 40 penanda nyata gagal ditemukan karena ini.
    Solusinya menyimpan bentuk pecahan di kolom terpisah, bukan mengubah
    tokenizer (yang akan merusak pencarian prosa).
    """
    parts = re.split(r"[_\W]+", name)
    out = []
    for p in parts:
        if not p:
            continue
        out.extend(re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", p))
    return [p for p in out if p]


_IDENT_IN_TEXT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
MAX_IDENTS = 220


def chunk_idents(body: str, symbol: str) -> str:
    """Bentuk pecahan dari identifier yang MUNCUL di potongan, bukan cuma namanya.

    Alasan terukur: tokenizer FTS5 memecah di batas huruf besar, jadi 'ctxSize'
    terindeks 'ctx'+'size' dan pencarian literalnya gagal walau teksnya ada.
    Kolom ini menyimpan 'ctx Size' supaya pencarian identifier tetap kena.
    """
    names = [symbol] if symbol else []
    names.extend(_IDENT_IN_TEXT.findall(body)[:MAX_IDENTS])
    parts = []
    seen = set()
    for n in names:
        for q in split_ident(n):
            if q not in seen:
                seen.add(q)
                parts.append(q)
    return " ".join(parts)


def _brace_end(lines: list[str], start: int) -> int:
    """Cari akhir blok dengan menghitung { } sambil melewati string dan komentar.
    Heuristik, tapi jauh lebih baik daripada 'sampai baris kosong'."""
    depth = 0
    seen = False
    in_block_comment = False
    for i in range(start, min(len(lines), start + 4000)):
        line = lines[i]
        j = 0
        in_str = None
        while j < len(line):
            ch = line[j]
            nxt = line[j + 1] if j + 1 < len(line) else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    j += 2
                    continue
                j += 1
                continue
            if in_str:
                if ch == "\\":
                    j += 2
                    continue
                if ch == in_str:
                    in_str = None
                j += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                j += 2
                continue
            if ch in "\"'`":
                in_str = ch
                j += 1
                continue
            if ch == "{":
                depth += 1
                seen = True
            elif ch == "}":
                depth -= 1
                if seen and depth <= 0:
                    return i
            j += 1
    return min(len(lines) - 1, start + MAX_CHUNK_LINES - 1)


def _chunk_braces(lines: list[str]):
    out = []
    for i, line in enumerate(lines):
        m = _JS_DECL.match(line)
        if not m:
            continue
        sym = m.group("fn") or m.group("cls") or m.group("var") or ""
        if not sym:
            continue
        if m.group("cls"):
            kind = "class"
        elif m.group("fn"):
            kind = "function"
        else:
            # const/let/var: fungsi kalau nilainya fungsi, selain itu 'const'
            kind = "function" if re.search(r"=\s*(?:async\s*)?(?:function|\()", line) else "const"
        end = _brace_end(lines, i)
        if end <= i:
            # satu baris (mis. `const isToday = base === todayStr();`)
            out.append((i + 1, i + 1, kind, sym))
            continue
        for s, e in _split_long(i + 1, end + 1):
            out.append((s, e, kind, sym))
    return out


def _chunk_markdown(lines: list[str]):
    """Satu bagian = satu heading sampai heading berikutnya. Bagian >60 baris
    dipecah supaya kutipannya tetap pendek."""
    heads = [(i, ln.lstrip("#").strip()) for i, ln in enumerate(lines) if re.match(r"^#{1,6}\s", ln)]
    out = []
    if not heads:
        for s, e in _split_long(1, len(lines)):
            out.append((s, e, "text", ""))
        return out
    for n, (i, title) in enumerate(heads):
        end = (heads[n + 1][0] - 1) if n + 1 < len(heads) else len(lines) - 1
        for s, e in _split_long(i + 1, end + 1, 60):
            out.append((s, e, "section", title[:80]))
    return out


def _chunk_fallback(lines: list[str]):
    return [(s, e, "text", "") for s, e in _split_long(1, len(lines), 60)]


def chunk_file(path: Path, text: str):
    lines = text.splitlines()
    if not lines:
        return []
    suffix = path.suffix.lower()
    chunks = None
    if suffix == ".py":
        chunks = _chunk_python(text, lines)
    elif suffix in {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}:
        # tree-sitter dulu: batas PERSIS dari AST, jadi method class ikut jadi
        # simbol (heuristik brace 0/20) dan chunk tidak mulai di tengah fungsi.
        # None = gagal parse / paket tidak terpasang -> pakai heuristik lama.
        chunks = chunk_js(text, suffix)
        if not chunks:
            chunks = _chunk_braces(lines)
    elif suffix in {".rs", ".go", ".java", ".c", ".h", ".cpp", ".hpp"}:
        chunks = _chunk_braces(lines)
    elif suffix == ".md":
        chunks = _chunk_markdown(lines)
    if not chunks:
        chunks = _chunk_fallback(lines)

    out = []
    dilihat = set()
    for start, end, kind, symbol in chunks:
        if start < 1:
            start = 1
        body = "\n".join(lines[start - 1:end])
        if len(body.strip()) < MIN_CHUNK_CHARS:
            continue
        if len(body) > MAX_CHUNK_CHARS:
            body = body[:MAX_CHUNK_CHARS]
        # File bundel/minified menaruh ribuan unit di SATU baris, jadi ribuan
        # unit memetakan ke baris yang SAMA dan body-nya identik. Terukur
        # 07-11-2026: satu bundle 3.854 chunk tapi cuma 22 teks unik (232 MB
        # untuk satu file).
        #
        # AMBANG 2.000 char: dedupe tanpa ambang ikut membuang simbol ASLI yang
        # kebetulan isinya sama — terukur di test_tui_gateway_server.py, 286
        # chunk hilang (class `_Timer` kedua, `_Supervisor`, dst) dan di
        # main.ts 90 chunk. Yang bikin bengkak cuma body raksasa, jadi hanya
        # itu yang didedupe; potongan kecil tetap disimpan semua.
        if len(body) >= DEDUPE_MIN_CHARS:
            if body in dilihat:
                continue
            dilihat.add(body)
        out.append((start, end, kind, symbol, body))
    return out


# ── index ───────────────────────────────────────────────────────────────────

def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=30)
    con.executescript(SCHEMA)
    return con


def _iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            p = Path(dirpath) / name
            if p.suffix.lower() not in TEXT_EXT:
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield p


def db_for_root(root: Path, base: Path | None = None) -> Path:
    from . import DEFAULT_DB as _DEFAULT
    """Satu DB per root.

    Kenapa wajib: pembersihan "file yang sudah tidak ada" membandingkan isi DB
    dengan hasil walk root saat ini. Kalau dua root berbeda memakai DB yang sama,
    meng-index root B akan MENGHAPUS seluruh entri root A (terukur: 793 entri
    hilang saat root pindah dari ~/code/mepi ke ~/code). Satu root, satu file DB.
    """
    root = root.resolve()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(root)).strip("-").lower()[:80] or "root"
    base = base or (_DEFAULT.parent)
    return Path(base) / f"{slug}.db"


def index_path(root: Path, db_path: Path, *, force: bool = False, quiet: bool = True) -> dict:
    """Index (atau re-index) satu folder. Inkremental: file yang isinya identik
    dilewati tanpa di-parse ulang."""
    root = root.resolve()
    con = connect(db_path)
    t0 = time.time()
    stats = {"root": str(root), "files_seen": 0, "files_indexed": 0,
             "files_skipped": 0, "files_removed": 0, "chunks": 0, "errors": 0,
             "seconds": 0.0}

    known = {r[0]: r[1] for r in con.execute("SELECT path, sha FROM files")}
    seen = set()

    for p in _iter_files(root):
        rel = str(p.relative_to(root))
        seen.add(rel)
        stats["files_seen"] += 1
        try:
            raw = p.read_bytes()
        except OSError:
            stats["errors"] += 1
            continue
        sha = hashlib.sha256(raw).hexdigest()
        if not force and known.get(rel) == sha:
            stats["files_skipped"] += 1
            continue
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            stats["errors"] += 1
            continue

        rows = chunk_file(p, text)
        with con:  # satu transaksi per file: index selalu konsisten
            con.execute("DELETE FROM chunks WHERE path = ?", (rel,))
            con.executemany(
                "INSERT INTO chunks(path, start_line, end_line, kind, symbol, idents, text)"
                " VALUES (?,?,?,?,?,?,?)",
                [(rel, s, e, k, sym,
                  " ".join(split_ident(sym)) if sym else "",
                  body) for s, e, k, sym, body in rows],
            )
            con.execute(
                "INSERT INTO files(path, mtime, size, sha, chunks, indexed_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size,"
                " sha=excluded.sha, chunks=excluded.chunks, indexed_at=excluded.indexed_at",
                (rel, p.stat().st_mtime, len(raw), sha, len(rows), time.time()),
            )
        stats["files_indexed"] += 1
        stats["chunks"] += len(rows)

    # file yang sudah tidak ada: bersihkan supaya hasil tidak menunjuk hantu
    for rel in set(known) - seen:
        with con:
            con.execute("DELETE FROM chunks WHERE path = ?", (rel,))
            con.execute("DELETE FROM files WHERE path = ?", (rel,))
        stats["files_removed"] += 1

    with con:
        con.execute("INSERT INTO meta(key,value) VALUES('last_index_at',?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(int(time.time())),))
        con.execute("INSERT INTO meta(key,value) VALUES('root',?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(root),))
        # Penanda chunker: 'ast' kalau tree-sitter aktif, 'heuristik' kalau
        # tidak. Ini BUKAN hiasan. Venv yang hilang membuat bundel minified
        # dipecah 1.250 potongan, bukan 58.609, tanpa satu pun error — isi
        # index berubah drastis dan tidak ada yang tahu. Dengan penanda ini,
        # `qerj stats` menunjukkan penurunannya.
        from .chunk_js import TERSEDIA as _ts
        con.execute("INSERT INTO meta(key,value) VALUES('chunker',?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ("ast" if _ts else "heuristik",))
    stats["seconds"] = round(time.time() - t0, 2)
    con.close()
    if not quiet:
        print(json.dumps(stats, ensure_ascii=False))
    return stats


# ── search ──────────────────────────────────────────────────────────────────

def _snippet(body: str, terms: list[str], limit: int = SNIPPET_CHARS) -> str:
    """Kutipan = baris pertama yang memuat salah satu kata kunci, dipotong.
    Bukan seluruh potongan: yang dibaca agen cuma bagian yang relevan."""
    low_terms = [t.lower() for t in terms if t]
    best = None
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if any(t in low for t in low_terms):
            best = s
            break
    if best is None:
        best = next((l.strip() for l in body.splitlines() if l.strip()), "")
    return best[:limit] + ("…" if len(best) > limit else "")


def _fts_query(q: str) -> str:
    """Query pengguna -> ekspresi FTS5 yang aman.

    - Sudah memakai sintaks FTS5 (AND/OR/NOT/NEAR, tanda kutip, kolom) -> teruskan.
    - Selain itu: pecah jadi kata, buang karakter yang punya arti khusus.
    """
    if re.search(r"\b(AND|OR|NOT|NEAR)\b|\"|:", q):
        return q
    words = re.findall(r"[\w./-]+", q, flags=re.UNICODE)
    words = [w for w in words if len(w) > 1]
    if not words:
        return ""
    # tiap kata jadi prefix query: "act" cocok dengan "activity", "action"
    return " ".join(f'"{w}"*' if len(w) > 3 else f'"{w}"' for w in words)


def search(db_path: Path, q: str, *, limit: int = 8, path_glob: str | None = None,
           kind: str | None = None, context: bool = False) -> list[Hit]:
    con = connect(db_path)
    expr = _fts_query(q)
    if not expr:
        con.close()
        return []

    where = ["chunks_fts MATCH ?"]
    params: list = [expr]
    if path_glob:
        where.append("chunks.path GLOB ?")
        params.append(path_glob)
    if kind:
        where.append("chunks.kind = ?")
        params.append(kind)

    sql = (
        "SELECT chunks.path, chunks.start_line, chunks.end_line, chunks.kind,"
        "       chunks.symbol, chunks.text,"
        "       bm25(chunks_fts, 1.0, 0.35, 6.0, 4.0) AS score"
        "  FROM chunks_fts JOIN chunks ON chunks.id = chunks_fts.rowid"
        " WHERE " + " AND ".join(where) +
        " ORDER BY score LIMIT ?"
    )
    params.append(limit)
    rows = con.execute(sql, params).fetchall()

    # Fallback OR: query banyak kata sering tidak ketemu semua sekaligus.
    # Satu percobaan tambahan jauh lebih murah daripada agen mengulang sendiri.
    if not rows and " " in expr and not re.search(r"\b(AND|OR|NOT|NEAR)\b", expr):
        or_expr = " OR ".join(expr.split(" "))
        params2 = [or_expr] + params[1:]
        rows = con.execute(sql, params2).fetchall()

    # Fallback terakhir untuk identifier: cocokkan ke kolom idents yang menyimpan
    # bentuk pecahan (ctxSize -> 'ctx Size'). Tanpa ini, pencarian nama variabel
    # camelCase bisa kosong padahal teksnya ada — 6/40 miss terukur.
    #
    # CATATAN PENTING: fallback ini bisa mengembalikan hasil yang TIDAK memuat
    # teks kueri, karena 'ctxSize' dipecah jadi 'ctx' + 'Size' dan keduanya
    # dicocokkan TERPISAH. Terukur: 'agentMo' balik file JSON yang sama sekali
    # tidak memuat 'agentMo'. Karena itu hasil jalur ini ditandai, supaya
    # fallback substring di bawah tahu dia boleh menggantinya.
    dari_idents = False
    if not rows:
        parts = split_ident(q.strip())
        if len(parts) > 1:
            id_expr = " AND ".join(f'"{p}"' for p in parts)
            rows = con.execute(sql, [id_expr] + params[1:]).fetchall()
            dari_idents = bool(rows)

    # Kueri identifier: NAMA SIMBOL yang persis sama harus menang, bukan kalah
    # oleh dokumen prosa yang menyebut kata itu berkali-kali. Tanpa ini, cari
    # 'ctxSize' mengembalikan .md dan kode yang benar tidak masuk top-5.
    if not re.search(r"\b(AND|OR|NOT|NEAR)\b|\"", q):
        exact_sql = (
            "SELECT chunks.path, chunks.start_line, chunks.end_line, chunks.kind,"
            "       chunks.symbol, chunks.text, -1000.0 AS score"
            "  FROM chunks WHERE chunks.symbol = ? COLLATE NOCASE"
        )
        extra_params: list = [q.strip()]
        if path_glob:
            exact_sql += " AND chunks.path GLOB ?"
            extra_params.append(path_glob)
        if kind:
            exact_sql += " AND chunks.kind = ?"
            extra_params.append(kind)
        exact = con.execute(exact_sql + " LIMIT ?", extra_params + [limit]).fetchall()

        # tahap 2: bentuk pecahan (ctxSize -> ctx Size) untuk simbol yang
        # tokenizer-nya memecah nama, tetap didahulukan atas prosa.
        ident = []
        parts = split_ident(q.strip())
        if len(parts) > 1:
            id_expr = " AND ".join(f'"{p}"' for p in parts)
            ident = con.execute(sql, [id_expr] + params[1:]).fetchall()

        have: set = set()
        merged = []
        for r in exact + ident + rows:
            key = (r[0], r[1])
            if key in have:
                continue
            have.add(key)
            merged.append(r)
        rows = merged[:limit]

    # Fallback SUBSTRING: potongan yang jatuh di TENGAH kata.
    #
    # Tokenizer unicode61 memecah di batas kata, jadi 'andle_client' (dari
    # '_handle_client') tidak pernah ketemu — terukur 0/30 potongan tengah-kata.
    # Trigram FTS5 sempat dipertimbangkan dan DITOLAK: cuma 8/30 ketemu (dia
    # memotong di batas 3 huruf, jadi substring yang melewati batas itu luput),
    # sementara ukuran DB membengkak 3.3x (10.7 MB -> 35.2 MB). LIKE %x% dapat
    # 27/30 dengan 72ms/kueri di semua root, tanpa menambah satu byte pun.
    #
    # Fallback SUBSTRING: potongan yang jatuh di TENGAH kata.
    #
    # Tokenizer unicode61 memecah di batas kata, jadi 'andle_client' (dari
    # '_handle_client') tidak pernah ketemu — terukur 0/30 potongan tengah-kata.
    # Trigram FTS5 sempat dipertimbangkan dan DITOLAK: cuma 8/30 ketemu (dia
    # memotong di batas 3 huruf, jadi substring yang melewati batas itu luput),
    # sementara ukuran DB membengkak 3.3x (10.7 MB -> 35.2 MB). LIKE %x% dapat
    # 27/30 dengan 72ms/kueri di semua root, tanpa menambah satu byte pun.
    #
    # KAPAN dia boleh menimpa hasil yang sudah ada? HANYA kalau hasil itu datang
    # dari fallback `idents` — jalur itu memang bisa mengembalikan berkas yang
    # tidak memuat teks kueri. Hasil dari FTS TIDAK PERNAH ditimpa: percobaan
    # dengan gerbang "teks kueri harus muncul di hasil" menjatuhkan recall
    # 40/40 -> 18/40, karena hasil FTS yang benar ikut dibuang hanya gara-gara
    # kata kuerinya terpecah di tengah identifier.
    if not re.search(r"\b(AND|OR|NOT|NEAR)\b", q):
        literal = q.strip().lower()
        if len(literal) >= 3 and (not rows or dari_idents):
            pat = "%" + literal.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            like_sql = (
                "SELECT chunks.path, chunks.start_line, chunks.end_line, chunks.kind,"
                "       chunks.symbol, chunks.text, ? AS score"
                "  FROM chunks WHERE chunks.text LIKE ? ESCAPE '\\'"
            )
            like_params: list = [-_SUBSTR_SENTINEL, pat]
            if path_glob:
                like_sql += " AND chunks.path GLOB ?"
                like_params.append(path_glob)
            if kind:
                like_sql += " AND chunks.kind = ?"
                like_params.append(kind)
            # Urutan: definisi kode dulu, dokumen belakang; lalu yang lebih padat.
            # Diukur atas 30 kasus substring: kode-dulu 24/30, padat-dulu 23/30,
            # tanpa urutan 20/30. 'section' = potongan markdown, jadi TIDAK ikut
            # diprioritaskan — kalau ikut, .md soal topik lain mengalahkan kode.
            like_sql += (
                " ORDER BY CASE WHEN chunks.kind IN ('function','class','const')"
                " THEN 0 ELSE 1 END,"
                " length(chunks.text) ASC, chunks.start_line ASC LIMIT ?"
            )
            rows = con.execute(like_sql, like_params + [limit]).fetchall()
            # Bawa PERINGKAT ke dalam skor. Kalau semua hasil LIKE diberi skor
            # sama, urutan yang disusun SQL di atas hancur begitu hasil digabung
            # antar-root — terukur 24/30 jadi 19/30. Tiap baris diberi selisih
            # kecil sesuai posisinya, jadi urutan SQL ikut terbawa.
            rows = [(r[0], r[1], r[2], r[3], r[4], r[5],
                     -(_SUBSTR_SENTINEL - i * 0.1)) for i, r in enumerate(rows)]

    terms = re.findall(r"[\w./-]+", q)
    # Konvensi tanda: SEMUA skor dibuat POSITIF dan makin besar = makin cocok.
    # bm25() FTS5 mengembalikan negatif, jadi dibalik; jalur exact memakai -1000
    # dan substring memakai -500 di SQL supaya hasil baliknya positif.
    # Jangan mengubah ini tanpa mengubah `_rerank` juga: di sana boost dihitung
    # `bm25_max * faktor`, dan dengan skor negatif hasilnya justru terbalik
    # (exact-match tenggelam) — sudah kejadian, recall 40/40 -> 31/40.
    hits = [Hit(path=r[0], start_line=r[1], end_line=r[2], kind=r[3], symbol=r[4],
                score=-float(r[6]), snippet=_snippet(r[5], terms)) for r in rows]
    con.close()
    return hits


def stats(db_path: Path) -> dict:
    con = connect(db_path)
    files = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    root = con.execute("SELECT value FROM meta WHERE key='root'").fetchone()
    last = con.execute("SELECT value FROM meta WHERE key='last_index_at'").fetchone()
    chunker = con.execute("SELECT value FROM meta WHERE key='chunker'").fetchone()
    size = db_path.stat().st_size if db_path.exists() else 0
    con.close()
    return {"files": files, "chunks": chunks, "db_bytes": size,
            "db_mb": round(size / 1e6, 2),
            "root": root[0] if root else None,
            "last_index_at": int(last[0]) if last else None,
            # Penanda chunker yang dipakai saat build terakhir. Terukur
            # 07-11-2026: kode yang sama di 1.031 file bundel menghasilkan
            # 1.250 potongan tanpa tree-sitter dan 58.609 dengan tree-sitter.
            # Artinya venv yang hilang mengubah isi index drastis TANPA error,
            # jadi status ini harus kelihatan, bukan diam-diam.
            "chunker": chunker[0] if chunker else "tidak dicatat"}


# ── banyak root ─────────────────────────────────────────────────────────────
# Satu DB per root (lihat db_for_root). Pencarian menggabungkan hasil dari
# semua DB yang ada, karena agen biasanya tidak peduli repo mana yang memuat
# jawabannya — dia cuma butuh potongan yang benar.

def list_dbs(base: Path | None = None) -> list[Path]:
    from . import DEFAULT_DB as _DEFAULT
    base = base or _DEFAULT.parent
    if not Path(base).is_dir():
        return []
    return sorted(p for p in Path(base).glob("*.db") if p.stat().st_size > 0)


def search_many(q: str, *, limit: int = 8, path_glob: str | None = None,
                kind: str | None = None, base: Path | None = None) -> list[Hit]:
    """Cari di semua DB root, gabung, ambil `limit` teratas.

    Skor BM25 antar-DB sebanding (terukur 17-10: min 2.2-3.9, max 8.2-9.6 di
    semua root), tapi exact-symbol-match memakai konstanta 1000 — angka absolut
    yang bukan bagian dari skala itu. Akibatnya satu root yang punya simbol
    persis menyapu seluruh root lain: terukur rasio skor teratas 110x-296x.

    Perbaikannya BUKAN normalisasi persentil. Sudah dicoba dan gagal: persentil
    membuang kekuatan kecocokan, sehingga hasil lemah (skor 1.5) seri dengan
    hasil kuat (skor 24.2) hanya karena sama-sama peringkat 1 di root-nya.
    Terukur: 'local config get set' kehilangan server.py dari top-8.

    Yang dipakai: exact-match diubah jadi boost RELATIF terhadap skor BM25
    teratas di root itu sendiri (`_EXACT_BOOST`). Skala BM25 tetap utuh, jadi
    hasil kuat tetap menang, dan exact tetap menang atas non-exact.
    """
    per_db: list[tuple[str, list[Hit]]] = []
    for db in list_dbs(base):
        try:
            # Ambil LEBIH BANYAK dari `limit` per root. Alasannya terukur:
            # hasil teratas sering didominasi duplikat (tiga salinan repo yang
            # sama) dan markdown, sehingga kandidat yang benar di posisi 7-14
            # sudah terbuang SEBELUM sempat digabung dan didedup. Memotong di
            # sini = membuang jawaban sebelum tahu ada duplikat.
            hits = search(db, q, limit=max(limit * 4, 24),
                          path_glob=path_glob, kind=kind)
        except Exception:
            continue  # satu DB rusak tidak boleh mematikan pencarian
        if hits:
            per_db.append((db.stem, hits))

    # Skala acuan untuk exact-match: skor BM25 teratas lintas root. Dipakai
    # sebagai cadangan kalau sebuah root HANYA berisi hasil exact-match,
    # sehingga tidak punya skor BM25 sendiri untuk dijadikan patokan.
    bm25_max = max((h.score for _, hits in per_db for h in hits
                    if h.score < _EXACT_SENTINEL), default=1.0)
    deskriptif = _deskriptif(q)

    merged: list[Hit] = []
    for name, hits in per_db:
        merged.extend(_rerank(name, hits, bm25_max, deskriptif))

    merged.sort(key=lambda h: -h.score)
    if _DEDUP:
        merged = _dedup(merged)
    return merged[:limit]


def _dedup(hits: list[Hit]) -> list[Hit]:
    """Buang hasil yang ISINYA sama dengan hasil yang sudah lebih tinggi.

    Kuncinya isi potongan (di-hash), bukan path: `~/code` berisi tiga salinan
    repo yang identik (mepi, mepi-refactor, mepi-cutover-test), jadi
    `CHANGELOG.md:2712` di ketiganya adalah jawaban yang SAMA PERSIS. Kunci
    (symbol, baris) tidak menangkapnya karena path-nya berbeda.

    Dua fungsi berbeda yang isinya kebetulan sama tetap layak muncul terpisah,
    jadi kuncinya (hash isi + symbol + baris): salinan file identik punya
    ketiganya sama, sedangkan fungsi berbeda punya symbol/baris berbeda.
    """
    seen: set[tuple[int, str, int]] = set()
    out: list[Hit] = []
    for h in hits:
        kunci = (hash(h.snippet), h.symbol, h.start_line)
        if kunci in seen:
            continue
        seen.add(kunci)
        out.append(h)
    return out


def _deskriptif(q: str) -> bool:
    """Kueri ini mencari NAMA atau mencari TOPIK?

    Nama simbol ditandai oleh: satu kata tanpa spasi, atau ada penanda kode
    (`_`, camelCase, titik, garis miring). Untuk kueri seperti itu, kode memang
    sudah menang dan penalti markdown tidak perlu — malah berisiko.

    Terukur 17-10: 'token usage kenari' dan 'memories behavior fact' dikuasai
    tiket/CHANGELOG (5/8 dan 8/8 section) sehingga kode yang menjawab tidak
    masuk top-8. Itu kueri deskriptif.
    """
    s = q.strip()
    if not s:
        return False
    if re.search(r"[_./\\]|[a-z][A-Z]", s):
        return False            # penanda identifier -> bukan deskriptif
    return len(s.split()) > 1


def _rerank(root: str, hits: list[Hit], bm25_max: float,
            deskriptif: bool = False) -> list[Hit]:
    """Turunkan konstanta exact-match ke skala BM25.

    Patokannya `bm25_max` LINTAS root, bukan skor teratas di root itu sendiri.
    Alasannya terukur: di root yang punya exact-match, hasil BM25-nya sudah
    tergeser keluar dari top-N, jadi yang tersisa cuma skor rendah (kasus nyata:
    sisa 2.63 padahal skala BM25 root lain 19.26). Memakai sisa itu membuat
    exact-match justru KALAH — `blobToDataUrl` hilang dari top-8.
    """
    boosted = bm25_max * _EXACT_BOOST
    substr = bm25_max * _SUBSTR_FACTOR

    for h in hits:
        h.root = root
        h.raw_score = h.score
        if h.score >= _SUBSTR_SENTINEL and h.score < _EXACT_SENTINEL:
            h.score = substr
        elif h.score >= _EXACT_SENTINEL:
            h.score = boosted
        elif deskriptif and h.kind == "section":
            h.score *= _SECTION_FACTOR
    return hits


def chunk_at(path: str, line: int = 0, base: Path | None = None) -> dict | None:
    """Ambil potongan yang memuat `path:line` dari DB root mana pun.

    Dulu ini membaca satu DEFAULT_DB. Sejak indeks dipecah per root, DB itu
    kosong, jadi `show` selalu gagal. Sekarang: cari di semua DB, dan pakai
    root yang benar-benar memuat path itu.

    Path di dalam DB disimpan RELATIF terhadap root (mis. 'mepi/server.py'),
    sementara pemanggil biasanya membawa path absolut. Keduanya dicocokkan.
    """
    target = path.replace("\\", "/")
    for db in list_dbs(base):
        try:
            con = connect(db)
        except Exception:
            continue
        try:
            root_row = con.execute(
                "SELECT value FROM meta WHERE key='root'").fetchone()
            root = root_row[0].rstrip("/") if root_row else ""
            rel = target
            if root and target.startswith(root + "/"):
                rel = target[len(root) + 1:]
            row = con.execute(
                "SELECT start_line, end_line, kind, symbol, text FROM chunks"
                " WHERE path IN (?, ?) ORDER BY ABS(start_line - ?) LIMIT 1",
                (rel, target, int(line or 0)),
            ).fetchone()
        except Exception:
            row = None
        finally:
            con.close()
        if row:
            start, end, kind, sym, text = row
            return {"path": path, "start_line": start, "end_line": end,
                    "kind": kind, "symbol": sym, "text": text,
                    "root": db.stem}
    return None


def hit_line(h: Hit) -> str:
    """Satu baris hasil untuk CLI/MCP: path, simbol, asal root, dan penanda cocok-persis.

    `h.score` adalah persentil gabungan (lihat `_rerank`), jadi magnitudonya tidak
    lagi sebanding antar-DB. Penanda `exact` memakai `h.raw_score` (skor mentah)
    karena di situlah 1000 yang menandakan simbol cocok persis disimpan.
    """
    short = re.sub(r"^(home|local-lib)-[a-z0-9]+-", "", h.root)
    exact = " exact" if h.raw_score >= 999 else ""
    return (f"{h.path}:{h.start_line}-{h.end_line} [{h.kind}"
            f"{(' ' + h.symbol) if h.symbol else ''}]"
            f"{(' @' + short) if short else ''}{exact}")



def stats_many(base: Path | None = None) -> list[dict]:
    out = []
    for db in list_dbs(base):
        try:
            st = stats(db)
            st["db"] = str(db)
            out.append(st)
        except Exception:
            continue
    return out
