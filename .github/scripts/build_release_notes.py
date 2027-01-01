"""Publish notes from merged PRs and archive a published release on demand."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = ROOT / "docs" / "CHANGELOG.md"
LOGGER = logging.getLogger(__name__)
KNOWN_AUTHOR_LOGINS = {
    "Alfred": "massif-01",
    "massif0601@gmail.com": "massif-01",
}
DOWNLOADS_START_MARKER = "<!-- release-downloads:start -->"
DOWNLOADS_END_MARKER = "<!-- release-downloads:end -->"
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RELEASE_URL_REPO_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/tag/[^/?#]+/?$"
)
_SEMVER_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
_RELEASE_DOWNLOAD_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "Windows",
        "x64",
        "Installer (`.exe`)",
        "daily-stock-analysis-windows-installer-{tag}.exe",
        "Recommended, auto-update supported",
    ),
    (
        "Windows",
        "x64",
        "Portable (`.zip`)",
        "daily-stock-analysis-windows-noinstall-{tag}.zip",
        "Extract and run",
    ),
    (
        "macOS",
        "Apple Silicon (`arm64`)",
        "Disk Image (`.dmg`)",
        "daily-stock-analysis-macos-arm64-{tag}.dmg",
        "M1/M2/M3/M4+",
    ),
    (
        "macOS",
        "Intel (`x64`)",
        "Disk Image (`.dmg`)",
        "daily-stock-analysis-macos-x64-{tag}.dmg",
        "Intel Macs",
    ),
    (
        "Checksums",
        "All",
        "`SHA256SUMS.txt`",
        "SHA256SUMS.txt",
        "Compare with `Get-FileHash -Algorithm SHA256` (Windows) or `shasum -a 256` (macOS)",
    ),
)
_FENCE_OPEN_BACKTICK_RE = re.compile(r"^ {0,3}(`{3,})[^`]*$")
_FENCE_OPEN_TILDE_RE = re.compile(r"^ {0,3}(~{3,}).*$")
_THEMATIC_BREAK_RE = re.compile(
    r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_LINK_REF_DEF_RE = re.compile(
    r"^ {0,3}\[(?!\^)(?:\\.|[^\[\]\\])+\]:[ \t]*(?:<[^<>\s]*>|\S+)"
    r"(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*$"
)
_LIST_MARKER_RE = re.compile(r"^( {0,3})([-+*]|[0-9]{1,9}[.)])(.*)$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
_TABLE_DELIMITER_CELL_RE = re.compile(r"^:?-+:?$")
_HTML_TYPE1_START_RE = re.compile(
    r"^ {0,3}<(?:pre|script|style|textarea)(?:[ \t>]|$)",
    re.IGNORECASE,
)
_HTML_TYPE1_END_RE = re.compile(r"</(?:pre|script|style|textarea)>", re.IGNORECASE)
_HTML_TYPE2_START_RE = re.compile(r"^ {0,3}<!--")
_HTML_TYPE2_END_RE = re.compile(r"-->")
_HTML_TYPE3_START_RE = re.compile(r"^ {0,3}<\?")
_HTML_TYPE3_END_RE = re.compile(r"\?>")
_HTML_TYPE4_START_RE = re.compile(r"^ {0,3}<![A-Z]")
_HTML_TYPE4_END_RE = re.compile(r">")
_HTML_TYPE5_START_RE = re.compile(r"^ {0,3}<!\[CDATA\[")
_HTML_TYPE5_END_RE = re.compile(r"\]\]>")
_HTML_TYPE6_START_RE = re.compile(
    r"^ {0,3}</?(?:"
    r"address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|"
    r"dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    r"h1|h2|h3|h4|h5|h6|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|"
    r"nav|noframes|ol|optgroup|option|p|param|search|section|summary|"
    r"table|tbody|td|tfoot|th|thead|title|tr|track|ul"
    r")(?:[ \t>]|/>|$)",
    re.IGNORECASE,
)
_HTML_TYPE7_OPEN_TAG_RE = re.compile(
    r"^ {0,3}<[A-Za-z][A-Za-z0-9-]*"
    r"(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t]*=[ \t]*(?:[^ \t\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*"
    r"[ \t]*/?>[ \t]*$"
)
_HTML_TYPE7_CLOSE_TAG_RE = re.compile(r"^ {0,3}</[A-Za-z][A-Za-z0-9-]*[ \t]*>[ \t]*$")
_PROTECTED_HTML_CONTAINERS = frozenset({"details", "div", "section", "table"})
_START_MARKER_LINE_RE = re.compile(rf"^ {{0,3}}{re.escape(DOWNLOADS_START_MARKER)}[ \t]*$")
_END_MARKER_LINE_RE = re.compile(rf"^ {{0,3}}{re.escape(DOWNLOADS_END_MARKER)}[ \t]*$")
_DOWNLOADS_HEADING_LINE_RE = re.compile(r"^ {0,3}#{2,3}[ \t]+Downloads(?:[ \t]+#+)?[ \t]*$")
_ANY_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)")
_MATRIX_HEADER_LINE_RE = re.compile(
    r"^ {0,3}\|[ \t]*Platform[ \t]*\|[ \t]*Architecture[ \t]*\|[ \t]*Package[ \t]*\|"
    r"[ \t]*Download[ \t]*\|[ \t]*Notes[ \t]*\|[ \t]*$"
)
_MATRIX_SEPARATOR_LINE_RE = re.compile(r"^ {0,3}\|(?:[ \t]*:?-{3,}:?[ \t]*\|){5}[ \t]*$")
_INSTALLER_TAG_CANDIDATE_RE = re.compile(
    r"daily-stock-analysis-windows-installer-(v[0-9]+\.[0-9]+\.[0-9]+)\.exe"
)


def _run_git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8")


def _section_match(text: str, version: str) -> re.Match[str] | None:
    return re.search(
        rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|^\[Unreleased\]:|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )


def _section_for(text: str, version: str) -> str:
    match = _section_match(text, version)
    return match.group(1).strip() if match else ""


def _highlights(section: str) -> list[str]:
    release_highlights = re.search(
        r"^### 发布亮点\s*(.*?)(?=^### |\Z)",
        section,
        re.MULTILINE | re.DOTALL,
    )
    source = release_highlights.group(1) if release_highlights else section
    bullets = []
    for line in source.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        item = line[2:].strip()
        item = re.sub(r"^(feat|fix|improve|docs|test|chore|ci|refactor):\s*", "", item, flags=re.I)
        bullets.append(item)
        if len(bullets) >= 6:
            break
    return bullets


def _version(tag: str) -> tuple[int, ...]:
    if not _SEMVER_TAG_RE.fullmatch(tag):
        raise ValueError(f"Unsupported release tag: {tag}")
    return tuple(map(int, tag[1:].split(".")))


def _previous_tag(tag: str) -> str:
    version = _version(tag)
    for candidate in _run_git("tag", "--merged", tag, "--sort=-v:refname").splitlines():
        if _SEMVER_TAG_RE.fullmatch(candidate) and _version(candidate) < version:
            return candidate
    return ""


def _commit_subjects(previous_tag: str, tag: str) -> list[str]:
    rev_range = f"{previous_tag}..{tag}" if previous_tag else tag
    output = _run_git("log", "--format=%s", rev_range)
    return [line for line in output.splitlines() if line.strip()]


def _commit_authors(previous_tag: str, tag: str) -> list[str]:
    rev_range = f"{previous_tag}..{tag}" if previous_tag else tag
    output = _run_git("log", "--format=%an <%ae>", rev_range)
    return [line for line in output.splitlines() if line.strip()]


def _github_login_from_pr(repo: str, token: str, pr_number: str) -> str | None:
    normalized_repo = _normalized_github_repo(repo)
    if not token or not normalized_repo:
        return None

    request = urllib.request.Request(
        f"https://api.github.com/repos/{normalized_repo}/pulls/{pr_number}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "daily-stock-analysis-release-notes",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        LOGGER.warning(
            "Release notes PR author lookup failed for PR #%s: exception_type=%s status=%s",
            pr_number,
            type(exc).__name__,
            exc.code,
        )
        return None
    except urllib.error.URLError as exc:
        LOGGER.warning(
            "Release notes PR author lookup failed for PR #%s: exception_type=%s",
            pr_number,
            type(exc).__name__,
        )
        return None
    except OSError as exc:
        LOGGER.warning(
            "Release notes PR author lookup failed for PR #%s: exception_type=%s",
            pr_number,
            type(exc).__name__,
        )
        return None
    except json.JSONDecodeError as exc:
        LOGGER.warning(
            "Release notes PR author lookup failed for PR #%s: exception_type=%s",
            pr_number,
            type(exc).__name__,
        )
        return None
    user = payload.get("user") or {}
    login = user.get("login")
    return str(login) if login else None


def _fallback_login(author: str) -> str | None:
    for key, login in KNOWN_AUTHOR_LOGINS.items():
        if key in author:
            return login
    noreply = re.search(r"\+([^@<>]+)@users\.noreply\.github\.com", author)
    if noreply:
        return noreply.group(1)
    name = author.split("<", 1)[0].strip()
    if name and " " not in name and "[" not in name and name.lower() not in {"github", "dependabot"}:
        return name
    return None


def _contributors(previous_tag: str, tag: str) -> list[str]:
    repo = _normalized_github_repo()
    token = os.environ.get("GITHUB_TOKEN", "")
    logins: list[str] = []

    for subject in _commit_subjects(previous_tag, tag):
        pr_numbers = re.findall(r"\(#([0-9]+)\)", subject)
        for pr_number in pr_numbers:
            login = _github_login_from_pr(repo, token, pr_number) if repo else None
            if login and login not in logins:
                logins.append(login)

    for author in _commit_authors(previous_tag, tag):
        login = _fallback_login(author)
        if login and login not in logins:
            logins.append(login)

    return sorted(f"@{login}" for login in logins if not login.endswith("[bot]"))


def _changelog_text(tag: str) -> str:
    if CHANGELOG == ROOT / "docs" / "CHANGELOG.md":
        try:
            return _run_git("show", f"{tag}:docs/CHANGELOG.md")
        except subprocess.CalledProcessError:
            pass
    return CHANGELOG.read_text(encoding="utf-8")


def _normalized_github_repo(raw_repo: str | None = None) -> str:
    repo = (os.environ.get("GITHUB_REPOSITORY", "") if raw_repo is None else raw_repo).strip()
    if not repo or not _GITHUB_REPO_RE.fullmatch(repo):
        return ""
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        return ""
    return repo


def _release_download_rows(tag: str) -> list[tuple[str, str, str, str, str]]:
    _version(tag)
    return [
        (platform, arch, package, filename_template.format(tag=tag), note)
        for platform, arch, package, filename_template, note in _RELEASE_DOWNLOAD_SPECS
    ]


def _format_download_target(repo: str, tag: str, filename: str) -> str:
    if repo:
        return f"[`{filename}`](https://github.com/{repo}/releases/download/{tag}/{filename})"
    return f"`{filename}`"


def _downloads_section(tag: str, repo: str | None = None) -> list[str]:
    normalized_repo = _normalized_github_repo(repo)
    lines = [
        DOWNLOADS_START_MARKER,
        "### Downloads",
        "",
        "| Platform | Architecture | Package | Download | Notes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for platform, arch, package, filename, note in _release_download_rows(tag):
        target = _format_download_target(normalized_repo, tag, filename)
        lines.append(f"| {platform} | {arch} | {package} | {target} | {note} |")
    lines.append(DOWNLOADS_END_MARKER)
    return lines


def _repo_from_release_url(url: object) -> str:
    if not isinstance(url, str):
        return ""
    match = _RELEASE_URL_REPO_RE.fullmatch(url.strip())
    if not match:
        return ""
    return _normalized_github_repo(match.group(1))


def _strip_leading_columns(text: str, required_cols: int) -> str | None:
    col = 0
    idx = 0
    while idx < len(text) and col < required_cols:
        ch = text[idx]
        if ch == " ":
            col += 1
            idx += 1
        elif ch == "\t":
            step = 4 - (col % 4)
            if col + step > required_cols:
                extra_spaces = (col + step) - required_cols
                return (" " * extra_spaces) + text[idx + 1 :]
            col += step
            idx += 1
        else:
            return None
    return text[idx:] if col >= required_cols else None


def _leading_indent_columns(text: str) -> int:
    col = 0
    for ch in text:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - (col % 4)
        else:
            break
    return col


def _strip_blockquote_prefix(text: str) -> str | None:
    lead = 0
    while lead < 3 and lead < len(text) and text[lead] == " ":
        lead += 1
    if lead >= len(text) or text[lead] != ">":
        return None
    idx = lead + 1
    col = lead + 1
    if idx < len(text):
        if text[idx] == " ":
            return text[idx + 1 :]
        if text[idx] == "\t":
            rem_spaces = (4 - (col % 4)) - 1
            return (" " * rem_spaces) + text[idx + 1 :]
    return text[idx:]


def _parse_list_item_prefix(
    text: str,
    *,
    interrupts_paragraph: bool = False,
) -> tuple[int, str] | None:
    if _THEMATIC_BREAK_RE.match(text):
        return None
    match = _LIST_MARKER_RE.match(text)
    if not match:
        return None
    lead_spaces, marker, after = match.groups()
    is_ordered = marker[-1] in (".", ")")
    if interrupts_paragraph and is_ordered and int(marker[:-1]) != 1:
        return None
    base_cols = len(lead_spaces) + len(marker)
    if after == "":
        return None if interrupts_paragraph else (base_cols + 1, "")
    if after[0] not in (" ", "\t"):
        return None
    col = base_cols
    idx = 0
    while idx < len(after) and after[idx] in (" ", "\t"):
        if after[idx] == " ":
            col += 1
        else:
            col += 4 - (col % 4)
        idx += 1
    ws_cols = col - base_cols
    rest = after[idx:]
    if not rest:
        return None if interrupts_paragraph else (base_cols + 1, "")
    if 1 <= ws_cols <= 4:
        return (base_cols + ws_cols, rest)
    return (base_cols + 1, (" " * (ws_cols - 1)) + rest)


def _starts_interrupting_html_block(text: str) -> int | None:
    if _HTML_TYPE1_START_RE.match(text):
        return 1
    if _HTML_TYPE2_START_RE.match(text):
        return 2
    if _HTML_TYPE3_START_RE.match(text):
        return 3
    if _HTML_TYPE4_START_RE.match(text):
        return 4
    if _HTML_TYPE5_START_RE.match(text):
        return 5
    if _HTML_TYPE6_START_RE.match(text):
        return 6
    return None


def _detect_html_block_start(text: str, *, can_use_type7: bool) -> int | None:
    interrupting = _starts_interrupting_html_block(text)
    if interrupting is not None:
        return interrupting
    if can_use_type7 and (
        _HTML_TYPE7_OPEN_TAG_RE.match(text) or _HTML_TYPE7_CLOSE_TAG_RE.match(text)
    ):
        return 7
    return None


def _html_block_closes_on_line(hb_type: int, text: str) -> bool:
    if hb_type == 1:
        return _HTML_TYPE1_END_RE.search(text) is not None
    if hb_type == 2:
        return _HTML_TYPE2_END_RE.search(text) is not None
    if hb_type == 3:
        return _HTML_TYPE3_END_RE.search(text) is not None
    if hb_type == 4:
        return _HTML_TYPE4_END_RE.search(text) is not None
    if hb_type == 5:
        return _HTML_TYPE5_END_RE.search(text) is not None
    return False


def _gfm_table_header_cols(text: str) -> int | None:
    if (
        not text.strip()
        or _leading_indent_columns(text) >= 4
        or _UNESCAPED_PIPE_RE.search(text) is None
    ):
        return None
    trimmed = text.strip(" \t")
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|"):
        trailing_backslashes = len(trimmed) - 1 - len(trimmed[:-1].rstrip("\\"))
        if trailing_backslashes % 2 == 0:
            trimmed = trimmed[:-1]
    cells = _UNESCAPED_PIPE_RE.split(trimmed)
    return len(cells) if cells else None


def _gfm_table_delimiter_cols(text: str) -> int | None:
    if _leading_indent_columns(text) >= 4:
        return None
    trimmed = text.strip(" \t")
    if not trimmed:
        return None
    if "|" not in trimmed:
        if ":" in trimmed and _TABLE_DELIMITER_CELL_RE.match(trimmed):
            return 1
        return None
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|"):
        trimmed = trimmed[:-1]
    cells = [cell.strip(" \t") for cell in trimmed.split("|")]
    if not cells or not all(_TABLE_DELIMITER_CELL_RE.match(cell) for cell in cells):
        return None
    return len(cells)


def _terminates_gfm_table(text: str) -> bool:
    if not text.strip():
        return True
    if _leading_indent_columns(text) >= 4:
        return True
    if _ANY_ATX_HEADING_RE.match(text):
        return True
    if _FENCE_OPEN_BACKTICK_RE.match(text) or _FENCE_OPEN_TILDE_RE.match(text):
        return True
    if _strip_blockquote_prefix(text) is not None:
        return True
    if _THEMATIC_BREAK_RE.match(text):
        return True
    if _parse_list_item_prefix(text, interrupts_paragraph=False) is not None:
        return True
    if _starts_interrupting_html_block(text) is not None:
        return True
    return False


def _is_lazy_paragraph_continuation(text: str) -> bool:
    if not text.strip():
        return False
    if _ANY_ATX_HEADING_RE.match(text):
        return False
    if _FENCE_OPEN_BACKTICK_RE.match(text) or _FENCE_OPEN_TILDE_RE.match(text):
        return False
    if _strip_blockquote_prefix(text) is not None:
        return False
    if _THEMATIC_BREAK_RE.match(text):
        return False
    if _parse_list_item_prefix(text, interrupts_paragraph=False) is not None:
        return False
    if _starts_interrupting_html_block(text) is not None:
        return False
    return True


def _is_ascii_alpha(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def _is_ascii_alnum_or_hyphen(ch: str) -> bool:
    return _is_ascii_alpha(ch) or ("0" <= ch <= "9") or ch == "-"


def _next_code_span_ends(lines: list[str]) -> dict[tuple[int, int], tuple[int, int]]:
    """Index the first matching backtick run on a later line in the same paragraph."""
    ends: dict[tuple[int, int], tuple[int, int]] = {}
    nearest: dict[int, tuple[int, int]] = {}
    for row in reversed(range(len(lines))):
        line = lines[row]
        if (
            not line.strip() or _ANY_ATX_HEADING_RE.match(line)
            or _FENCE_OPEN_BACKTICK_RE.match(line) or _FENCE_OPEN_TILDE_RE.match(line)
            or _THEMATIC_BREAK_RE.match(line) or _SETEXT_UNDERLINE_RE.match(line)
        ):
            nearest.clear()
            continue
        first: dict[int, tuple[int, int]] = {}
        for match in re.finditer(r"`+", line):
            width = len(match[0])
            if width in nearest:
                ends[row, width] = nearest[width]
            first.setdefault(width, (row, match.end()))
        nearest.update(first)
    return ends


class _HtmlContainerScanner:
    def __init__(self, lines: list[str]) -> None:
        self.span_ends = _next_code_span_ends(lines)
        self.span_end: tuple[int, int] | None = None
        self.row = 0
        self.stack: list[tuple[str, int]] = []
        self.tag_counts: dict[str, int] = {}
        self.in_comment = False
        self.comment_depth = 0
        self.pending_tag: str | None = None
        self.pending_is_close = False
        self.pending_depth = 0
        self.quote_char: str | None = None
        self._after_equals = False

    def in_container(self) -> bool:
        return bool(self.stack) or (self.pending_tag in _PROTECTED_HTML_CONTAINERS)

    def trim_to_container_depth(self, depth: int) -> None:
        if any(d > depth for _, d in self.stack):
            self.stack = [(tag, d) for tag, d in self.stack if d <= depth]
            counts: dict[str, int] = {}
            for tag, _ in self.stack:
                counts[tag] = counts.get(tag, 0) + 1
            self.tag_counts = counts
        if self.in_comment and self.comment_depth > depth:
            self.in_comment = False
        if self.pending_tag is not None and self.pending_depth > depth:
            self._clear_pending_tag()

    def on_blank_line(self) -> None:
        self._clear_pending_tag()

    def _clear_pending_tag(self) -> None:
        self.pending_tag = None
        self.pending_is_close = False
        self.quote_char = None
        self._after_equals = False

    def scan_line(
        self,
        text: str,
        container_depth: int,
        *,
        allow_backticks: bool,
    ) -> bool:
        container_touched = self.in_container()
        length = len(text)
        idx = 0

        runs_by_len: dict[int, list[int]] | None = None
        ptr_by_len: dict[int, int] | None = None
        if allow_backticks and "`" in text:
            runs_by_len = {}
            ptr_by_len = {}
            b_idx = 0
            while b_idx < length:
                if text[b_idx] == "`":
                    b_end = b_idx + 1
                    while b_end < length and text[b_end] == "`":
                        b_end += 1
                    r_len = b_end - b_idx
                    runs_by_len.setdefault(r_len, []).append(b_idx)
                    ptr_by_len.setdefault(r_len, 0)
                    b_idx = b_end
                else:
                    b_idx += 1

        while idx < length:
            if self.in_comment:
                end_comment = text.find("-->", idx)
                if end_comment == -1:
                    return container_touched
                self.in_comment = False
                idx = end_comment + 3
                continue

            if self.pending_tag is not None:
                ch = text[idx]
                if self.quote_char is not None:
                    if ch == self.quote_char:
                        self.quote_char = None
                        self._after_equals = False
                    idx += 1
                    continue
                if ch == "=" and not self.pending_is_close:
                    self._after_equals = True
                    idx += 1
                    continue
                if ch in ('"', "'") and self._after_equals and not self.pending_is_close:
                    self.quote_char = ch
                    self._after_equals = False
                    idx += 1
                    continue
                if ch == ">":
                    tag_name = self.pending_tag
                    is_close = self.pending_is_close
                    tag_depth = self.pending_depth
                    self._clear_pending_tag()
                    if tag_name in _PROTECTED_HTML_CONTAINERS:
                        container_touched = True
                        if is_close:
                            if self.tag_counts.get(tag_name, 0) > 0:
                                while self.stack:
                                    popped_tag, _ = self.stack.pop()
                                    self.tag_counts[popped_tag] -= 1
                                    if popped_tag == tag_name:
                                        break
                        else:
                            self.stack.append((tag_name, tag_depth))
                            self.tag_counts[tag_name] = self.tag_counts.get(tag_name, 0) + 1
                    idx += 1
                    continue
                if ch == "<" or (self.pending_is_close and ch not in (" ", "\t")):
                    self._clear_pending_tag()
                    continue
                if ch not in (" ", "\t"):
                    self._after_equals = False
                idx += 1
                continue

            ch = text[idx]
            if allow_backticks and ch == "\\" and idx + 1 < length and text[idx + 1] in ("<", "`", "\\"):
                idx += 2
                continue
            if allow_backticks and ch == "`" and runs_by_len is not None and ptr_by_len is not None:
                tick_end = idx + 1
                while tick_end < length and text[tick_end] == "`":
                    tick_end += 1
                r_len = tick_end - idx
                positions = runs_by_len.get(r_len)
                if positions is not None:
                    ptr = ptr_by_len[r_len]
                    while ptr < len(positions) and positions[ptr] < tick_end:
                        ptr += 1
                    if ptr < len(positions):
                        close_pos = positions[ptr]
                        ptr_by_len[r_len] = ptr + 1
                        idx = close_pos + r_len
                    else:
                        ptr_by_len[r_len] = ptr
                        # Inline code can quote a closing HTML tag on the next line.
                        # Only consume a span if an equal-width closer really exists.
                        if self.in_container():
                            self.span_end = self.span_ends.get((self.row, r_len))
                            if self.span_end:
                                return True
                        idx = tick_end
                else:
                    idx = tick_end
                continue
            if text.startswith("<!--", idx):
                self.in_comment = True
                self.comment_depth = container_depth
                idx += 4
                continue
            if ch == "<":
                cursor = idx + 1
                is_close = False
                if cursor < length and text[cursor] == "/":
                    is_close = True
                    cursor += 1
                if cursor < length and _is_ascii_alpha(text[cursor]):
                    name_end = cursor + 1
                    while name_end < length and _is_ascii_alnum_or_hyphen(text[name_end]):
                        name_end += 1
                    if name_end == length or text[name_end] in (" ", "\t", ">", "/"):
                        tag_name = text[cursor:name_end].lower()
                        if is_close and name_end < length and text[name_end] == "/":
                            idx += 1
                            continue
                        self.pending_tag = tag_name
                        self.pending_is_close = is_close
                        self.pending_depth = container_depth
                        self.quote_char = None
                        self._after_equals = False
                        if tag_name in _PROTECTED_HTML_CONTAINERS and not is_close:
                            container_touched = True
                        idx = name_end
                        continue
            idx += 1
        return container_touched or self.in_container()


def _markdown_block_line_masks(
    lines: list[str],
) -> tuple[list[bool], list[bool], list[bool], list[int], list[bool]]:
    protected = [False] * len(lines)
    in_fence = [False] * len(lines)
    in_table_body = [False] * len(lines)
    heading_levels = [0] * len(lines)
    is_pure_comment = [False] * len(lines)
    # Each container entry is [kind, child_indent, awaiting_first_content].
    containers: list[list[object]] = []
    scanner = _HtmlContainerScanner(lines)
    fence: tuple[str, int, int] | None = None
    html_block: tuple[int, int] | None = None
    pure_comment_start_idx: int | None = None
    in_paragraph = False
    paragraph_start_idx: int | None = None
    last_paragraph_cols: int | None = None
    in_gfm_table = False

    def _mark_containers_non_empty() -> None:
        for entry in containers:
            entry[2] = False

    for idx, line in enumerate(lines):
        scanner.row = idx
        if scanner.span_end is not None:
            end_row, offset = scanner.span_end
            protected[idx] = True
            if idx == end_row:
                scanner.span_end = None
                scanner.scan_line(line[offset:], len(containers), allow_backticks=True)
            continue
        rem = line
        matched_depth = 0
        lazy_continued = False
        for kind_obj, indent_obj, awaiting_empty_obj in containers:
            kind = str(kind_obj)
            indent = int(indent_obj)
            awaiting_first_content = bool(awaiting_empty_obj)
            if kind == "blockquote":
                bq_rest = _strip_blockquote_prefix(rem)
                if bq_rest is None:
                    if (
                        fence is None
                        and html_block is None
                        and in_paragraph
                        and _is_lazy_paragraph_continuation(rem)
                    ):
                        matched_depth = len(containers)
                        lazy_continued = True
                    break
                rem = bq_rest
                matched_depth += 1
            else:
                if not rem.strip():
                    if awaiting_first_content:
                        # CommonMark §5.2: an empty list item closes on the next blank line.
                        break
                    rem = ""
                    matched_depth += 1
                else:
                    stripped = _strip_leading_columns(rem, indent)
                    if stripped is None:
                        if (
                            fence is None
                            and html_block is None
                            and in_paragraph
                            and _is_lazy_paragraph_continuation(rem)
                        ):
                            matched_depth = len(containers)
                            lazy_continued = True
                        break
                    rem = stripped
                    matched_depth += 1

        if matched_depth < len(containers):
            containers = containers[:matched_depth]
            scanner.trim_to_container_depth(len(containers))
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            in_gfm_table = False
            if fence is not None and len(containers) < fence[2]:
                fence = None
            if html_block is not None and len(containers) < html_block[1]:
                html_block = None
                pure_comment_start_idx = None

        if fence is not None:
            in_fence[idx] = True
            protected[idx] = True
            _mark_containers_non_empty()
            fence_char, fence_len, _ = fence
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", rem):
                fence = None
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            in_gfm_table = False
            continue

        if scanner.in_comment:
            protected[idx] = True
            _mark_containers_non_empty()
            first_close = rem.find("-->")
            scanner.scan_line(rem, len(containers), allow_backticks=False)
            if first_close != -1:
                trailing = rem[first_close + 3 :]
                if pure_comment_start_idx is not None:
                    for k in range(pure_comment_start_idx, idx):
                        is_pure_comment[k] = True
                    if not trailing.strip():
                        is_pure_comment[idx] = True
                    pure_comment_start_idx = None
                if html_block is not None and html_block[0] == 2:
                    html_block = None
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            in_gfm_table = False
            continue

        if scanner.pending_tag in _PROTECTED_HTML_CONTAINERS:
            if not rem.strip():
                scanner.on_blank_line()
                if html_block is not None and html_block[0] in (6, 7):
                    html_block = None
            else:
                protected[idx] = True
                _mark_containers_non_empty()
                scanner.scan_line(rem, len(containers), allow_backticks=False)
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                in_gfm_table = False
                continue

        if html_block is not None:
            hb_type, _ = html_block
            if hb_type in (6, 7) and not rem.strip():
                html_block = None
                scanner.on_blank_line()
            else:
                protected[idx] = True
                _mark_containers_non_empty()
                if hb_type in (1, 3, 4, 5):
                    if _html_block_closes_on_line(hb_type, rem):
                        html_block = None
                else:
                    scanner.scan_line(rem, len(containers), allow_backticks=False)
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                in_gfm_table = False
                continue

        if lazy_continued:
            protected[idx] = True
            _mark_containers_non_empty()
            scanner.scan_line(rem, len(containers), allow_backticks=True)
            in_paragraph = True
            last_paragraph_cols = _gfm_table_header_cols(rem)
            in_gfm_table = False
            continue

        if in_gfm_table:
            if _terminates_gfm_table(rem):
                in_gfm_table = False
            else:
                in_table_body[idx] = True
                container_touched = scanner.scan_line(
                    rem, len(containers), allow_backticks=True
                )
                if containers or container_touched or scanner.in_comment:
                    protected[idx] = True
                    if containers:
                        _mark_containers_non_empty()
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                continue

        while True:
            bq_rest = _strip_blockquote_prefix(rem)
            if bq_rest is not None:
                containers.append(["blockquote", 0, False])
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                in_gfm_table = False
                rem = bq_rest
                continue
            list_parsed = _parse_list_item_prefix(
                rem,
                interrupts_paragraph=in_paragraph,
            )
            if list_parsed is not None:
                child_indent, rem = list_parsed
                containers.append(["list", child_indent, not bool(rem.strip())])
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                in_gfm_table = False
                continue
            break

        open_match = _FENCE_OPEN_BACKTICK_RE.match(rem) or _FENCE_OPEN_TILDE_RE.match(rem)
        if open_match:
            scanner.on_blank_line()
            _mark_containers_non_empty()
            fence = (open_match.group(1)[0], len(open_match.group(1)), len(containers))
            in_fence[idx] = True
            protected[idx] = True
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            in_gfm_table = False
            continue

        hb_start = _detect_html_block_start(
            rem,
            can_use_type7=(not in_paragraph and not in_gfm_table),
        )
        if hb_start is not None:
            if (
                not containers
                and not scanner.in_container()
                and hb_start == 2
                and (_START_MARKER_LINE_RE.match(rem) or _END_MARKER_LINE_RE.match(rem))
            ):
                is_pure_comment[idx] = True
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                in_gfm_table = False
                continue
            top_pure_comment_candidate = not containers and not scanner.in_container()
            protected[idx] = True
            _mark_containers_non_empty()
            if hb_start == 2:
                first_close = rem.find("-->", rem.find("<!--") + 4)
                scanner.scan_line(rem, len(containers), allow_backticks=False)
                if first_close != -1:
                    trailing = rem[first_close + 3 :]
                    if top_pure_comment_candidate and not trailing.strip():
                        is_pure_comment[idx] = True
                else:
                    html_block = (2, len(containers))
                    pure_comment_start_idx = idx if top_pure_comment_candidate else None
            elif hb_start in (1, 3, 4, 5):
                scanner.on_blank_line()
                if not _html_block_closes_on_line(hb_start, rem):
                    html_block = (hb_start, len(containers))
            else:
                html_block = (hb_start, len(containers))
                scanner.scan_line(rem, len(containers), allow_backticks=False)
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            in_gfm_table = False
            continue

        if in_paragraph and _SETEXT_UNDERLINE_RE.match(rem):
            if containers or scanner.in_container():
                protected[idx] = True
                if containers:
                    _mark_containers_non_empty()
            elif paragraph_start_idx is not None:
                heading_levels[paragraph_start_idx] = 1 if "=" in rem else 2
            scanner.on_blank_line()
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
            continue

        if in_paragraph and last_paragraph_cols is not None:
            delim_cols = _gfm_table_delimiter_cols(rem)
            if delim_cols is not None and delim_cols == last_paragraph_cols:
                if containers or scanner.in_container():
                    protected[idx] = True
                    if containers:
                        _mark_containers_non_empty()
                scanner.on_blank_line()
                in_gfm_table = True
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
                continue

        if containers:
            protected[idx] = True
            if not rem.strip():
                scanner.on_blank_line()
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
            else:
                was_awaiting = bool(containers[-1][2])
                _mark_containers_non_empty()
                is_container_indented_code = (
                    not in_paragraph and not was_awaiting and _leading_indent_columns(rem) >= 4
                )
                if not is_container_indented_code:
                    scanner.scan_line(rem, len(containers), allow_backticks=True)
                if (
                    _ANY_ATX_HEADING_RE.match(rem)
                    or _THEMATIC_BREAK_RE.match(rem)
                    or (not in_paragraph and _LINK_REF_DEF_RE.match(rem))
                    or is_container_indented_code
                ):
                    in_paragraph = False
                    paragraph_start_idx = None
                    last_paragraph_cols = None
                else:
                    if not in_paragraph:
                        paragraph_start_idx = idx
                    in_paragraph = True
                    last_paragraph_cols = _gfm_table_header_cols(rem)
            continue

        if not rem.strip():
            scanner.on_blank_line()
            if scanner.in_container():
                protected[idx] = True
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
        elif not in_paragraph and _leading_indent_columns(rem) >= 4:
            protected[idx] = True
            in_paragraph = False
            paragraph_start_idx = None
            last_paragraph_cols = None
        else:
            container_touched = scanner.scan_line(rem, 0, allow_backticks=True)
            in_html_container = container_touched or scanner.in_comment
            if in_html_container:
                protected[idx] = True
            atx_match = _ANY_ATX_HEADING_RE.match(rem)
            if atx_match and not in_html_container:
                heading_levels[idx] = len(atx_match.group(1))
            if (
                atx_match
                or _THEMATIC_BREAK_RE.match(rem)
                or (not in_paragraph and _LINK_REF_DEF_RE.match(rem))
            ):
                in_paragraph = False
                paragraph_start_idx = None
                last_paragraph_cols = None
            else:
                if not in_paragraph:
                    paragraph_start_idx = idx
                in_paragraph = True
                last_paragraph_cols = _gfm_table_header_cols(rem)

    return protected, in_fence, in_table_body, heading_levels, is_pure_comment


def _markdown_protected_line_masks(lines: list[str]) -> tuple[list[bool], list[bool]]:
    protected, in_fence, _, _, _ = _markdown_block_line_masks(lines)
    return protected, in_fence


def _fenced_line_mask(lines: list[str]) -> list[bool]:
    _, in_fence = _markdown_protected_line_masks(lines)
    return in_fence


def _split_gfm_five_col_row(line: str) -> list[str] | None:
    if not re.match(r"^ {0,3}\|", line):
        return None
    trimmed = line.strip(" \t")
    if not (trimmed.startswith("|") and trimmed.endswith("|")):
        return None
    cells = [cell.strip(" \t") for cell in trimmed[1:-1].split("|")]
    return cells if len(cells) == 5 else None


def _parse_download_cell(cell: str, tag: str, filename: str) -> str | None:
    prefix = f"[`{filename}`](https://github.com/"
    suffix = f"/releases/download/{tag}/{filename})"
    if cell.startswith(prefix) and cell.endswith(suffix):
        raw_repo = cell[len(prefix) : len(cell) - len(suffix)]
        normalized = _normalized_github_repo(raw_repo)
        if normalized and normalized == raw_repo:
            return normalized
    return None


def _is_exact_generated_matrix_at(
    lines: list[str],
    protected: list[bool],
    in_table_body: list[bool],
    start_idx: int,
    tag: str | None,
    repo: str | None,
) -> bool:
    if start_idx < 0 or start_idx + 7 > len(lines):
        return False
    if in_table_body[start_idx]:
        return False
    if any(protected[idx] for idx in range(start_idx, start_idx + 7)):
        return False
    if not _MATRIX_HEADER_LINE_RE.match(lines[start_idx]):
        return False
    if not _MATRIX_SEPARATOR_LINE_RE.match(lines[start_idx + 1]):
        return False

    if start_idx + 7 < len(lines) and not _terminates_gfm_table(lines[start_idx + 7]):
        return False

    if tag is not None:
        _version(tag)
        effective_tag = tag
    else:
        tag_match = _INSTALLER_TAG_CANDIDATE_RE.search(lines[start_idx + 2])
        if not tag_match:
            return False
        effective_tag = tag_match.group(1)

    expected_repo = None if repo is None else _normalized_github_repo(repo)
    if repo is not None and not expected_repo:
        return False
    repos: set[str] = set()
    for offset, (platform, arch, package, filename, note) in enumerate(_release_download_rows(effective_tag)):
        cells = _split_gfm_five_col_row(lines[start_idx + 2 + offset])
        if cells is None:
            return False
        row_platform, row_arch, row_package, row_download, row_note = cells
        if (row_platform, row_arch, row_package, row_note) != (platform, arch, package, note):
            return False
        row_repo = _parse_download_cell(row_download, effective_tag, filename)
        if row_repo is None:
            return False
        repos.add(row_repo)

    lowered_repos = {item.lower() for item in repos}
    if len(lowered_repos) != 1:
        return False
    if expected_repo is not None and lowered_repos != {expected_repo.lower()}:
        return False
    return True


def _is_release_root_heading(line: str, tag: str | None) -> bool:
    if tag is not None:
        return (
            re.match(rf"^ {{0,3}}#{{1,2}}[ \t]+{re.escape(tag)}(?:[ \t]+#+)?[ \t]*$", line)
            is not None
        )
    return (
        re.match(r"^ {0,3}#{1,2}[ \t]+v[0-9]+\.[0-9]+\.[0-9]+(?:[ \t]+#+)?[ \t]*$", line)
        is not None
    )


def _outline_non_downloads_ancestor_mask(
    lines: list[str],
    protected: list[bool],
    heading_levels: list[int],
    tag: str | None,
) -> list[bool]:
    first_nonblank_idx = next((idx for idx, line in enumerate(lines) if line.strip()), None)
    has_non_downloads_ancestor = [False] * len(lines)
    outline_stack: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        level = heading_levels[idx]
        if level > 0 and not protected[idx]:
            while outline_stack and outline_stack[-1][0] >= level:
                outline_stack.pop()
            has_non_downloads_ancestor[idx] = any(
                kind == "other" for _, kind in outline_stack
            )
            if idx == first_nonblank_idx and _is_release_root_heading(line, tag):
                kind = "release_root"
            elif _DOWNLOADS_HEADING_LINE_RE.match(line):
                kind = "downloads"
            else:
                kind = "other"
            outline_stack.append((level, kind))
        else:
            has_non_downloads_ancestor[idx] = any(
                kind == "other" for _, kind in outline_stack
            )
    return has_non_downloads_ancestor


def _strip_matrix_under_downloads_heading(
    lines: list[str],
    protected: list[bool],
    in_table_body: list[bool],
    heading_levels: list[int],
    is_pure_comment: list[bool],
    removed: list[bool],
    downloads_idx: int,
    pairs: list[tuple[int, int]],
    tag: str | None,
    repo: str | None,
) -> None:
    dl_level = heading_levels[downloads_idx]
    enclosing_pair = next(
        ((s, e) for s, e in pairs if s < downloads_idx < e),
        None,
    )
    matrix_bound_end = enclosing_pair[1] if enclosing_pair is not None else len(lines)

    first_heading_end = downloads_idx + 1
    while first_heading_end < matrix_bound_end:
        if not protected[first_heading_end] and heading_levels[first_heading_end] > 0:
            break
        first_heading_end += 1

    first_content_idx = next(
        (
            k
            for k in range(downloads_idx + 1, first_heading_end)
            if lines[k].strip() and not is_pure_comment[k]
        ),
        None,
    )

    matched = False
    matched_inner_pair: tuple[int, int] | None = None
    if first_content_idx is not None and first_content_idx + 7 <= first_heading_end:
        inner_pair = (
            next(
                (
                    (s, e)
                    for s, e in pairs
                    if downloads_idx < s < first_content_idx and first_content_idx + 7 <= e
                ),
                None,
            )
            if enclosing_pair is None
            else None
        )
        if not removed[first_content_idx] and _is_exact_generated_matrix_at(
            lines, protected, in_table_body, first_content_idx, tag, repo
        ):
            for k in range(first_content_idx, first_content_idx + 7):
                removed[k] = True
            matched = True
            matched_inner_pair = inner_pair
        elif inner_pair is not None and not any(
            not protected[k] and heading_levels[k] > 0
            for k in range(inner_pair[0] + 1, inner_pair[1])
        ):
            removed[inner_pair[0]] = True
            removed[inner_pair[1]] = True

    if enclosing_pair is not None:
        p_start, p_end = enclosing_pair
        has_heading_before_downloads = any(
            not protected[k] and heading_levels[k] > 0
            for k in range(p_start + 1, downloads_idx)
        )
        if matched or not has_heading_before_downloads:
            removed[p_start] = True
            removed[p_end] = True
    elif matched and matched_inner_pair is not None:
        removed[matched_inner_pair[0]] = True
        removed[matched_inner_pair[1]] = True

    if matched:
        full_section_end = downloads_idx + 1
        while full_section_end < len(lines):
            if not protected[full_section_end] and 1 <= heading_levels[full_section_end] <= dl_level:
                break
            full_section_end += 1
        if all(
            not lines[k].strip()
            for k in range(downloads_idx + 1, full_section_end)
            if not removed[k]
        ):
            removed[downloads_idx] = True

        if enclosing_pair is None and matched_inner_pair is None:
            for m_idx, m_line in enumerate(lines):
                if removed[m_idx] or protected[m_idx]:
                    continue
                if _START_MARKER_LINE_RE.match(m_line):
                    next_nonblank = next(
                        (k for k in range(m_idx + 1, len(lines)) if lines[k].strip()),
                        None,
                    )
                    if next_nonblank is not None and removed[next_nonblank]:
                        removed[m_idx] = True
                elif _END_MARKER_LINE_RE.match(m_line):
                    prev_nonblank = next(
                        (k for k in range(m_idx - 1, -1, -1) if lines[k].strip()),
                        None,
                    )
                    if prev_nonblank is not None and removed[prev_nonblank]:
                        removed[m_idx] = True


def _splice_removed_lines(lines: list[str], in_fence: list[bool], removed: list[bool]) -> str:
    if not any(removed):
        if not any(line.strip() for line in lines):
            return ""
        return "\n".join(lines).strip("\n")

    raw_ranges: list[tuple[int, int]] = []
    idx = 0
    total = len(lines)
    while idx < total:
        if removed[idx]:
            end = idx
            while end + 1 < total and removed[end + 1]:
                end += 1
            raw_ranges.append((idx, end))
            idx = end + 1
        else:
            idx += 1

    expanded: list[tuple[int, int]] = []
    for start, end in raw_ranges:
        while start > 0 and not lines[start - 1].strip():
            start -= 1
        while end + 1 < total and not lines[end + 1].strip():
            end += 1
        if expanded and start <= expanded[-1][1] + 1:
            expanded[-1] = (expanded[-1][0], max(expanded[-1][1], end))
        else:
            expanded.append((start, end))

    out: list[str] = []
    cursor = 0
    for start, end in expanded:
        out.extend(lines[cursor:start])
        if start > 0 and end < total - 1:
            out.append("")
        cursor = end + 1
    out.extend(lines[cursor:])

    result = "\n".join(out)
    if not result.strip():
        return ""
    return result.strip("\n")


def _strip_downloads_section(body: str, tag: str | None = None, repo: str | None = None) -> str:
    if tag is not None:
        _version(tag)
    cleaned = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")
    protected, in_fence, in_table_body, heading_levels, is_pure_comment = (
        _markdown_block_line_masks(lines)
    )
    has_non_downloads_ancestor = _outline_non_downloads_ancestor_mask(
        lines, protected, heading_levels, tag
    )
    removed = [False] * len(lines)

    pairs: list[tuple[int, int]] = []
    open_start: int | None = None
    for idx, line in enumerate(lines):
        if protected[idx]:
            continue
        if _START_MARKER_LINE_RE.match(line):
            # Never cross a nested/second start marker; abandon any unclosed earlier start.
            open_start = idx
        elif _END_MARKER_LINE_RE.match(line) and open_start is not None:
            pairs.append((open_start, idx))
            open_start = None

    first_downloads_heading_idx = next(
        (
            idx
            for idx, line in enumerate(lines)
            if not protected[idx]
            and not has_non_downloads_ancestor[idx]
            and _DOWNLOADS_HEADING_LINE_RE.match(line)
        ),
        None,
    )

    first_headingless_pair: tuple[int, int, int, int] | None = None
    for start_idx, end_idx in pairs:
        first_heading_end = start_idx + 1
        while first_heading_end < end_idx:
            if not protected[first_heading_end] and heading_levels[first_heading_end] > 0:
                break
            first_heading_end += 1
        first_pair_content_idx = next(
            (
                k
                for k in range(start_idx + 1, first_heading_end)
                if lines[k].strip() and not is_pure_comment[k]
            ),
            None,
        )
        if first_pair_content_idx is None:
            # A maintainer may have deleted the generated heading and table.
            # The empty top-level slot still precedes any manual reinstall list.
            if first_heading_end == end_idx and not has_non_downloads_ancestor[start_idx]:
                first_headingless_pair = (end_idx, end_idx, start_idx, end_idx)
                break
            continue
        if has_non_downloads_ancestor[first_pair_content_idx]:
            continue
        has_table_before_heading = False
        for cursor in range(start_idx + 1, first_heading_end - 1):
            if protected[cursor] or in_table_body[cursor] or has_non_downloads_ancestor[cursor]:
                continue
            header_cols = _gfm_table_header_cols(lines[cursor])
            if header_cols is not None and _gfm_table_delimiter_cols(lines[cursor + 1]) == header_cols:
                has_table_before_heading = True
                break
        if has_table_before_heading or first_heading_end == end_idx:
            first_headingless_pair = (
                first_pair_content_idx,
                first_heading_end,
                start_idx,
                end_idx,
            )
            break

    if first_downloads_heading_idx is not None and (
        first_headingless_pair is None or first_downloads_heading_idx < first_headingless_pair[0]
    ):
        _strip_matrix_under_downloads_heading(
            lines,
            protected,
            in_table_body,
            heading_levels,
            is_pure_comment,
            removed,
            first_downloads_heading_idx,
            pairs,
            tag,
            repo,
        )
    elif first_headingless_pair is not None:
        first_pair_content_idx, first_heading_end, start_idx, end_idx = first_headingless_pair
        if first_pair_content_idx + 7 <= first_heading_end and _is_exact_generated_matrix_at(
            lines, protected, in_table_body, first_pair_content_idx, tag, repo
        ):
            for k in range(first_pair_content_idx, first_pair_content_idx + 7):
                removed[k] = True
            removed[start_idx] = True
            removed[end_idx] = True
        elif first_heading_end == end_idx:
            removed[start_idx] = True
            removed[end_idx] = True

    return _splice_removed_lines(lines, in_fence, removed)


def build(tag: str) -> str:
    previous_tag = _previous_tag(tag)
    # GitHub applies the categories and exclusions configured in .github/release.yml.
    args = [
        "gh", "api", "--method", "POST", "repos/{owner}/{repo}/releases/generate-notes",
        "-f", f"tag_name={tag}", "--jq", ".body",
    ]
    if previous_tag:
        args.extend(["-f", f"previous_tag_name={previous_tag}"])
    notes = subprocess.check_output(args, cwd=ROOT, encoding="utf-8").strip()
    if not notes:
        raise ValueError(f"GitHub returned empty release notes for {tag}")

    section = _section_for(_changelog_text(tag), tag[1:])
    highlights = _highlights(section)
    contributors = _contributors(previous_tag, tag)

    lines = [f"## {tag}", ""]
    lines.extend(_downloads_section(tag))
    lines.append("")
    if highlights:
        lines.append("### Highlights")
        lines.extend(f"- {item}" for item in highlights)
        lines.append("")

    lines.append(notes)
    lines.extend(["", "### Contributors"])
    if contributors:
        lines.append(", ".join(contributors))
    else:
        lines.append("Maintainers")

    return "\n".join(lines) + "\n"


def archive_release(tag: str) -> None:
    version = _version(tag)
    text = CHANGELOG.read_text(encoding="utf-8")
    headers = list(re.finditer(r"^## \[([0-9]+\.[0-9]+\.[0-9]+)\].*$", text, re.MULTILINE))
    if any(match.group(1) == tag[1:] for match in headers):
        print(f"{tag} is already archived")
        return

    args = ["gh", "release", "view", tag, "--json", "body,publishedAt,isDraft,url"]
    release = json.loads(subprocess.check_output(args, cwd=ROOT, encoding="utf-8"))
    raw_body = (release["body"] or "").replace("\r\n", "\n").replace("\r", "\n")
    if release["isDraft"] or not release["publishedAt"] or not raw_body.strip():
        raise ValueError(f"{tag} needs published release notes before it can be archived")
    date = release["publishedAt"][:10]
    raw_url = release.get("url")
    release_url = raw_url.strip() if isinstance(raw_url, str) else ""
    expected_repo = _repo_from_release_url(release_url) if release_url else None
    body = re.sub(r"^(?:[ \t]*\n)+", "", raw_body).rstrip("\n")
    body = re.sub(rf"^ {{0,3}}## {re.escape(tag)}[ \t]*(?:\n|\Z)", "", body)
    body = re.sub(r"^(?:[ \t]*\n)+", "", body)
    body = _strip_downloads_section(body, tag=tag, repo=expected_repo)
    if not body.strip():
        raise ValueError(f"{tag} needs published release notes before it can be archived")
    entry = f"## [{tag[1:]}] - {date}\n\n{body}\n\n"
    references = re.search(r"^\[Unreleased\]: .+$", text, re.MULTILINE)
    end_of_versions = references.start() if references else len(text)
    insert_at = next((header.start() for header in headers if _version("v" + header.group(1)) < version), end_of_versions)
    before = text[:insert_at]
    newest = not headers or insert_at == headers[0].start()
    pending = _section_match(before, "Unreleased")
    if pending:
        # The previous tag can still contain entries waiting for its own archive.
        pending_lines = pending.group(1).splitlines()
        carried = _released_pending_entries(tag, pending_lines)
        if carried:
            kept = "\n".join(line for line in pending_lines if line not in carried).strip("\n")
            before = before[:pending.start(1)] + (f"\n{kept}\n\n" if kept else "\n") + before[pending.end(1):]
            entry += "### 补充说明\n\n" + "\n".join(carried) + "\n\n"
    after = text[insert_at:]
    if references and release_url:
        pending_link = references.group()
        if newest and "/releases/tag/" in release_url:
            repo_url = release_url.rsplit("/releases/tag/", 1)[0]
            if repo_url:
                pending_link = f"[Unreleased]: {repo_url}/compare/{tag}...HEAD"
        after = after.replace(references.group(), f"{pending_link}\n[{tag[1:]}]: {release_url}", 1)
    CHANGELOG.write_text(before.rstrip("\n") + "\n\n" + entry + after, encoding="utf-8")
    print(f"Archived {tag} in {CHANGELOG}")


def _released_pending_entries(tag: str, pending_lines: list[str]) -> list[str]:
    bullets = [line for line in pending_lines if line.startswith("- ")]
    if not bullets:
        return []

    previous_tag = _previous_tag(tag)
    at_tag = _tag_pending_entries(tag)
    at_previous = _tag_pending_entries(previous_tag) if previous_tag else set()
    released_lines = at_tag - at_previous
    return [line for line in bullets if line in released_lines]


def _tag_pending_entries(tag: str) -> set[str]:
    section = _section_match(_run_git("show", f"{tag}:docs/CHANGELOG.md"), "Unreleased")
    return {line for line in section.group(1).splitlines() if line.startswith("- ")} if section else set()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("output", nargs="?", type=Path, help="write the tag's release body to this file")
    mode.add_argument("--archive", metavar="TAG", help="copy a published release into docs/CHANGELOG.md")
    args = parser.parse_args()
    if args.archive:
        archive_release(args.archive)
        return
    tag = os.environ.get("RELEASE_TAG") or os.environ.get("GITHUB_REF_NAME") or ""
    body = build(tag)
    output = args.output or Path("/tmp/release_body.md")
    output.write_text(body, encoding="utf-8")


if __name__ == "__main__":
    main()
