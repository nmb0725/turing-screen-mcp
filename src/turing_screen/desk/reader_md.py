"""Lightweight pure-Python Markdown-to-HTML renderer for the iPad 2 reader.

Zero external dependencies. Escapes all raw HTML first and renders links as
non-navigating inline spans so accidental taps never kick iOS 9 desktop
fullscreen Web Apps out to Safari.
"""

from __future__ import annotations

import html
import os
import re
from typing import Any

_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_CHK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_BQ_RE = re.compile(r"^\s*>\s?(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_STRIKE_RE = re.compile(r"~~([^~]+)~~")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _render_inline(text: str) -> str:
    """Render safe inline markdown on raw text (escapes HTML first)."""
    codes: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(codes)
        codes.append("<code>" + html.escape(match.group(1), quote=True) + "</code>")
        return f"\x00CODE{idx}\x00"

    safe = _INLINE_CODE_RE.sub(_stash_code, text or "")
    safe = html.escape(safe, quote=True)

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2)
        if url.startswith("file://") or url.startswith("file:"):
            return f"<code>{label}</code>"
        return f'<span class="md-link">{label}</span>'

    safe = _MD_LINK_RE.sub(_replace_link, safe)
    safe = _BOLD_RE.sub(r"<strong>\1</strong>", safe)
    safe = _STRIKE_RE.sub(r"<del>\1</del>", safe)

    for idx, code_html in enumerate(codes):
        safe = safe.replace(f"\x00CODE{idx}\x00", code_html)
    return safe


def _is_table_header(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    cur = lines[idx]
    nxt = lines[idx + 1]
    return ("|" in cur) and bool(_TABLE_SEP_RE.match(nxt))


def _render_list_item(raw_item: str) -> str:
    chk = _CHK_RE.match(raw_item)
    if chk:
        done = chk.group(1).lower() == "x"
        mark = "&#9745;" if done else "&#9744;"
        cls = "chk done" if done else "chk"
        return f'<li class="{cls}"><span class="chk-mark">{mark}</span>{_render_inline(chk.group(2))}</li>'
    return f"<li>{_render_inline(raw_item)}</li>"


def render_markdown_to_html(text: str) -> str:
    """Convert Markdown text into safe, flat HTML suitable for iOS 9 Safari."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""

    lines = raw.split("\n")
    out: list[str] = []
    para_lines: list[str] = []
    i = 0
    n = len(lines)

    def _flush_para() -> None:
        if not para_lines:
            return
        rendered = "<br>".join(_render_inline(line) for line in para_lines)
        out.append(f"<p>{rendered}</p>")
        para_lines.clear()

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block
        fence = _FENCE_RE.match(stripped)
        if fence:
            _flush_para()
            lang = html.escape(fence.group(1).strip() or "text", quote=True)
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_html = html.escape("\n".join(code_lines), quote=False)
            out.append(
                f'<div class="code-box"><div class="code-hdr">{lang}</div>'
                f"<pre><code>{code_html}</code></pre></div>"
            )
            continue

        # Blank line
        if not stripped:
            _flush_para()
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            _flush_para()
            out.append("<hr>")
            i += 1
            continue

        # Headings
        hd = _HEADING_RE.match(stripped)
        if hd:
            _flush_para()
            level = len(hd.group(1))
            tag = "h3" if level <= 2 else "h4"
            out.append(f"<{tag}>{_render_inline(hd.group(2))}</{tag}>")
            i += 1
            continue

        # Table
        if _is_table_header(lines, i):
            _flush_para()
            headers = _split_table_row(lines[i])
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            thead = "<tr>" + "".join(f"<th>{_render_inline(c)}</th>" for c in headers) + "</tr>"
            body_rows: list[str] = []
            col_count = len(headers)
            for row in rows:
                cells = row + [""] * max(0, col_count - len(row))
                body_rows.append(
                    "<tr>" + "".join(f"<td>{_render_inline(c)}</td>" for c in cells[:col_count]) + "</tr>"
                )
            tbody = "".join(body_rows)
            out.append(f'<div class="tbl-wrap"><table><thead>{thead}</thead><tbody>{tbody}</tbody></table></div>')
            continue

        # Blockquote
        bq = _BQ_RE.match(line)
        if bq:
            _flush_para()
            bq_lines: list[str] = [bq.group(1)]
            i += 1
            while i < n:
                nxt_bq = _BQ_RE.match(lines[i])
                if not nxt_bq:
                    break
                bq_lines.append(nxt_bq.group(1))
                i += 1
            inner = "<br>".join(_render_inline(bl) for bl in bq_lines)
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Unordered list
        ul = _UL_RE.match(line)
        if ul:
            _flush_para()
            items: list[str] = [_render_list_item(ul.group(1))]
            i += 1
            while i < n:
                nxt_ul = _UL_RE.match(lines[i])
                if not nxt_ul:
                    break
                items.append(_render_list_item(nxt_ul.group(1)))
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        ol = _OL_RE.match(line)
        if ol:
            _flush_para()
            start_num = int(ol.group(1))
            o_items: list[str] = [_render_list_item(ol.group(2))]
            i += 1
            while i < n:
                nxt_ol = _OL_RE.match(lines[i])
                if not nxt_ol:
                    break
                o_items.append(_render_list_item(nxt_ol.group(2)))
                i += 1
            ol_open = f'<ol start="{start_num}">' if start_num != 1 else "<ol>"
            out.append(ol_open + "".join(o_items) + "</ol>")
            continue

        para_lines.append(line)
        i += 1

    _flush_para()
    return "".join(out)


def render_message_blocks_html(
    blocks: list[dict[str, Any]] | None,
    fallback_text: str = "",
) -> str:
    """Render Orca journal message blocks safely for iPad 2 reading."""
    parts: list[str] = []
    if isinstance(blocks, list):
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "").strip().lower()
            if btype == "text":
                txt = str(blk.get("text") or "")
                rendered = render_markdown_to_html(txt)
                if rendered:
                    parts.append(rendered)
            elif btype == "image-ref":
                raw_path = str(blk.get("path") or "").strip()
                base = os.path.basename(raw_path) if raw_path else "image"
                safe_name = html.escape(base[:80] or "image", quote=True)
                parts.append(f'<div class="img-chip">[&#22270;&#29255;&#38468;&#20214; &middot; {safe_name}]</div>')
    if not parts and fallback_text:
        rendered_fb = render_markdown_to_html(fallback_text)
        if rendered_fb:
            parts.append(rendered_fb)
    return "".join(parts)
