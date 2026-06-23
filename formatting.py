import html
import re
from typing import Any


def safe(text: Any) -> str:
    return html.escape(str(text or ""))


def render_inline_markup(text: str) -> str:
    placeholders: dict[str, str] = {}

    def stash_link(match: re.Match[str]) -> str:
        key = f"@@LINK{len(placeholders)}@@"
        label = safe(match.group(1).strip())
        url = safe(match.group(2).strip())
        placeholders[key] = f'<a href="{url}">{label}</a>'
        return key

    def stash_code(match: re.Match[str]) -> str:
        key = f"@@CODE{len(placeholders)}@@"
        placeholders[key] = f"<code>{match.group(1)}</code>"
        return key

    text = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", stash_link, text)
    escaped = safe(text)
    escaped = re.sub(r"`([^`\n]+?)`", stash_code, escaped)
    rules = [
        (r"\*\*(.+?)\*\*", r"<b>\1</b>"),
        (r"__(.+?)__", r"<i>\1</i>"),
        (r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>"),
        (r"~~(.+?)~~", r"<s>\1</s>"),
    ]
    for pattern, repl in rules:
        escaped = re.sub(pattern, repl, escaped, flags=re.DOTALL)
    for key, value in placeholders.items():
        escaped = escaped.replace(key, value)
    return escaped


def render_text(text: Any) -> str:
    lines = str(text or "").strip().splitlines()
    rendered: list[str] = []
    in_code = False
    code_lines: list[str] = []

    for raw_line in lines:
        line = raw_line.rstrip()
        if line.strip().startswith("```"):
            if in_code:
                rendered.append(f"<pre>{safe(chr(10).join(code_lines))}</pre>")
                code_lines = []
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_lines.append(raw_line)
            continue

        stripped = line.strip()
        if not stripped:
            rendered.append("")
        elif heading := re.match(r"^(#{1,6})\s+(.+)$", stripped):
            rendered.append(f"<b>{render_inline_markup(heading.group(2))}</b>")
        elif quote := re.match(r"^>\s?(.+)$", stripped):
            rendered.append(f"<blockquote>{render_inline_markup(quote.group(1))}</blockquote>")
        elif bullet := re.match(r"^[-*]\s+(.+)$", stripped):
            rendered.append(f"• {render_inline_markup(bullet.group(1))}")
        elif numbered := re.match(r"^(\d+)[.)]\s+(.+)$", stripped):
            rendered.append(f"{numbered.group(1)}. {render_inline_markup(numbered.group(2))}")
        else:
            rendered.append(render_inline_markup(line))

    if in_code:
        rendered.append(f"<pre>{safe(chr(10).join(code_lines))}</pre>")
    return "\n".join(rendered).strip()


def split_message(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) <= limit:
            current += line
            continue
        if current:
            chunks.append(current.rstrip())
            current = ""
        if len(line) <= limit:
            current = line
        else:
            chunks.extend(line[i:i + limit] for i in range(0, len(line), limit))
    if current:
        chunks.append(current.rstrip())
    return chunks or [""]
