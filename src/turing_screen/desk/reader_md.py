"""Lightweight pure-Python Markdown-to-HTML renderer for the iPad 2 reader.

Zero external dependencies. Escapes all raw HTML first and renders links as
non-navigating inline spans so accidental taps never kick iOS 9 desktop
fullscreen Web Apps out to Safari.
"""

from __future__ import annotations

import html
import os
import re
from typing import Any, Callable

MediaResolver = Callable[[str], dict[str, Any] | None]

_FENCE_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_CHK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_BQ_RE = re.compile(r"^\s*>\s?(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_IMAGE_LINE_RE = re.compile(r"^!\[([^\]]*)\]\((?:<([^>]+)>|([^)\s]+))\)\s*$")
_MD_IMAGE_ESCAPED_RE = re.compile(r"!\[([^\]]*)\]\((?:&lt;((?:(?!&gt;).)+)&gt;|([^)\s]+))\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_IPAD_ANNOT_LINE_RE = re.compile(
    r"^(请查看我用\s*iPad\s*标注的图片：)(\S+\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_STRIKE_RE = re.compile(r"~~([^~]+)~~")


def _resolve_media(media_resolver: MediaResolver | None, raw_ref: str) -> dict[str, Any] | None:
    if media_resolver is None or not raw_ref:
        return None
    info = media_resolver(raw_ref)
    if not isinstance(info, dict):
        return None
    if not info.get("thumb_url") or not info.get("view_url"):
        return None
    return info


def _fallback_image_label(raw_label: str, raw_url: str) -> str:
    clean_lbl = (raw_label or "").strip()
    if clean_lbl:
        return clean_lbl
    clean_url = (raw_url or "").split("?", 1)[0].strip()
    base = os.path.basename(clean_url) if clean_url else ""
    return base or "image"


def _render_media_card_html(info: dict[str, Any], label: str = "", *, inline: bool = False) -> str:
    is_gif = bool(info.get("is_gif"))
    name = str(info.get("name") or "image")
    cap_raw = (label or "").strip() or name
    safe_thumb = html.escape(str(info.get("thumb_url") or ""), quote=True)
    safe_view = html.escape(str(info.get("view_url") or ""), quote=True)
    safe_name = html.escape(name[:80] or "image", quote=True)
    safe_cap = html.escape(cap_raw[:80] or "image", quote=True)
    cls = "media-card inline-media" if inline else "media-card"
    badge = '<span class="media-badge gif">GIF &#9654;</span>' if is_gif else ""
    gif_flag = "1" if is_gif else "0"
    return (
        f'<button type="button" class="{cls}" data-view-url="{safe_view}" '
        f'data-media-name="{safe_name}" data-is-gif="{gif_flag}">'
        f'<span class="media-frame"><img class="media-thumb" src="{safe_thumb}" alt="{safe_cap}">{badge}</span>'
        f'<span class="media-cap">{safe_cap}</span>'
        f"</button>"
    )


def _render_media_pill_html(info: dict[str, Any], label: str) -> str:
    is_gif = bool(info.get("is_gif"))
    name = str(info.get("name") or "image")
    cap_raw = (label or "").strip() or name
    safe_view = html.escape(str(info.get("view_url") or ""), quote=True)
    safe_name = html.escape(name[:80] or "image", quote=True)
    safe_label = html.escape(cap_raw[:80] or "image", quote=True)
    suffix = " &middot; GIF" if is_gif else ""
    gif_flag = "1" if is_gif else "0"
    return (
        f'<button type="button" class="media-pill" data-view-url="{safe_view}" '
        f'data-media-name="{safe_name}" data-is-gif="{gif_flag}">'
        f"{safe_label}{suffix}</button>"
    )


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _render_inline(text: str, media_resolver: MediaResolver | None = None) -> str:
    """Render safe inline markdown on raw text (escapes HTML first)."""
    codes: list[str] = []
    stashed: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(codes)
        codes.append("<code>" + html.escape(match.group(1), quote=True) + "</code>")
        return f"\x00CODE{idx}\x00"

    def _stash_html(fragment: str) -> str:
        idx = len(stashed)
        stashed.append(fragment)
        return f"\x00TOK{idx}\x00"

    safe = _INLINE_CODE_RE.sub(_stash_code, text or "")
    safe = html.escape(safe, quote=True)

    def _replace_image(match: re.Match[str]) -> str:
        raw_label = html.unescape(match.group(1) or "")
        raw_url = html.unescape(match.group(2) or match.group(3) or "")
        info = _resolve_media(media_resolver, raw_url)
        if info is not None:
            return _stash_html(_render_media_card_html(info, label=raw_label, inline=True))
        safe_lbl = html.escape(_fallback_image_label(raw_label, raw_url)[:80], quote=True)
        return _stash_html(f'<span class="img-chip">[&#22270;&#29255; &middot; {safe_lbl}]</span>')

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2)
        if url.startswith("file://") or url.startswith("file:"):
            info = _resolve_media(media_resolver, html.unescape(url))
            if info is not None:
                return _stash_html(_render_media_pill_html(info, html.unescape(label)))
            return _stash_html(f"<code>{label}</code>")
        return _stash_html(f'<span class="md-link">{label}</span>')

    safe = _MD_IMAGE_ESCAPED_RE.sub(_replace_image, safe)
    safe = _MD_LINK_RE.sub(_replace_link, safe)
    safe = _BOLD_RE.sub(r"<strong>\1</strong>", safe)
    safe = _STRIKE_RE.sub(r"<del>\1</del>", safe)

    for idx, frag in enumerate(stashed):
        safe = safe.replace(f"\x00TOK{idx}\x00", frag)
    for idx, code_html in enumerate(codes):
        safe = safe.replace(f"\x00CODE{idx}\x00", code_html)
    return safe


