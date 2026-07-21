import asyncio
import ast
import unittest
import base64
from pathlib import Path

from astrbot_plugin_group_file_finder.core.group_file_finder import (
    browse_group_folder,
    choose_unique,
    choose_unique_folder,
    encode_local_upload,
    is_list_query,
    rank_folder_matches,
    rank_matches,
    scan_group_files,
)


class GroupFileFinderTests(unittest.TestCase):
    def test_llm_tool_surface_matches_group_file_workflow(self):
        source = (Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        names = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                for keyword in decorator.keywords:
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                        names.add(keyword.value.value)
        self.assertEqual(
            names,
            {
                "list_group_file_directory",
                "find_group_file",
                "send_group_file",
                "upload_group_file",
                "delete_group_file",
                "create_group_file_folder",
                "move_group_file",
            },
        )

    def test_encode_local_upload_is_scoped_and_cross_host(self):
        generated = Path(__file__)
        source, name = encode_local_upload(
            generated,
            (generated.parent,),
            max_bytes=1024 * 1024,
        )
        self.assertEqual(name, generated.name)
        self.assertEqual(
            base64.b64decode(source.removeprefix("base64://")),
            generated.read_bytes(),
        )

    def test_encode_local_upload_rejects_file_outside_workspace(self):
        outside = Path(__file__).parent.parent / "main.py"
        with self.assertRaises(PermissionError):
            encode_local_upload(
                outside,
                (Path(__file__).parent,),
                max_bytes=1024 * 1024,
            )

    def test_ll_root_lists_only_direct_children(self):
        calls = []
        tree = {
            "/": {
                "files": [{"file_id": "zz", "file_name": "zz.txt"}],
                "folders": [
                    {"folder_id": "aa-id", "folder_name": "aa"},
                    {"folder_id": "bb-id", "folder_name": "bb"},
                ],
            },
            "aa-id": {
                "files": [{"file_id": "ccc", "file_name": "ccc.text"}],
                "folders": [],
            },
            "bb-id": {"files": [], "folders": []},
        }

        async def fetch(folder_id):
            calls.append(folder_id)
            return tree[folder_id]

        listing = asyncio.run(browse_group_folder(fetch, "/"))
        self.assertEqual(calls, ["/"])
        self.assertEqual([folder.full_path for folder in listing.folders], ["aa", "bb"])
        self.assertEqual([file.full_path for file in listing.files], ["zz.txt"])

    def test_ll_enters_only_requested_branch(self):
        calls = []
        tree = {
            "/": {
                "files": [{"file_id": "zz", "file_name": "zz"}],
                "folders": [
                    {"folder_id": "aa-id", "folder_name": "aa"},
                    {"folder_id": "bb-id", "folder_name": "bb"},
                ],
            },
            "aa-id": {
                "files": [
                    {"file_id": "ccc", "file_name": "ccc.text"},
                    {"file_id": "qwq", "file_name": "qwq.py"},
                ],
                "folders": [],
            },
            "bb-id": {"files": [], "folders": []},
        }

        async def fetch(folder_id):
            calls.append(folder_id)
            return tree[folder_id]

        listing = asyncio.run(browse_group_folder(fetch, "/aa"))
        self.assertEqual(calls, ["/", "aa-id"])
        self.assertEqual(
            [file.full_path for file in listing.files],
            ["aa/ccc.text", "aa/qwq.py"],
        )
        self.assertNotIn("bb-id", calls)

    def test_ll_rejects_unknown_path_segment(self):
        async def fetch(folder_id):
            self.assertEqual(folder_id, "/")
            return {"files": [], "folders": []}

        with self.assertRaisesRegex(ValueError, "missing"):
            asyncio.run(browse_group_folder(fetch, "/missing"))

    def test_list_query_aliases(self):
        for query in ("", "*", "全部", "所有文件", "群文件里有什么？", "有哪些"):
            with self.subTest(query=query):
                self.assertTrue(is_list_query(query))
        self.assertFalse(is_list_query("全部名单.xlsx"))

    def test_recursive_scan_and_path_match(self):
        tree = {
            "/": {
                "files": [{"file_id": "root", "file_name": "说明.txt"}],
                "folders": [{"folder_id": "docs", "folder_name": "资料"}],
            },
            "docs": {
                "files": [
                    {
                        "file_id": "guide",
                        "file_name": "入群指南.pdf",
                        "file_size": 2048,
                    }
                ],
                "folders": [],
            },
        }

        async def fetch(folder_id):
            return tree[folder_id]

        result = asyncio.run(scan_group_files(fetch))
        matches = rank_matches(result.files, "资料/入群指南.pdf")
        selected = choose_unique(matches)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.file_id, "guide")
        self.assertEqual(selected.full_path, "资料/入群指南.pdf")
        folder = choose_unique_folder(rank_folder_matches(result.folders, "资料"))
        self.assertIsNotNone(folder)
        self.assertEqual(folder.folder_id, "docs")

    def test_nested_folder_paths_are_indexed(self):
        tree = {
            "/": {
                "files": [],
                "folders": [{"folder_id": "a", "folder_name": "资料"}],
            },
            "a": {
                "files": [],
                "folders": [{"folder_id": "b", "folder_name": "归档"}],
            },
            "b": {"files": [], "folders": []},
        }

        async def fetch(folder_id):
            return tree[folder_id]

        result = asyncio.run(scan_group_files(fetch))
        folder = choose_unique_folder(
            rank_folder_matches(result.folders, "资料/归档")
        )
        self.assertIsNotNone(folder)
        self.assertEqual(folder.folder_id, "b")
        self.assertEqual(folder.full_path, "资料/归档")

    def test_duplicate_exact_names_are_ambiguous(self):
        tree = {
            "/": {
                "files": [],
                "folders": [
                    {"folder_id": "a", "folder_name": "甲"},
                    {"folder_id": "b", "folder_name": "乙"},
                ],
            },
            "a": {
                "files": [{"file_id": "1", "file_name": "名单.xlsx"}],
                "folders": [],
            },
            "b": {
                "files": [{"file_id": "2", "file_name": "名单.xlsx"}],
                "folders": [],
            },
        }

        async def fetch(folder_id):
            return tree[folder_id]

        result = asyncio.run(scan_group_files(fetch))
        self.assertIsNone(choose_unique(rank_matches(result.files, "名单.xlsx")))
        selected = choose_unique(rank_matches(result.files, "甲/名单.xlsx"))
        self.assertIsNotNone(selected)
        self.assertEqual(selected.file_id, "1")

    def test_unique_exact_match_beats_partial_matches(self):
        tree = {
            "/": {
                "files": [
                    {"file_id": "1", "file_name": "计划.pdf"},
                    {"file_id": "2", "file_name": "计划-旧版.pdf"},
                ],
                "folders": [],
            }
        }

        async def fetch(folder_id):
            return tree[folder_id]

        result = asyncio.run(scan_group_files(fetch))
        selected = choose_unique(rank_matches(result.files, "计划.pdf"))
        self.assertIsNotNone(selected)
        self.assertEqual(selected.file_id, "1")

    def test_folder_cycles_are_ignored(self):
        calls = []
        tree = {
            "/": {
                "files": [],
                "folders": [{"folder_id": "a", "folder_name": "A"}],
            },
            "a": {
                "files": [],
                "folders": [{"folder_id": "a", "folder_name": "A"}],
            },
        }

        async def fetch(folder_id):
            calls.append(folder_id)
            return tree[folder_id]

        asyncio.run(scan_group_files(fetch))
        self.assertEqual(calls, ["/", "a"])

    def test_unreadable_child_folder_does_not_abort_scan(self):
        tree = {
            "/": {
                "files": [{"file_id": "1", "file_name": "visible.txt"}],
                "folders": [{"folder_id": "blocked", "folder_name": "受限"}],
            }
        }

        async def fetch(folder_id):
            if folder_id == "blocked":
                raise RuntimeError("permission denied")
            return tree[folder_id]

        result = asyncio.run(scan_group_files(fetch))
        self.assertEqual([file.file_id for file in result.files], ["1"])
        self.assertEqual(result.skipped_folders, 1)


if __name__ == "__main__":
    unittest.main()
