"""qerj MCP server — supaya agen memakai qerj, bukan grep.

Transport: stdio, JSON-RPC 2.0, satu objek per baris. Tanpa dependensi.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .core import index_path, search, stats, db_for_root, search_many, stats_many, hit_line, chunk_at
from . import DEFAULT_DB

SERVER_INFO = {"name": "qerj", "version": "0.1.0"}
PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "qerj_search",
        "description": (
            "Cari di korpus yang sudah diindeks dan dapatkan POTONGAN (fungsi, kelas, "
            "bagian dokumen) yang sudah diperingkat — bukan baris grep mentah. Pakai ini "
            "sebelum grep/read_file saat mencari 'di mana X didefinisikan/dipakai'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Kata kunci; boleh beberapa kata."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                "path": {"type": "string", "description": "Filter GLOB, mis. '*/mepi/*'"},
                "kind": {"type": "string", "enum": ["function", "class", "section", "text"]},
            },
            "required": ["query"],
        },
    },
    {
        "name": "qerj_show",
        "description": "Buka potongan yang memuat baris tertentu (pakai start_line dari qerj_search).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "line": {"type": "integer"},
            },
            "required": ["path", "line"],
        },
    },
    {
        "name": "qerj_index",
        "description": "Index atau re-index satu folder (inkremental; file tak berubah dilewati).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string"},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["folder"],
        },
    },
    {
        "name": "qerj_stats",
        "description": "Ringkasan index: jumlah file, potongan, ukuran, root terakhir.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str) -> dict:
    return {"content": [{"type": "text", "text": s}]}


def _call(name: str, args: dict) -> dict:
    if name == "qerj_search":
        hits = search_many(args.get("query", ""), limit=int(args.get("limit") or 8),
                           path_glob=args.get("path"), kind=args.get("kind"))
        if not hits:
            return _text("(tidak ada hasil)")
        lines = []
        for h in hits:
            lines.append(hit_line(h) + f" skor {h.score:.2f}")
            lines.append(f"  {h.snippet}")
        return _text("\n".join(lines))

    if name == "qerj_show":
        got = chunk_at(args.get("path", ""), int(args.get("line") or 0))
        if not got:
            return _text("potongan tidak ditemukan")
        return _text(f"# {got['path']}:{got['start_line']}-{got['end_line']}"
                     f" [{got['kind']}{' ' + got['symbol'] if got['symbol'] else ''}]\n{got['text']}")

    if name == "qerj_index":
        folder = Path(args.get("folder", "")).expanduser()
        if not folder.is_dir():
            return _text(f"bukan folder: {folder}")
        st = index_path(folder, db_for_root(folder), force=bool(args.get("force")))
        return _text(json.dumps(st, ensure_ascii=False))

    if name == "qerj_stats":
        return _text(json.dumps(stats_many(), ensure_ascii=False))

    raise KeyError(name)


def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            return {"jsonrpc": "2.0", "id": mid, "result": _call(params.get("name"), params.get("arguments") or {})}
        except Exception as exc:  # tool error tetap dibalas, bukan mematikan server
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"qerj error: {exc}"}], "isError": True}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