def _is_table_header(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    cur = lines[idx]
    nxt = lines[idx + 1]
    return ("|" in cur) and bool(_TABLE_SEP_RE.match(nxt))


def _render_list_item(raw_item: str, media_resolver: MediaResolver | None = None) -> str:
    chk = _CHK_RE.match(raw_item)
    if chk:
        done = chk.group(1).lower() == "x"
        mark = "&#9745;" if done else "&#9744;"
        cls = "chk done" if done else "chk"
        return f'<li class="{cls}"><span class="chk-mark">{mark}</span>{_render_inline(chk.group(2), media_resolver)}</li>'
    return f"<li>{_render_inline(raw_item, media_resolver)}</li>"


def render_markdown_to_html(text: str, *, media_resolver: MediaResolver | None = None) -> str:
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
        rendered = "<br>".join(_render_inline(line, media_resolver) for line in para_lines)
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
            out.append(f"<{tag}>{_render_inline(hd.group(2), media_resolver)}</{tag}>")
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
            thead = "<tr>" + "".join(f"<th>{_render_inline(c, media_resolver)}</th>" for c in headers) + "</tr>"
            body_rows: list[str] = []
            col_count = len(headers)
            for row in rows:
                cells = row + [""] * max(0, col_count - len(row))
                body_rows.append(
                    "<tr>" + "".join(f"<td>{_render_inline(c, media_resolver)}</td>" for c in cells[:col_count]) + "</tr>"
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
            inner = "<br>".join(_render_inline(bl, media_resolver) for bl in bq_lines)
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Unordered list
        ul = _UL_RE.match(line)
        if ul:
            _flush_para()
            items: list[str] = [_render_list_item(ul.group(1), media_resolver)]
            i += 1
            while i < n:
                nxt_ul = _UL_RE.match(lines[i])
                if not nxt_ul:
                    break
                items.append(_render_list_item(nxt_ul.group(1), media_resolver))
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        ol = _OL_RE.match(line)
        if ol:
            _flush_para()
            start_num = int(ol.group(1))
            o_items: list[str] = [_render_list_item(ol.group(2), media_resolver)]
            i += 1
            while i < n:
                nxt_ol = _OL_RE.match(lines[i])
                if not nxt_ol:
                    break
                o_items.append(_render_list_item(nxt_ol.group(2), media_resolver))
                i += 1
            ol_open = f'<ol start="{start_num}">' if start_num != 1 else "<ol>"
            out.append(ol_open + "".join(o_items) + "</ol>")
            continue

        # Standalone Markdown image line(s) grouped into a flex-wrap row
        img_line = _MD_IMAGE_LINE_RE.match(stripped)
        if img_line:
            _flush_para()
            row_cards: list[str] = []

            def _flush_cards() -> None:
                if row_cards:
                    out.append('<div class="msg-media-row">' + "".join(row_cards) + "</div>")
                    row_cards.clear()

            while i < n:
                cur_img = _MD_IMAGE_LINE_RE.match(lines[i].strip())
                if not cur_img:
                    break
                raw_lbl = cur_img.group(1) or ""
                raw_url = cur_img.group(2) or cur_img.group(3) or ""
                info = _resolve_media(media_resolver, raw_url)
                if info is not None:
                    row_cards.append(_render_media_card_html(info, label=raw_lbl, inline=False))
                else:
                    _flush_cards()
                    safe_lbl = html.escape(_fallback_image_label(raw_lbl, raw_url)[:80], quote=True)
                    out.append(f'<div class="img-chip">[&#22270;&#29255; &middot; {safe_lbl}]</div>')
                i += 1
            _flush_cards()
            continue

        # iPad annotation message reference without leaking full local path
        if media_resolver is not None:
            annot = _IPAD_ANNOT_LINE_RE.match(stripped)
            if annot:
                info = _resolve_media(media_resolver, annot.group(2))
                if info is not None:
                    _flush_para()
                    prefix = html.escape(annot.group(1), quote=True)
                    safe_name = html.escape(str(info.get("name") or "image")[:80], quote=True)
                    out.append(f"<p>{prefix}{safe_name}</p>")
                    out.append('<div class="msg-media-row">' + _render_media_card_html(info, inline=False) + "</div>")
                    i += 1
                    continue

        para_lines.append(line)
        i += 1

    _flush_para()
    return "".join(out)


def render_message_blocks_html(
    blocks: list[dict[str, Any]] | None,
    fallback_text: str = "",
    *,
    media_resolver: MediaResolver | None = None,
) -> str:
    """Render Orca journal message blocks safely for iPad 2 reading."""
    parts: list[str] = []
    media_cards: list[str] = []

    def _flush_media_cards() -> None:
        if media_cards:
            parts.append('<div class="msg-media-row">' + "".join(media_cards) + "</div>")
            media_cards.clear()

    if isinstance(blocks, list):
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "").strip().lower()
            if btype == "text":
                _flush_media_cards()
                txt = str(blk.get("text") or "")
                rendered = render_markdown_to_html(txt, media_resolver=media_resolver)
                if rendered:
                    parts.append(rendered)
            elif btype == "image-ref":
                raw_path = str(blk.get("path") or "").strip()
                info = _resolve_media(media_resolver, raw_path)
                if info is not None:
                    media_cards.append(_render_media_card_html(info, inline=False))
                else:
                    _flush_media_cards()
                    base = os.path.basename(raw_path) if raw_path else "image"
                    safe_name = html.escape(base[:80] or "image", quote=True)
                    parts.append(f'<div class="img-chip">[&#22270;&#29255;&#38468;&#20214; &middot; {safe_name}]</div>')
    _flush_media_cards()
    if not parts and fallback_text:
        rendered_fb = render_markdown_to_html(fallback_text, media_resolver=media_resolver)
        if rendered_fb:
            parts.append(rendered_fb)
    return "".join(parts)
