import re
from bisect import bisect_left
from collections.abc import Iterator
from itertools import accumulate
from pathlib import Path, PurePosixPath, PureWindowsPath

from ops_copilot.rag.models import DocumentChunk

_HEADING = re.compile(r"^ {0,3}(#{1,4})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_SEPARATOR = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*")
_TABLE_BREAK = re.compile(
    r"^ {0,3}(?:#{1,6}(?:[ \t]|$)|[><]|(?:[-+*]|\d{1,9}[.)])[ \t]"
    r"|(?:-[ \t]*){3,}$|(?:\*[ \t]*){3,}$|(?:_[ \t]*){3,}$)"
)


def _table_end(lines: list[str], start: int) -> int:
    end = start + 1
    has_separator = (
        end < len(lines) and _TABLE_SEPARATOR.fullmatch(lines[end]) is not None
    )
    if has_separator:
        end += 1
    elif not lines[start].lstrip().startswith("|"):
        return end
    while end < len(lines):
        row = lines[end]
        if not row.strip() or _TABLE_BREAK.match(row) or _FENCE.match(row):
            break
        if not has_separator and "|" not in row:
            break
        end += 1
    return end


def _blocks(lines: list[str]) -> Iterator[tuple[int, int, re.Match[str] | None]]:
    """Yield zero-based half-open spans with heading matches outside atomic blocks."""
    start = 0
    while start < len(lines):
        line = lines[start]
        end = start + 1
        fence = _FENCE.match(line)
        heading = _HEADING.match(line)
        if fence and (fence[1][0] == "~" or "`" not in fence[2]):
            marker = fence.group(1)
            while end < len(lines):
                close = _FENCE.match(lines[end])
                end += 1
                if (
                    close
                    and close.group(1).startswith(marker)
                    and not close.group(2).strip()
                ):
                    break
        elif not heading and "|" in line:
            end = _table_end(lines, start)
        if line.strip():
            yield start, end, heading
        start = end


def chunk_markdown(text: str, source: str, max_chars: int = 800) -> list[DocumentChunk]:
    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")
    path = PurePosixPath(source.replace("\\", "/"))
    if (
        path.is_absolute()
        or PureWindowsPath(source).drive
        or ".." in path.parts
        or not path.name
    ):
        raise ValueError("source 必须是相对文档路径")
    source = path.as_posix()
    lines = text.splitlines()
    offsets = list(accumulate((len(line) + 1 for line in lines), initial=0))
    headings: list[tuple[int, str]] = []
    chunks: list[DocumentChunk] = []
    chunk_start: int | None = None
    chunk_end = 0

    def flush() -> None:
        nonlocal chunk_start
        if chunk_start is None:
            return
        start_line = chunk_start + 1
        chunks.append(
            DocumentChunk(
                chunk_id=f"{source}#L{start_line}-L{chunk_end}",
                source=source,
                heading_path=" > ".join(title for _, title in headings),
                line_start=start_line,
                line_end=chunk_end,
                text="\n".join(lines[chunk_start:chunk_end]),
            )
        )
        chunk_start = None

    for start, end, heading in _blocks(lines):
        if heading:
            flush()
            level = len(heading.group(1))
            title = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", heading.group(2) or "").strip()
            del headings[bisect_left([depth for depth, _ in headings], level) :]
            if title:
                headings.append((level, title))
            continue
        if (
            chunk_start is not None
            and offsets[end] - offsets[chunk_start] - 1 > max_chars
        ):
            flush()
        if chunk_start is None:
            chunk_start = start
        chunk_end = end
    flush()
    return chunks


def load_and_chunk_dir(
    docs_dir: str | Path, max_chars: int = 800
) -> list[DocumentChunk]:
    root = Path(docs_dir)
    if not root.is_dir():
        raise NotADirectoryError(f"文档目录不存在或不可用：{root}")
    files = sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() == ".md"
        ),
        key=lambda path: (path.name, path.relative_to(root).as_posix()),
    )
    return [
        chunk
        for path in files
        for chunk in chunk_markdown(
            path.read_text(encoding="utf-8-sig"),
            path.relative_to(root).as_posix(),
            max_chars,
        )
    ]
