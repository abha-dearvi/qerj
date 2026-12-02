"""qerj CLI — index, cari, lihat potongan. Tanpa daemon, tanpa server."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import index_path, search, stats, db_for_root, search_many, stats_many, hit_line, chunk_at
from . import DEFAULT_DB


def _db(args) -> Path:
    return Path(args.db).expanduser() if getattr(args, "db", None) else DEFAULT_DB


def cmd_index(args) -> int:
    root = Path(args.folder).expanduser()
    if not root.is_dir():
        print(f"qerj: bukan folder: {root}", file=sys.stderr)
        return 2
    # DB per root: meng-index root lain tidak boleh menghapus index root ini.
    db = Path(args.db).expanduser() if getattr(args, "db", None) else db_for_root(root)
    st = index_path(root, db, force=args.force, quiet=args.quiet)
    st["db"] = str(db)
    if args.json:
        print(json.dumps(st, ensure_ascii=False))
    elif not args.quiet:
        print(f"index: {st['files_indexed']} file ({st['files_skipped']} tidak berubah), "
              f"{st['chunks']} potongan, {st['seconds']}s")
        if st["files_removed"]:
            print(f"  dibersihkan: {st['files_removed']} file hilang")
        if st["errors"]:
            print(f"  error: {st['errors']} file dilewati")
    return 0


def cmd_search(args) -> int:
    if getattr(args, "db", None):
        hits = search(Path(args.db).expanduser(), args.query, limit=args.limit,
                      path_glob=args.path, kind=args.kind)
    else:
        hits = search_many(args.query, limit=args.limit,
                           path_glob=args.path, kind=args.kind)
    if args.json:
        print(json.dumps([h.as_dict() for h in hits], ensure_ascii=False))
        return 0
    if not hits:
        print("(tidak ada hasil)")
        return 1
    for h in hits:
        print(hit_line(h) + f"  skor {h.score:.2f}")
        print(f"    {h.snippet}")
    return 0


def cmd_show(args) -> int:
    """Tampilkan potongan lengkap (bukan seluruh file): yang dibutuhkan agen."""
    if getattr(args, "db", None):
        import sqlite3
        con = sqlite3.connect(str(_db(args)))
        row = con.execute(
            "SELECT start_line, end_line, kind, symbol, text FROM chunks"
            " WHERE path = ? ORDER BY ABS(start_line - ?) LIMIT 1", (args.path, args.line)
        ).fetchone()
        con.close()
        if not row:
            print(f"qerj: potongan tidak ditemukan untuk {args.path}:{args.line}", file=sys.stderr)
            return 1
        start, end, kind, sym, text = row
    else:
        got = chunk_at(args.path, args.line)
        if not got:
            print(f"qerj: potongan tidak ditemukan untuk {args.path}:{args.line}", file=sys.stderr)
            return 1
        start, end, kind, sym, text = (got["start_line"], got["end_line"],
                                       got["kind"], got["symbol"], got["text"])
    print(f"# {args.path}:{start}-{end} [{kind}{' ' + sym if sym else ''}]")
    print(text)
    return 0


def cmd_stats(args) -> int:
    if getattr(args, "db", None):
        allst = [stats(Path(args.db).expanduser())]
    else:
        allst = stats_many()
    if args.json:
        print(json.dumps(allst if len(allst) != 1 else allst[0], ensure_ascii=False))
        return 0
    for st in allst:
        print(f"root      : {st['root']}")
        print(f"file      : {st['files']}  | potongan: {st['chunks']} | {st['db_mb']} MB")
        print(f"chunker   : {st.get('chunker', 'tidak dicatat')}")
        print(f"index     : {st.get('db', '-')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qerj",
        description="Pencarian untuk agen: kembalikan potongan kode, bukan baris mentah.",
    )
    p.add_argument("--db", help="path index (default ~/.local/share/qerj/index.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("index", help="index satu folder (inkremental)")
    i.add_argument("folder")
    i.add_argument("--force", action="store_true", help="abaikan cache isi file")
    i.add_argument("--quiet", action="store_true")
    i.add_argument("--json", action="store_true")
    i.set_defaults(func=cmd_index)

    s = sub.add_parser("search", help="cari dan kembalikan potongan terperingkat")
    s.add_argument("query")
    s.add_argument("-n", "--limit", type=int, default=8)
    s.add_argument("--path", help="filter GLOB path, mis. '*/mepi/*'")
    s.add_argument("--kind", help="function | class | section | text")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    sh = sub.add_parser("show", help="tampilkan potongan yang memuat baris tertentu")
    sh.add_argument("path")
    sh.add_argument("line", type=int)
    sh.set_defaults(func=cmd_show)

    st = sub.add_parser("stats", help="ringkasan index")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_stats)

    # MCP server: dipakai Hermes/klien lain lewat stdio JSON-RPC.
    m = sub.add_parser("mcp", help="jalankan MCP server (stdio JSON-RPC)")
    m.set_defaults(func=lambda a: __import__("qerj.mcp", fromlist=["main"]).main())
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
