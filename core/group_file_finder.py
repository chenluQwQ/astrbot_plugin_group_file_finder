from __future__ import annotations

import base64
import posixpath
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _value(item: Mapping[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None and value != "":
            return value
    return default


def normalize_name(value: str) -> str:
    """Normalize a user query or QQ filename without changing display text."""
    value = unicodedata.normalize("NFKC", str(value or ""))
    return value.replace("\\", "/").strip().strip("/").casefold()


def is_list_query(value: str) -> bool:
    """Return whether the query means “list the group files” rather than search."""
    key = normalize_name(value)
    compact = "".join(
        char
        for char in key
        if not char.isspace() and char not in "，。！？、,.!?：:；;（）()[]【】"
    )
    return compact in {
        "",
        "*",
        "all",
        "list",
        "files",
        "全部",
        "所有",
        "列表",
        "全部文件",
        "所有文件",
        "文件列表",
        "全部群文件",
        "所有群文件",
        "群文件",
        "群文件列表",
        "列出全部",
        "列出所有",
        "列出全部文件",
        "列出所有文件",
        "有什么",
        "有哪些",
        "群文件有什么",
        "群文件有哪些",
        "群文件里有什么",
        "群文件里有哪些",
        "查看群文件",
        "看看群文件",
    }


@dataclass(frozen=True, slots=True)
class GroupFile:
    file_id: str
    file_name: str
    folder_path: str = ""
    busid: int = 0
    file_size: int = 0
    upload_time: int = 0

    @property
    def full_path(self) -> str:
        if not self.folder_path:
            return self.file_name
        return posixpath.join(self.folder_path, self.file_name)


@dataclass(frozen=True, slots=True)
class GroupFolder:
    folder_id: str
    folder_name: str
    parent_path: str = ""

    @property
    def full_path(self) -> str:
        if self.folder_id == "/":
            return ""
        if not self.parent_path:
            return self.folder_name
        return posixpath.join(self.parent_path, self.folder_name)


@dataclass(frozen=True, slots=True)
class ScanResult:
    files: tuple[GroupFile, ...]
    folders: tuple[GroupFolder, ...] = ()
    truncated: bool = False
    skipped_folders: int = 0


@dataclass(frozen=True, slots=True)
class FolderListing:
    """The direct children of one group-file directory (an ``ll`` view)."""

    folder: GroupFolder
    files: tuple[GroupFile, ...]
    folders: tuple[GroupFolder, ...]


@dataclass(frozen=True, slots=True)
class Match:
    file: GroupFile
    score: int


@dataclass(frozen=True, slots=True)
class FolderMatch:
    folder: GroupFolder
    score: int


def parse_file(item: Mapping[str, Any], folder_path: str) -> GroupFile | None:
    file_id = str(_value(item, "file_id", "fileId", "id")).strip()
    file_name = str(
        _value(item, "file_name", "fileName", "name", default="未命名文件")
    ).strip()
    if not file_id:
        return None
    try:
        busid = int(_value(item, "busid", "bus_id", "busId", default=0))
    except (TypeError, ValueError):
        busid = 0
    try:
        file_size = int(_value(item, "file_size", "fileSize", "size", default=0))
    except (TypeError, ValueError):
        file_size = 0
    try:
        upload_time = int(
            _value(item, "upload_time", "uploadTime", "time", default=0)
        )
    except (TypeError, ValueError):
        upload_time = 0
    return GroupFile(
        file_id=file_id,
        file_name=file_name or "未命名文件",
        folder_path=folder_path,
        busid=busid,
        file_size=max(file_size, 0),
        upload_time=max(upload_time, 0),
    )


def parse_folder(item: Mapping[str, Any]) -> tuple[str, str] | None:
    folder_id = str(_value(item, "folder_id", "folderId", "id")).strip()
    folder_name = str(
        _value(item, "folder_name", "folderName", "name", default="未命名文件夹")
    ).strip()
    if not folder_id:
        return None
    return folder_id, folder_name or "未命名文件夹"


def _parse_folder_listing(
    payload: Mapping[str, Any],
    folder: GroupFolder,
) -> FolderListing:
    raw_files = payload.get("files") or []
    raw_folders = payload.get("folders") or []
    if not isinstance(raw_files, list):
        raw_files = []
    if not isinstance(raw_folders, list):
        raw_folders = []

    files: list[GroupFile] = []
    folders: list[GroupFolder] = []
    for item in raw_files:
        if isinstance(item, Mapping):
            parsed = parse_file(item, folder.full_path)
            if parsed:
                files.append(parsed)
    for item in raw_folders:
        if not isinstance(item, Mapping):
            continue
        parsed = parse_folder(item)
        if parsed:
            folder_id, folder_name = parsed
            folders.append(GroupFolder(folder_id, folder_name, folder.full_path))
    return FolderListing(folder, tuple(files), tuple(folders))


async def browse_group_folder(
    fetch_folder: Callable[[str], Awaitable[Mapping[str, Any]]],
    folder_path: str = "/",
) -> FolderListing:
    """Resolve a path one level at a time and list only its direct children.

    This intentionally behaves like ``ll`` instead of ``find``: browsing ``/``
    never fetches the contents of child folders, while browsing ``/aa`` fetches
    the root and then only the selected ``aa`` branch.
    """
    normalized_path = normalize_name(folder_path)
    segments = [segment for segment in normalized_path.split("/") if segment]
    current = GroupFolder("/", "", "")
    listing = _parse_folder_listing(await fetch_folder("/"), current)

    for segment in segments:
        matches = [
            folder
            for folder in listing.folders
            if normalize_name(folder.folder_name) == segment
        ]
        display_current = f"/{current.full_path}/" if current.full_path else "/"
        if not matches:
            raise ValueError(
                f"目录 {display_current} 下没有名为“{segment}”的直接子文件夹"
            )
        if len(matches) > 1:
            raise ValueError(
                f"目录 {display_current} 下有多个名为“{segment}”的子文件夹，无法确定"
            )
        current = matches[0]
        listing = _parse_folder_listing(await fetch_folder(current.folder_id), current)

    return listing


async def scan_group_files(
    fetch_folder: Callable[[str], Awaitable[Mapping[str, Any]]],
    *,
    max_depth: int = 8,
    max_items: int = 3000,
) -> ScanResult:
    """Breadth-first traversal of the OneBot group-file tree."""
    max_depth = max(0, max_depth)
    max_items = max(1, max_items)
    queue: deque[tuple[str, str, int]] = deque([("/", "", 0)])
    visited = {"/"}
    files: list[GroupFile] = []
    folders: list[GroupFolder] = [GroupFolder("/", "", "")]
    seen_items = 0
    truncated = False
    skipped_folders = 0

    while queue:
        folder_id, folder_path, depth = queue.popleft()
        try:
            payload = await fetch_folder(folder_id)
        except Exception:
            if folder_id == "/":
                raise
            skipped_folders += 1
            continue
        raw_files = payload.get("files") or []
        raw_folders = payload.get("folders") or []
        if not isinstance(raw_files, list):
            raw_files = []
        if not isinstance(raw_folders, list):
            raw_folders = []

        for raw_file in raw_files:
            seen_items += 1
            if seen_items > max_items:
                truncated = True
                break
            if isinstance(raw_file, Mapping):
                parsed = parse_file(raw_file, folder_path)
                if parsed:
                    files.append(parsed)
        if truncated:
            break

        for raw_folder in raw_folders:
            seen_items += 1
            if seen_items > max_items:
                truncated = True
                break
            if not isinstance(raw_folder, Mapping):
                continue
            parsed_folder = parse_folder(raw_folder)
            if not parsed_folder:
                continue
            child_id, child_name = parsed_folder
            if child_id in visited:
                continue
            visited.add(child_id)
            folders.append(GroupFolder(child_id, child_name, folder_path))
            if depth >= max_depth:
                skipped_folders += 1
                continue
            child_path = posixpath.join(folder_path, child_name).strip("/")
            queue.append((child_id, child_path, depth + 1))
        if truncated:
            break

    return ScanResult(
        files=tuple(files),
        folders=tuple(folders),
        truncated=truncated,
        skipped_folders=skipped_folders,
    )


def rank_matches(files: tuple[GroupFile, ...] | list[GroupFile], query: str) -> list[Match]:
    query_key = normalize_name(query)
    if not query_key:
        return []
    query_tokens = [part for part in query_key.replace("/", " ").split() if part]
    ranked: list[Match] = []

    for file in files:
        name_key = normalize_name(file.file_name)
        path_key = normalize_name(file.full_path)
        stem_key = normalize_name(posixpath.splitext(file.file_name)[0])
        score: int | None = None
        if path_key == query_key:
            score = 0
        elif name_key == query_key:
            score = 1
        elif stem_key == query_key:
            score = 2
        elif query_key in name_key:
            score = 3
        elif query_key in path_key:
            score = 4
        elif query_tokens and all(token in path_key for token in query_tokens):
            score = 5
        if score is not None:
            ranked.append(Match(file=file, score=score))

    ranked.sort(
        key=lambda match: (
            match.score,
            -match.file.upload_time,
            normalize_name(match.file.full_path),
        )
    )
    return ranked


def choose_unique(matches: list[Match]) -> GroupFile | None:
    """Choose only when the match is unambiguous; never guess between files."""
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0].file
    best_score = matches[0].score
    best = [match for match in matches if match.score == best_score]
    if best_score <= 2 and len(best) == 1:
        return best[0].file
    return None


def rank_folder_matches(
    folders: tuple[GroupFolder, ...] | list[GroupFolder],
    query: str,
) -> list[FolderMatch]:
    query_key = normalize_name(query)
    if query_key in {"", ".", "root", "根目录", "主目录"}:
        root = next((folder for folder in folders if folder.folder_id == "/"), None)
        return [FolderMatch(root, 0)] if root else []

    ranked: list[FolderMatch] = []
    for folder in folders:
        if folder.folder_id == "/":
            continue
        name_key = normalize_name(folder.folder_name)
        path_key = normalize_name(folder.full_path)
        score: int | None = None
        if path_key == query_key:
            score = 0
        elif name_key == query_key:
            score = 1
        elif query_key in path_key:
            score = 2
        if score is not None:
            ranked.append(FolderMatch(folder, score))
    ranked.sort(key=lambda match: (match.score, normalize_name(match.folder.full_path)))
    return ranked


def choose_unique_folder(matches: list[FolderMatch]) -> GroupFolder | None:
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0].folder
    best_score = matches[0].score
    best = [match for match in matches if match.score == best_score]
    if best_score <= 1 and len(best) == 1:
        return best[0].folder
    return None


def format_size(size: int) -> str:
    value = float(max(size, 0))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{int(size)} B"


def encode_local_upload(
    file_path: str | Path,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int,
) -> tuple[str, str]:
    """Read an allowed local file into a cross-host OneBot base64 source."""
    path = Path(file_path).expanduser().resolve(strict=True)
    roots = tuple(root.expanduser().resolve(strict=False) for root in allowed_roots)
    if not any(path == root or path.is_relative_to(root) for root in roots):
        raise PermissionError("只能上传当前会话工作区或 AstrBot 临时目录中的文件")
    if not path.is_file():
        raise ValueError("指定路径不是文件")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("不能上传空文件")
    if size > max(1, max_bytes):
        raise ValueError(f"文件过大：{format_size(size)}")
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"base64://{payload}", path.name
