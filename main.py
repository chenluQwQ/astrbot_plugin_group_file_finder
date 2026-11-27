from __future__ import annotations

import asyncio
import json
import math
import posixpath
import re
import shlex
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

from .core.group_file_finder import (
    FolderListing,
    GroupFile,
    GroupFolder,
    ScanResult,
    browse_group_folder,
    choose_unique,
    choose_unique_folder,
    encode_local_upload,
    format_size,
    is_list_query,
    normalize_name,
    rank_folder_matches,
    rank_matches,
    scan_group_files,
)

@register(
    "group_file_finder",
    "chenluQwQ",
    "逐层浏览、递归查找和管理 QQ 群文件",
    "1.6.0",
)
class GroupFileFinderPlugin(Star):
    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
    ) -> None:
        super().__init__(context)
        self.config = config or {}
        self._cache: dict[tuple[str, str], tuple[float, ScanResult]] = {}
        self._last_write_at: dict[tuple[str, str], float] = {}
        self._write_locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _cfg_int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            return max(int(self.config.get(key, default)), minimum)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _group_id(event: AstrMessageEvent) -> str:
        return str(event.get_group_id() or "").strip()

    @staticmethod
    def _routing_params(event: AstrMessageEvent) -> dict[str, Any]:
        message_obj = getattr(event, "message_obj", None)
        self_id = getattr(message_obj, "self_id", None)
        if not self_id:
            raw = getattr(message_obj, "raw_message", None)
            if isinstance(raw, Mapping):
                self_id = raw.get("self_id")
        return {"self_id": self_id} if self_id else {}

    def _allowed(self, group_id: str) -> bool:
        allowed = self.config.get("allowed_group_ids") or []
        return not allowed or group_id in {str(item).strip() for item in allowed}

    @staticmethod
    def _self_id(event: AstrMessageEvent) -> str:
        message_obj = getattr(event, "message_obj", None)
        return str(getattr(message_obj, "self_id", "") or "")

    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_id() or "").strip()
        except Exception:
            return ""

    def _invalidate_group(self, group_id: str) -> None:
        for key in list(self._cache):
            if key[1] == group_id:
                self._cache.pop(key, None)

    def _purge_expired_cache(self) -> None:
        now = time.monotonic()
        for key, (expires_at, _) in list(self._cache.items()):
            if expires_at <= now:
                self._cache.pop(key, None)

    def _write_key(self, event: AstrMessageEvent, group_id: str) -> tuple[str, str]:
        return self._self_id(event), group_id

    def _cooldown_remaining(self, event: AstrMessageEvent, group_id: str) -> int:
        cooldown = self._cfg_int("write_cooldown_seconds", 0)
        if cooldown <= 0:
            return 0
        elapsed = time.monotonic() - self._last_write_at.get(
            self._write_key(event, group_id),
            -1e9,
        )
        return max(0, math.ceil(cooldown - elapsed))

    def _mark_write(self, event: AstrMessageEvent, group_id: str) -> None:
        self._last_write_at[self._write_key(event, group_id)] = time.monotonic()

    def _write_lock(self, event: AstrMessageEvent, group_id: str) -> asyncio.Lock:
        key = self._write_key(event, group_id)
        lock = self._write_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._write_locks[key] = lock
        return lock

    @staticmethod
    def _unwrap_data(response: Any) -> Mapping[str, Any]:
        if not isinstance(response, Mapping):
            raise RuntimeError("协议端返回了无法识别的数据")
        if "data" in response and ("status" in response or "retcode" in response):
            retcode = response.get("retcode", 0)
            if response.get("status") == "failed" or retcode not in (None, 0):
                message = response.get("message") or response.get("wording") or retcode
                raise RuntimeError(f"OneBot 调用失败：{message}")
            data = response.get("data")
            if isinstance(data, Mapping):
                return data
            raise RuntimeError("OneBot 响应中没有 data 对象")
        return response

    async def _call_action(
        self,
        event: AstrMessageEvent,
        action: str,
        **params: Any,
    ) -> Any:
        bot = getattr(event, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            api = getattr(bot, "api", None)
            call_action = getattr(api, "call_action", None)
        if not callable(call_action):
            raise RuntimeError("当前 AstrBot 平台没有可用的 OneBot call_action")
        params.update(self._routing_params(event))
        return await call_action(action, **params)

    async def _is_admin(self, event: AstrMessageEvent, group_id: str) -> bool:
        if str(getattr(event, "role", "")).lower() == "admin":
            return True
        user_id = self._sender_id(event)
        if not user_id:
            return False
        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id
        api_user_id: int | str = int(user_id) if user_id.isdigit() else user_id
        try:
            response = await self._call_action(
                event,
                "get_group_member_info",
                group_id=api_group_id,
                user_id=api_user_id,
                no_cache=False,
            )
            data = self._unwrap_data(response)
            return str(data.get("role") or "").lower() in {"owner", "admin"}
        except Exception as exc:
            logger.warning(f"检查群管理员权限失败：{exc}")
            return False

    async def _permission_error(
        self,
        event: AstrMessageEvent,
        group_id: str,
        *,
        admin_only: bool,
    ) -> str | None:
        if not admin_only:
            return None
        if await self._is_admin(event, group_id):
            return None
        return "这个操作只允许 AstrBot 管理员、群主或群管理员执行。"

    @staticmethod
    def _collect_file_components(components: list[Any] | None) -> list[Any]:
        found: list[Any] = []
        for component in components or []:
            if isinstance(component, Comp.File):
                found.append(component)
            elif isinstance(component, Comp.Reply):
                found.extend(
                    GroupFileFinderPlugin._collect_file_components(
                        getattr(component, "chain", None)
                    )
                )
        return found

    @staticmethod
    def _upload_name(component: Any, source: str) -> str:
        name = str(getattr(component, "name", "") or "").strip()
        if name:
            return name.replace("\\", "/").rsplit("/", 1)[-1]
        parsed = urlparse(source)
        candidate = unquote(parsed.path).replace("\\", "/").rsplit("/", 1)[-1]
        return candidate or "file.bin"

    @staticmethod
    async def _upload_source(component: Any) -> str:
        getter = getattr(component, "get_file", None)
        if callable(getter):
            source = await getter(allow_return_url=True)
        else:
            source = (
                getattr(component, "url", "")
                or getattr(component, "file_", "")
                or getattr(component, "file", "")
            )
        source = str(source or "").strip()
        if not source:
            raise RuntimeError("无法取得附件的下载地址或本地路径")
        return source

    async def _generated_upload_source(
        self,
        event: AstrMessageEvent,
        file_path: str,
    ) -> tuple[str, str]:
        from astrbot.core.utils.astrbot_path import (
            get_astrbot_system_tmp_path,
            get_astrbot_temp_path,
            get_astrbot_workspaces_path,
        )
        umo = event.unified_msg_origin
        try:
            from astrbot.core.workspace import (
                normalize_umo_for_workspace,
                resolve_workspace_root_for_umo,
            )

            workspace = (
                Path(get_astrbot_workspaces_path())
                / normalize_umo_for_workspace(umo)
            ).resolve(strict=False)
            db = getattr(self.context, "_db", None)
            if db is not None:
                try:
                    workspace = await resolve_workspace_root_for_umo(umo, db)
                except Exception:
                    pass
        except ImportError:
            try:
                from astrbot.core.tools.computer_tools.util import workspace_root

                workspace = workspace_root(umo)
            except (ImportError, AttributeError):
                legacy_name = re.sub(r'[:/\\<>"|?*\x00-\x1f]', "_", umo)
                workspace = (
                    Path(get_astrbot_workspaces_path()) / legacy_name
                ).resolve(strict=False)

        temp_root = Path(get_astrbot_temp_path()).resolve(strict=False)
        system_temp_root = Path(get_astrbot_system_tmp_path()).resolve(strict=False)
        allowed_roots = (workspace, temp_root, system_temp_root)
        raw_path = str(file_path or "").strip()
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = workspace / candidate
        candidate = candidate.resolve(strict=False)
        max_bytes = self._cfg_int("max_generated_upload_mb", 20, 1) * 1024 * 1024

        if candidate.exists():
            return await asyncio.to_thread(
                encode_local_upload,
                candidate,
                allowed_roots,
                max_bytes=max_bytes,
            )

        # The computer runtime may be remote. Download the generated file into
        # AstrBot's temp directory before converting it to a cross-host source.
        from astrbot.core.computer.computer_client import get_booter

        sandbox = await get_booter(self.context, umo)
        marker = await sandbox.shell.exec(
            f"test -f {shlex.quote(raw_path)} && echo '_astrbot_file_exists_'"
        )
        if "_astrbot_file_exists_" not in json.dumps(marker, ensure_ascii=False, default=str):
            raise FileNotFoundError(f"工作区文件不存在：{raw_path}")
        safe_name = Path(raw_path.replace("\\", "/")).name or "generated.bin"
        temp_root.mkdir(parents=True, exist_ok=True)
        downloaded = temp_root / f"group_upload_{uuid.uuid4().hex[:8]}_{safe_name}"
        await sandbox.download_file(raw_path, str(downloaded))
        try:
            return await asyncio.to_thread(
                encode_local_upload,
                downloaded,
                allowed_roots,
                max_bytes=max_bytes,
            )
        finally:
            downloaded.unlink(missing_ok=True)

    @staticmethod
    def _folder_candidates_text(matches) -> str:
        lines = ["找到多个可能的目标文件夹，请使用完整路径："]
        for index, match in enumerate(matches[:10], start=1):
            lines.append(f"{index}. /{match.folder.full_path}/")
        if len(matches) > 10:
            lines.append(f"……另有 {len(matches) - 10} 个结果未显示")
        return "\n".join(lines)

    @staticmethod
    def _command_tail(text: str, commands: tuple[str, ...]) -> str:
        text = str(text or "").strip()
        for command in commands:
            if text == command:
                return ""
            if text.startswith(f"{command} "):
                return text[len(command) :].strip()
        return ""

    async def _fetch_folder(
        self,
        event: AstrMessageEvent,
        group_id: int | str,
        folder_id: str,
    ) -> Mapping[str, Any]:
        if folder_id == "/":
            response = await self._call_action(
                event,
                "get_group_root_files",
                group_id=group_id,
            )
        else:
            response = await self._call_action(
                event,
                "get_group_files_by_folder",
                group_id=group_id,
                folder_id=folder_id,
            )
        return self._unwrap_data(response)

    async def _browse(
        self,
        event: AstrMessageEvent,
        group_id: str,
        folder_path: str = "/",
    ) -> FolderListing:
        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id

        async def fetch(folder_id: str) -> Mapping[str, Any]:
            return await self._fetch_folder(event, api_group_id, folder_id)

        return await browse_group_folder(fetch, folder_path)

    async def _resolve_folder(
        self,
        event: AstrMessageEvent,
        group_id: str,
        folder_path: str,
    ) -> GroupFolder:
        path = str(folder_path or "/").strip() or "/"
        try:
            return (await self._browse(event, group_id, path)).folder
        except ValueError:
            scan = await self._scan(event, group_id)
            matches = rank_folder_matches(scan.folders, path)
            folder = choose_unique_folder(matches)
            if folder:
                return folder
            if matches:
                raise ValueError(self._folder_candidates_text(matches))
            raise ValueError(f"没有找到群文件夹“{path}”。")

    async def _resolve_exact_file(
        self,
        event: AstrMessageEvent,
        group_id: str,
        query: str,
    ) -> tuple[GroupFile, ScanResult]:
        query = str(query or "").strip()
        if not query or is_list_query(query):
            raise ValueError("请提供完整文件名或路径。")
        scan = await self._scan(event, group_id)
        matches = rank_matches(scan.files, query)
        exact_matches = [match for match in matches if match.score <= 1]
        selected = choose_unique(exact_matches)
        if selected:
            return selected, scan
        if matches:
            raise ValueError(
                self._candidate_text(matches, scan)
                + "\n该操作要求精确文件名或完整路径。"
            )
        raise ValueError(f"没有在本群文件中找到“{query}”。")

    async def _scan(self, event: AstrMessageEvent, group_id: str) -> ScanResult:
        self._purge_expired_cache()
        message_obj = getattr(event, "message_obj", None)
        self_id = str(getattr(message_obj, "self_id", "") or "")
        cache_key = (self_id, group_id)
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]

        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id

        async def fetch(folder_id: str) -> Mapping[str, Any]:
            return await self._fetch_folder(event, api_group_id, folder_id)

        result = await scan_group_files(
            fetch,
            max_depth=self._cfg_int("max_depth", 8),
            max_items=self._cfg_int("max_scan_items", 3000, 1),
        )
        ttl = self._cfg_int("cache_seconds", 30)
        if ttl:
            self._cache[cache_key] = (now + ttl, result)
        return result

    async def _send_file(
        self,
        event: AstrMessageEvent,
        group_id: str,
        file: GroupFile,
    ) -> str:
        strategy = str(self.config.get("send_strategy", "auto")).strip().lower()
        if strategy not in {"auto", "file_id", "url"}:
            strategy = "auto"
        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id

        if strategy in {"auto", "file_id"}:
            try:
                await self._call_action(
                    event,
                    "send_group_msg",
                    group_id=api_group_id,
                    message=[
                        {
                            "type": "file",
                            "data": {
                                "file_id": file.file_id,
                                "name": file.file_name,
                            },
                        }
                    ],
                )
                return f"已发送群文件：{file.full_path}"
            except Exception as exc:
                if strategy == "file_id":
                    raise
                logger.warning(
                    f"群文件 {file.full_path} 使用 file_id 发送失败，将改用直链：{exc}"
                )

        response = await self._call_action(
            event,
            "get_group_file_url",
            group_id=api_group_id,
            file_id=file.file_id,
            busid=file.busid,
        )
        data = self._unwrap_data(response)
        url = str(data.get("url") or data.get("download_url") or "").strip()
        if not url:
            raise RuntimeError("协议端没有返回群文件下载链接")
        await event.send(
            MessageChain([Comp.File(name=file.file_name, url=url)])
        )
        return f"已发送群文件：{file.full_path}"

    def _candidate_text(self, matches, scan: ScanResult) -> str:
        limit = self._cfg_int("max_candidates", 10, 1)
        lines = ["找到多个可能的群文件，请给我更完整的文件名或“文件夹/文件名”："]
        for index, match in enumerate(matches[:limit], start=1):
            lines.append(
                f"{index}. {match.file.full_path}（{format_size(match.file.file_size)}）"
            )
        if len(matches) > limit:
            lines.append(f"……另有 {len(matches) - limit} 个结果未显示")
        if scan.truncated or scan.skipped_folders:
            lines.append("提示：本次扫描受配置上限限制，结果可能不完整。")
        return "\n".join(lines)

    def _folder_listing_text(self, listing: FolderListing) -> str:
        files = sorted(listing.files, key=lambda file: normalize_name(file.file_name))
        folders = sorted(
            listing.folders,
            key=lambda folder: normalize_name(folder.folder_name),
        )
        current = f"/{listing.folder.full_path}/" if listing.folder.full_path else "/"
        if not files and not folders:
            return f"当前目录：{current}\n这个目录是空的。"

        limit = self._cfg_int("max_list_items", 50, 1)
        entries: list[tuple[str, str]] = []
        for folder in folders:
            entries.append((normalize_name(folder.full_path), f"[目录] /{folder.full_path}/"))
        for file in files:
            entries.append(
                (
                    normalize_name(file.full_path),
                    f"[文件] /{file.full_path}（{format_size(file.file_size)}）",
                )
            )
        lines = [
            f"当前目录：{current}",
            f"直接包含 {len(files)} 个文件、{len(folders)} 个文件夹：",
        ]
        for index, (_, display) in enumerate(entries[:limit], start=1):
            lines.append(f"{index}. {display}")
        if len(entries) > limit:
            lines.append(
                f"……当前目录另有 {len(entries) - limit} 项未显示。"
            )
        if folders:
            lines.append("要进入子目录，请继续使用上面显示的完整目录路径。")
        return "\n".join(lines)

    async def _list_directory(self, event: AstrMessageEvent, folder_path: str) -> str:
        if not self.config.get("enabled", True):
            return "群文件查找插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件浏览目前只支持 AstrBot 的 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里浏览群文件；私聊不会跨群读取文件。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件查找。"
        listing = await self._browse(event, group_id, folder_path or "/")
        return self._folder_listing_text(listing)

    async def _lookup_and_send(
        self,
        event: AstrMessageEvent,
        query: str,
        *,
        send_file: bool = True,
    ) -> str:
        if not self.config.get("enabled", True):
            return "群文件查找插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件查找目前只支持 AstrBot 的 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里使用群文件查找；私聊不会跨群读取文件。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件查找。"
        query = str(query or "").strip()
        if is_list_query(query):
            return await self._list_directory(event, "/")
        scan = await self._scan(event, group_id)
        matches = rank_matches(scan.files, query)
        if not matches:
            suffix = "（扫描受配置上限限制，结果可能不完整）" if (
                scan.truncated or scan.skipped_folders
            ) else ""
            return f"没有在本群文件中找到“{query}”。{suffix}"
        selected = choose_unique(matches)
        if not selected:
            return self._candidate_text(matches, scan)
        if send_file:
            return await self._send_file(event, group_id, selected)
        return f"找到群文件：/{selected.full_path}（{format_size(selected.file_size)}）"

    async def _upload_from_event(
        self,
        event: AstrMessageEvent,
        folder_path: str,
        file_path: str = "",
    ) -> str:
        if not self.config.get("enabled", True):
            return "群文件插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件上传目前只支持 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里上传文件。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件功能。"
        permission_error = await self._permission_error(
            event,
            group_id,
            admin_only=bool(self.config.get("upload_admin_only", False)),
        )
        if permission_error:
            return permission_error

        file_path = str(file_path or "").strip()
        if file_path:
            source, file_name = await self._generated_upload_source(event, file_path)
        else:
            components = self._collect_file_components(event.get_messages())
            if not components:
                return "请提供工作区文件路径，或引用一条文件消息。"
            if len(components) > 1:
                names = [
                    str(getattr(item, "name", "") or "未命名文件")
                    for item in components
                ]
                return "一次只能上传一个文件；当前找到：\n" + "\n".join(
                    f"{index}. {name}" for index, name in enumerate(names, start=1)
                )
            component = components[0]
            source = await self._upload_source(component)
            file_name = self._upload_name(component, source)

        target_folder = await self._resolve_folder(
            event,
            group_id,
            folder_path or "/",
        )

        remaining = self._cooldown_remaining(event, group_id)
        if remaining:
            return f"写操作冷却中，请等待 {remaining} 秒后再试。"

        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id
        async with self._write_lock(event, group_id):
            remaining = self._cooldown_remaining(event, group_id)
            if remaining:
                return f"写操作冷却中，请等待 {remaining} 秒后再试。"
            await self._call_action(
                event,
                "upload_group_file",
                group_id=api_group_id,
                file=source,
                name=file_name,
                folder=target_folder.folder_id,
                upload_file=True,
            )
            self._mark_write(event, group_id)
            self._invalidate_group(group_id)

        display_folder = f"/{target_folder.full_path}/" if target_folder.full_path else "/"
        return f"已上传群文件：{display_folder}{file_name}"

    async def _delete_group_file(self, event: AstrMessageEvent, query: str) -> str:
        if not self.config.get("enabled", True):
            return "群文件插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件删除目前只支持 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里删除文件。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件功能。"
        permission_error = await self._permission_error(
            event,
            group_id,
            admin_only=bool(self.config.get("delete_admin_only", True)),
        )
        if permission_error:
            return permission_error
        selected, _ = await self._resolve_exact_file(event, group_id, query)
        remaining = self._cooldown_remaining(event, group_id)
        if remaining:
            return f"写操作冷却中，请等待 {remaining} 秒后再试。"

        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id
        async with self._write_lock(event, group_id):
            remaining = self._cooldown_remaining(event, group_id)
            if remaining:
                return f"写操作冷却中，请等待 {remaining} 秒后再试。"
            await self._call_action(
                event,
                "delete_group_file",
                group_id=api_group_id,
                file_id=selected.file_id,
            )
            self._mark_write(event, group_id)
            self._invalidate_group(group_id)
        return f"已删除群文件：/{selected.full_path}"

    async def _create_group_file_folder(
        self,
        event: AstrMessageEvent,
        parent_path: str,
        folder_name: str,
    ) -> str:
        if not self.config.get("enabled", True):
            return "群文件插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件夹创建目前只支持 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里创建群文件夹。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件功能。"
        permission_error = await self._permission_error(
            event,
            group_id,
            admin_only=bool(self.config.get("manage_admin_only", True)),
        )
        if permission_error:
            return permission_error
        name = str(folder_name or "").strip()
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            return "请提供不含路径分隔符的文件夹名称。"
        parent = await self._resolve_folder(event, group_id, parent_path or "/")
        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id
        async with self._write_lock(event, group_id):
            await self._call_action(
                event,
                "create_group_file_folder",
                group_id=api_group_id,
                name=name,
                parent_id=parent.folder_id,
            )
            self._mark_write(event, group_id)
            self._invalidate_group(group_id)
        created_path = posixpath.join(parent.full_path, name).strip("/")
        return f"已创建群文件夹：/{created_path}/"

    async def _move_group_file(
        self,
        event: AstrMessageEvent,
        source_path: str,
        target_folder_path: str,
    ) -> str:
        if not self.config.get("enabled", True):
            return "群文件插件当前已停用。"
        if event.get_platform_name() != "aiocqhttp":
            return "群文件移动目前只支持 aiocqhttp（OneBot 11）平台。"
        group_id = self._group_id(event)
        if not group_id:
            return "请在目标 QQ 群里移动群文件。"
        if not self._allowed(group_id):
            return "这个群未被允许使用群文件功能。"
        permission_error = await self._permission_error(
            event,
            group_id,
            admin_only=bool(self.config.get("manage_admin_only", True)),
        )
        if permission_error:
            return permission_error
        selected, scan = await self._resolve_exact_file(event, group_id, source_path)
        target = await self._resolve_folder(event, group_id, target_folder_path)
        source_parent = next(
            (
                folder
                for folder in scan.folders
                if normalize_name(folder.full_path)
                == normalize_name(selected.folder_path)
            ),
            None,
        )
        if source_parent is None:
            raise RuntimeError(f"无法确定 /{selected.full_path} 的父目录。")
        if source_parent.folder_id == target.folder_id:
            return "文件已经在目标文件夹中。"

        api_group_id: int | str = int(group_id) if group_id.isdigit() else group_id
        async with self._write_lock(event, group_id):
            await self._call_action(
                event,
                "move_group_file",
                group_id=api_group_id,
                file_id=selected.file_id,
                parent_directory=source_parent.folder_id,
                target_directory=target.folder_id,
            )
            self._mark_write(event, group_id)
            self._invalidate_group(group_id)
        destination = posixpath.join(target.full_path, selected.file_name).strip("/")
        return f"已移动群文件：/{selected.full_path} → /{destination}"

    @filter.command(
        "群文件",
        alias={"找群文件", "groupfile"},
        desc="搜索并发送当前 QQ 群文件",
    )
    async def group_file_command(
        self,
        event: AstrMessageEvent,
    ):
        query = self._command_tail(
            event.get_message_str(),
            ("群文件", "找群文件", "groupfile"),
        )
        try:
            message = await self._lookup_and_send(event, query)
        except Exception as exc:
            logger.exception("群文件查找失败")
            message = f"群文件查找失败：{exc}"
        yield event.plain_result(message)

    @filter.command(
        "群文件目录",
        alias={"群文件ll", "groupls"},
        desc="像 ll 一样列出群文件目录的直接子项",
    )
    async def list_group_file_directory_command(self, event: AstrMessageEvent):
        folder_path = self._command_tail(
            event.get_message_str(),
            ("群文件目录", "群文件ll", "groupls"),
        ) or "/"
        try:
            message = await self._list_directory(event, folder_path)
        except Exception as exc:
            logger.exception("群文件目录浏览失败")
            message = f"群文件目录浏览失败：{exc}"
        yield event.plain_result(message)

    @filter.command("群文件上传", desc="把当前消息或引用消息中的文件上传到群文件")
    async def upload_group_file_command(self, event: AstrMessageEvent):
        folder_path = self._command_tail(
            event.get_message_str(),
            ("群文件上传",),
        ) or "/"
        try:
            message = await self._upload_from_event(event, folder_path)
        except Exception as exc:
            logger.exception("群文件上传失败")
            message = f"群文件上传失败：{exc}"
        yield event.plain_result(message)

    @filter.command("群文件删除", desc="管理员直接删除精确匹配的群文件")
    async def delete_group_file_command(self, event: AstrMessageEvent):
        query = self._command_tail(
            event.get_message_str(),
            ("群文件删除",),
        )
        try:
            message = await self._delete_group_file(event, query)
        except Exception as exc:
            logger.exception("群文件删除失败")
            message = f"群文件删除失败：{exc}"
        yield event.plain_result(message)

    @filter.command("群文件刷新", desc="清除当前群的群文件列表缓存")
    async def refresh_group_file_cache(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("请在 QQ 群里使用这个命令。")
            return
        removed = 0
        for key in list(self._cache):
            if key[1] == group_id:
                self._cache.pop(key, None)
                removed += 1
        yield event.plain_result("群文件缓存已刷新。" if removed else "当前没有群文件缓存。")

    @filter.llm_tool(name="list_group_file_directory")
    async def list_group_file_directory_tool(
        self,
        event: AstrMessageEvent,
        folder_path: str,
    ):
        '''列出指定群文件目录的直接子项，不递归。先从“/”开始，进入子目录时传返回的完整路径；该路径也可用于上传。

        Args:
            folder_path(string): 完整目录路径，例如“/”“/aa”或“/aa/bb”
        '''
        if not self.config.get("enable_llm_tool", True):
            return "群文件浏览的 LLM 工具已在插件配置中关闭。"
        try:
            return await self._list_directory(event, folder_path)
        except Exception as exc:
            logger.exception("LLM 群文件目录浏览失败")
            return f"群文件目录浏览失败：{exc}"

    @filter.llm_tool(name="find_group_file")
    async def find_group_file_tool(self, event: AstrMessageEvent, query: str):
        '''按文件名、关键词或路径递归查找群文件，只返回路径，不发送文件。

        Args:
            query(string): 文件名、关键词或完整路径
        '''
        if not self.config.get("enable_llm_tool", True):
            return "群文件查找的 LLM 工具已在插件配置中关闭。"
        try:
            return await self._lookup_and_send(event, query, send_file=False)
        except Exception as exc:
            logger.exception("LLM 群文件查找失败")
            return f"群文件查找失败：{exc}"

    @filter.llm_tool(name="send_group_file")
    async def send_group_file_tool(self, event: AstrMessageEvent, file_path: str):
        '''把已有群文件发到聊天；不能用来移动文件。

        Args:
            file_path(string): 文件名或完整路径
        '''
        if not self.config.get("enable_llm_tool", True):
            return "群文件发送的 LLM 工具已在插件配置中关闭。"
        try:
            return await self._lookup_and_send(event, file_path, send_file=True)
        except Exception as exc:
            logger.exception("LLM 群文件发送失败")
            return f"群文件发送失败：{exc}"

    @filter.llm_tool(name="upload_group_file")
    async def upload_group_file_tool(
        self,
        event: AstrMessageEvent,
        folder_path: str = "/",
        file_path: str = "",
    ):
        '''上传当前/引用附件或工作区文件到指定群文件夹。

        Args:
            folder_path(string): 目标目录的完整路径或唯一名称
            file_path(string): 工作区文件路径；使用聊天附件时留空
        '''
        if not self.config.get("enable_llm_write_tools", True):
            return "群文件写入类 LLM 工具已在插件配置中关闭。"
        try:
            return await self._upload_from_event(event, folder_path, file_path)
        except Exception as exc:
            logger.exception("LLM 群文件上传失败")
            return f"群文件上传失败：{exc}"

    @filter.llm_tool(name="delete_group_file")
    async def delete_group_file_tool(
        self,
        event: AstrMessageEvent,
        query: str,
    ):
        '''管理员直接删除精确匹配的群文件。

        Args:
            query(string): 文件名或完整路径
        '''
        if not self.config.get("enable_llm_write_tools", True):
            return "群文件写入类 LLM 工具已在插件配置中关闭。"
        try:
            return await self._delete_group_file(event, query)
        except Exception as exc:
            logger.exception("LLM 群文件删除失败")
            return f"群文件删除失败：{exc}"

    @filter.llm_tool(name="create_group_file_folder")
    async def create_group_file_folder_tool(
        self,
        event: AstrMessageEvent,
        folder_name: str,
        parent_path: str = "/",
    ):
        '''在根目录或指定子目录中新建群文件夹。

        Args:
            folder_name(string): 新文件夹名称
            parent_path(string): 父目录完整路径，例如“/”或“/aa”
        '''
        if not self.config.get("enable_llm_write_tools", True):
            return "群文件写入类 LLM 工具已在插件配置中关闭。"
        try:
            return await self._create_group_file_folder(
                event,
                parent_path,
                folder_name,
            )
        except Exception as exc:
            logger.exception("LLM 群文件夹创建失败")
            return f"群文件夹创建失败：{exc}"

    @filter.llm_tool(name="move_group_file")
    async def move_group_file_tool(
        self,
        event: AstrMessageEvent,
        source_path: str,
        target_folder_path: str,
    ):
        '''把已有群文件直接移动到指定群文件夹。

        Args:
            source_path(string): 文件完整路径
            target_folder_path(string): 目标文件夹完整路径
        '''
        if not self.config.get("enable_llm_write_tools", True):
            return "群文件写入类 LLM 工具已在插件配置中关闭。"
        try:
            return await self._move_group_file(
                event,
                source_path,
                target_folder_path,
            )
        except Exception as exc:
            logger.exception("LLM 群文件移动失败")
            return f"群文件移动失败：{exc}"
