"""Chunker JS/TS berbasis tree-sitter.

Kenapa ada: chunker heuristik (`_chunk_braces`) hanya mengenali deklarasi di
kolom nol. Terukur 17-10 atas 120 file JS/TS di ~/code:
  - 20 dari 20 method class TIDAK jadi simbol (constructor, connect, _onFrame,
    call, ...). Agen tidak bisa mencari `_onServerRequest` sama sekali.
  - 66 chunk (0.7%) mulai di baris yang bukan deklarasinya, karena _split_long
    memotong fungsi panjang di tengah dan potongan lanjutan kehilangan konteks.

tree-sitter memberi batas yang PERSIS dari AST, jadi method class, arrow
function yang diekspor, dan objek literal bisa jadi unit tersendiri.

Modul ini SELALU bisa diimpor: kalau tree_sitter tidak terpasang, `TERSEDIA`
bernilai False dan pemanggil memakai heuristik lama. qerj tidak boleh mati
hanya karena satu paket opsional hilang.
"""
from __future__ import annotations

from functools import lru_cache

try:
    import tree_sitter_javascript as _tsjs
    import tree_sitter_typescript as _tsts
    from tree_sitter import Language as _Language
    from tree_sitter import Parser as _Parser

    TERSEDIA = True
except ImportError:  # pragma: no cover - jalur cadangan
    TERSEDIA = False


# Jenis node yang dianggap "satu unit yang bisa dipakai".
# Bukan daftar lengkap bahasa — hanya yang benar-benar dicari agen.
_UNIT = {
    "function_declaration": "function",
    "function_expression": "function",
    "generator_function_declaration": "function",
    "method_definition": "method",
    "class_declaration": "class",
    "class": "class",
    "lexical_declaration": "const",
    "variable_declaration": "const",
    "variable_declarator": "const",
    "public_field_definition": "const",
    "property_signature": "const",
    "method_signature": "method",
    "interface_declaration": "class",
    "type_alias_declaration": "class",
    "enum_declaration": "class",
}

# Node yang isinya BUKAN unit, tapi perlu ditelusuri (pembungkus).
# `class_body` WAJIB ada di sini: tanpa itu, method di dalam class tidak pernah
# dilihat — terukur 20/20 method hilang, persis celah yang mau ditutup.
_WADAH = {
    "program", "export_statement", "expression_statement", "statement_block",
    "class_body", "object", "pair", "assignment_expression", "call_expression",
    "arrow_function", "parenthesized_expression", "arguments", "array",
    "interface_body", "object_type", "type_annotation",
    # `return { a(){}, b(){} }` — objek yang dikembalikan fungsi. Tanpa ini,
    # method di dalamnya tidak pernah tertelusuri (terukur: `tambah`,
    # `selesai`, `sekarang` di sanggar/app.js hilang).
    "return_statement", "if_statement", "else_clause", "ternary_expression",
    "switch_case", "for_statement", "for_in_statement", "while_statement",
    "try_statement", "catch_clause", "block", "labeled_statement",
}


@lru_cache(maxsize=8)
def _bahasa(suffix: str):
    if not TERSEDIA:
        return None
    if suffix in {".ts", ".mts", ".cts"}:
        return _Language(_tsts.language_typescript())
    if suffix == ".tsx":
        return _Language(_tsts.language_tsx())
    return _Language(_tsjs.language())


@lru_cache(maxsize=8)
def _parser(suffix: str):
    lang = _bahasa(suffix)
    if lang is None:
        return None
    return _Parser(lang)


def _nama(node, src: bytes) -> str:
    """Nama simbol dari node, tanpa menebak: ambil field `name` kalau ada."""
    n = node.child_by_field_name("name")
    if n is not None:
        return src[n.start_byte:n.end_byte].decode("utf-8", "replace").strip()
    # `const a = 1, b = 2` -> ambil identifier pertama
    for c in node.children:
        if c.type in ("identifier", "property_identifier", "type_identifier"):
            return src[c.start_byte:c.end_byte].decode("utf-8", "replace").strip()
    return ""


def _panjang(node) -> int:
    return node.end_point[0] - node.start_point[0] + 1


def _kumpulkan(node, src: bytes, out: list, kedalaman: int = 0, induk: str = ""):
    """Telusuri AST; catat unit, dan TURUN ke dalamnya untuk simbol bersarang.

    Simbol bersarang WAJIB ikut dicatat. Terukur 17-10: tanpa ini, recall
    pencarian jatuh 40/40 -> 25/40, karena 15 penanda nyata adalah variabel
    lokal di dalam fungsi (`checkedSet`, `rulesBlock`, `isToday`, ...).

    Tapi tidak semua bersarang dicatat. Terukur: mencatat semuanya membuat
    fragmen 18% karena setiap `const x = 1` di dalam fungsi jadi chunk yang
    teksnya tumpang tindih dengan fungsi induknya. Yang dicatat hanya:
      - deklarasi yang memang punya BADAN (fungsi/arrow/class/method), atau
      - variabel di dalam fungsi yang isinya bukan sekadar ekspresi sebaris
    """
    if kedalaman > 12:          # jaga-jaga file yang sangat bersarang
        return
    for child in node.children:
        jenis = child.type
        if jenis in _UNIT:
            nama = _nama(child, src)
            kind = _UNIT[jenis]
            # `lexical_declaration` cuma pembungkus; nama sebenarnya ada di
            # `variable_declarator` di dalamnya. Untuk pembungkus, JANGAN catat
            # di sini — turun dulu supaya nama dan badannya terbaca benar.
            pembungkus = jenis in ("lexical_declaration", "variable_declaration")
            if nama and not pembungkus:
                layak = True
                if induk and kind == "const":
                    # Di dalam fungsi, variabel TETAP dicatat. Aturan "hanya
                    # yang bernilai kompleks" sempat dipakai dan hasilnya
                    # terukur: fragmen cuma turun 18.0% -> 17.9% (tidak berarti)
                    # tapi recall jatuh 40/40 -> 38/40 (`startOffset`,
                    # `isToday` hilang karena nilainya ekspresi sebaris).
                    # Aturan yang tidak membeli apa pun tapi membuang hasil
                    # adalah aturan yang salah.
                    layak = True
                if layak:
                    out.append((child.start_point[0] + 1,
                                child.end_point[0] + 1,
                                kind, nama))
                    induk = nama
            _kumpulkan(child, src, out, kedalaman + 1, induk)
            continue
        if jenis in _WADAH:
            _kumpulkan(child, src, out, kedalaman + 1, induk)


def chunk_js(text: str, suffix: str) -> list[tuple[int, int, str, str]] | None:
    """Kembalikan [(start, end, kind, symbol)] atau None kalau tidak bisa.

    None = pemanggil memakai heuristik lama. Sengaja: file yang gagal diparse
    (sintaks baru, JSX aneh) tidak boleh kehilangan chunk sama sekali.
    """
    parser = _parser(suffix)
    if parser is None:
        return None
    src = text.encode("utf-8")
    try:
        tree = parser.parse(src)
    except Exception:
        return None
    if tree.root_node.has_error:
        # Parse sebagian tetap berguna, tapi kalau errornya parah lebih aman
        # kembali ke heuristik yang setidaknya menangkap deklarasi kolom nol.
        return None
    out: list[tuple[int, int, str, str]] = []
    _kumpulkan(tree.root_node, src, out)
    return out or None
