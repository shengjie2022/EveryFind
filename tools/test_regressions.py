"""关键数据正确性回归测试；运行时只使用临时资料库。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from everyfind import compute, db, legacy, qa, search, server, textutil  # noqa: E402
from everyfind.indexer import IndexManager  # noqa: E402
from everyfind.parsers.xlsx_parser import parse as parse_xlsx  # noqa: E402
from fastapi import HTTPException, UploadFile  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from io import BytesIO  # noqa: E402


class DataRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory(prefix="everyfind_regression_")
        cls.previous_data = os.environ.get("EVERYFIND_DATA")
        os.environ["EVERYFIND_DATA"] = str(Path(cls.temp.name) / "data")
        db.init_db()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.previous_data is None:
            os.environ.pop("EVERYFIND_DATA", None)
        else:
            os.environ["EVERYFIND_DATA"] = cls.previous_data
        db.close_thread_connection()
        cls.temp.cleanup()

    def setUp(self) -> None:
        db.reset_db()
        conn = db.connect()
        conn.execute("DELETE FROM roots")
        conn.commit()

    def add_file(self, text: str = "旧版内容") -> int:
        path = str(Path(self.temp.name) / "sample.txt")
        file_id = db.upsert_file(path, "sample.txt", ".txt", 10, 1.0)
        db.replace_chunks(file_id, [{"ord": 0, "loc_type": "line", "loc_label": "第 1 行",
                                     "loc_json": "{}", "text": text}], {})
        return file_id

    def test_failed_reindex_cannot_serve_old_content(self) -> None:
        file_id = self.add_file()
        self.assertTrue(search.search("旧版内容"))
        db.set_file_status(file_id, "error", "解析失败")
        self.assertEqual(search.search("旧版内容"), [])
        self.assertEqual(db.file_counts()["chunks"], 0)

    def test_failed_chunk_replacement_rolls_back(self) -> None:
        file_id = self.add_file()

        def broken_chunks():
            yield {"ord": 0, "loc_type": "line", "loc_label": "第 1 行",
                   "loc_json": "{}", "text": "新内容"}
            raise ValueError("模拟索引中断")

        with self.assertRaises(ValueError):
            db.replace_chunks(file_id, broken_chunks(), {})
        self.assertEqual([c["text"] for c in db.list_chunks(file_id)], ["旧版内容"])
        self.assertTrue(search.search("旧版内容"))
        self.assertEqual(db.connect().execute(
            'SELECT rowid FROM chunks_gram WHERE chunks_gram MATCH ?', ('"新内"',)
        ).fetchall(), [])

    def test_reset_keeps_roots_for_rebuild(self) -> None:
        db.add_root(str(Path(self.temp.name)), "folder")
        self.add_file()
        db.reset_db()
        self.assertEqual(len(db.list_roots()), 1)
        self.assertEqual(db.file_counts()["total"], 0)

    def test_numeric_parser_rejects_ambiguous_values(self) -> None:
        for value in ("1/2", "1.2.3", "10万元-20万元"):
            self.assertIsNone(compute.to_num(value), value)
        self.assertEqual(compute.to_num("￥32,000元"), 32000)
        self.assertEqual(compute.to_num("3.5 万元"), 35000)

    def test_uncomputed_formula_prevents_partial_total(self) -> None:
        import openpyxl

        path = Path(self.temp.name) / "formula.xlsx"
        workbook = openpyxl.Workbook()
        ws = workbook.active
        for row in (("项目", "预算（元）"), ("甲", 100), ("乙", 200), ("丙", "=100+200")):
            ws.append(row)
        workbook.save(path)
        workbook.close()

        real_load = openpyxl.load_workbook
        modes = []
        def tracked_load(*args, **kwargs):
            modes.append(kwargs.get("read_only"))
            return real_load(*args, **kwargs)
        with patch.object(openpyxl, "load_workbook", side_effect=tracked_load):
            chunks, meta = parse_xlsx(path)
        self.assertEqual(modes, [True, True])
        self.assertEqual(meta["sheet_count"], 1)
        self.assertTrue(any("未计算公式" in chunk.text for chunk in chunks))
        file_id = db.upsert_file(str(path), path.name, ".xlsx", path.stat().st_size, path.stat().st_mtime)
        db.replace_chunks(file_id, (chunk.to_dict() for chunk in chunks), meta)
        self.assertIsNone(compute.run("预算合计是多少", file_id=file_id))

    def test_parallel_answers_keep_equal_numbers(self) -> None:
        a = {"chunk_id": 1, "text": "A budget 100"}
        b = {"chunk_id": 2, "text": "B budget 100"}
        answer, cited = qa._extractive_answer(
            [a, b], "A and B budgets", ["A budget", "B budget"], "parallel",
            {"A budget": [a], "B budget": [b]},
        )
        self.assertEqual(cited, [1, 2])
        self.assertIn("B budget 100", answer)

    def test_llm_without_citation_falls_back_to_source(self) -> None:
        hit = {"chunk_id": 1, "file_id": 1, "file_name": "budget.txt", "file_path": "budget.txt",
               "file_ext": ".txt", "loc_type": "line", "loc_label": "第 1 行", "loc_json": "{}",
               "text": "预算是100元", "score": 1.0, "snippet": "预算是100元", "spans": []}
        cfg = {"llm": {"provider": "openai", "base_url": "http://localhost/v1", "model": "test"},
               "retrieve": {"top_k": 8, "candidates": 60, "max_context_chunks": 16}}
        with patch.object(qa.search_mod, "retrieve", return_value=[hit]), \
             patch.object(qa.compute, "run", return_value=None), \
             patch.object(qa.llm, "chat", return_value=("预算是100元", "")):
            result = qa.answer("预算是多少", cfg)
        self.assertEqual(result["mode"], "extractive")
        self.assertTrue(result["degraded"])
        self.assertEqual(result["cited"], [1])

        with patch.object(qa.search_mod, "retrieve", return_value=[hit]), \
             patch.object(qa.compute, "run", return_value=None), \
             patch.object(qa.llm, "chat", return_value=("预算是100元 [1]", "")):
            valid = qa.answer("预算是多少", cfg)
        self.assertEqual(valid["mode"], "llm")
        self.assertEqual(valid["cited"], [1])

        with patch.object(qa.search_mod, "retrieve", return_value=[hit]), \
             patch.object(qa.compute, "run", return_value=None), \
             patch.object(qa.llm, "chat", return_value=("预算是100元 [2]", "")):
            invalid = qa.answer("预算是多少", cfg)
        self.assertEqual(invalid["mode"], "extractive")

        with patch.object(qa.search_mod, "retrieve", return_value=[hit]), \
             patch.object(qa.compute, "run", return_value=None), \
             patch.object(qa.llm, "chat", return_value=("资料中未找到相关内容。", "")):
            no_answer = qa.answer("预算是多少", cfg)
        self.assertEqual(no_answer["mode"], "empty")
        self.assertEqual(no_answer["citations"], [])

    def test_reindex_changes_aggregate_cache_stamp(self) -> None:
        file_id = self.add_file()
        before = compute._file_stamp(db.connect(), file_id)
        time.sleep(0.01)
        db.replace_chunks(file_id, [{"ord": 0, "loc_type": "line", "loc_label": "第 1 行",
                                     "loc_json": "{}", "text": "新版内容"}], {})
        self.assertNotEqual(compute._file_stamp(db.connect(), file_id), before)

    def test_snippet_highlight_uses_snippet_coordinates(self) -> None:
        text = "甲" * 150 + "预算是300元" + "乙" * 150
        excerpt = textutil.snippet(text, "预算")
        self.assertNotEqual(textutil.highlight_spans(text, "预算"),
                            textutil.highlight_spans(excerpt, "预算"))
        self.assertEqual(excerpt[textutil.highlight_spans(excerpt, "预算")[0][0]:
                                 textutil.highlight_spans(excerpt, "预算")[0][1]], "预算")

    def test_incomplete_scan_is_not_treated_as_deletion(self) -> None:
        def failing_walk(*_args, **kwargs):
            kwargs["onerror"](OSError("模拟目录读取失败"))
            yield None

        with patch("everyfind.indexer.os.walk", failing_walk):
            with self.assertRaises(OSError):
                IndexManager()._walk(Path(self.temp.name))

    def test_missing_root_hides_stale_index(self) -> None:
        path = Path(self.temp.name) / "lost.txt"
        path.write_text("已丢失资料", encoding="utf-8")
        file_id = db.upsert_file(str(path), path.name, ".txt", path.stat().st_size, path.stat().st_mtime)
        db.replace_chunks(file_id, [{"ord": 0, "loc_type": "line", "loc_label": "第 1 行",
                                     "loc_json": "{}", "text": "已丢失资料"}], {})
        db.add_root(str(path), "file")
        path.unlink()
        manager = IndexManager()
        try:
            self.assertEqual(manager.rescan_roots()["unavailable"], 1)
            self.assertEqual(db.get_file(file_id)["status"], "error")
            self.assertEqual(search.search("已丢失资料"), [])
        finally:
            manager.stop()
            if manager._thread is not None:
                manager._thread.join(timeout=3)

    def test_history_is_not_silently_truncated(self) -> None:
        for n in range(501):
            db.add_history(f"问题 {n}", f"回答 {n}")
        self.assertEqual(db.count_history(), 501)
        self.assertEqual(db.list_history(limit=-1)[-1]["question"], "问题 0")
        client = TestClient(server.app, base_url="http://127.0.0.1:8765")
        try:
            first = client.get("/api/history?limit=100&offset=0").json()
            second = client.get("/api/history?limit=100&offset=100").json()
            self.assertEqual(first["total"], 501)
            self.assertEqual(len(first["items"]), 100)
            self.assertTrue({row["id"] for row in first["items"]}.isdisjoint(
                {row["id"] for row in second["items"]}))
        finally:
            client.close()

    def test_export_labels_match_answer_mode(self) -> None:
        computed = server._export_md("问题", "结果", [], "computed", "2026-01-01")
        degraded = server._export_md("问题", "结果", [], "extractive", "2026-01-01", True)
        self.assertIn("表格聚合计算", computed)
        self.assertIn("模型调用失败", degraded)

    def test_config_rejects_wrong_section_type(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            server.set_config({"llm": []})
        self.assertEqual(raised.exception.status_code, 400)

    def test_upload_size_limit_removes_partial_copy(self) -> None:
        upload = UploadFile(file=BytesIO(b"0123456789ABC"), filename="large.txt")
        with patch.object(server, "MAX_UPLOAD_BYTES", 12), \
             patch.object(server._mgr, "enqueue", return_value=0):
            result = server.upload([upload], "", "")
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertFalse((Path(self.temp.name) / "data" / "uploads" / "large.txt").exists())

    def test_upload_rejects_more_than_twenty_files(self) -> None:
        uploads = [UploadFile(file=BytesIO(b"x"), filename=f"{n}.txt") for n in range(21)]
        with self.assertRaises(HTTPException) as raised:
            server.upload(uploads, "", "")
        self.assertEqual(raised.exception.status_code, 413)

    def test_http_config_and_upload(self) -> None:
        client = TestClient(server.app, base_url="http://127.0.0.1:8765")
        try:
            self.assertEqual(client.post("/api/config", json={"llm": []}).status_code, 400)
            with patch.object(server._mgr, "enqueue", return_value=1):
                response = client.post("/api/upload", files={"files": ("http.txt", b"HTTP sample", "text/plain")})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["results"][0]["status"], "saved")
            self.assertTrue((Path(self.temp.name) / "data" / "uploads" / "http.txt").exists())
        finally:
            client.close()

    def test_legacy_converters_use_matching_office_api(self) -> None:
        calls = []

        class FakeDocument:
            def SaveAs2(self, output, FileFormat):
                calls.append(("SaveAs2", FileFormat))
                Path(output).touch()

            def SaveAs(self, output, FileFormat):
                calls.append(("SaveAs", FileFormat))
                Path(output).touch()

            def Close(self):
                pass

        class FakeApp:
            def __init__(self, name):
                calls.append(("app", name))
                def opened(kind):
                    calls.append(("open", kind))
                    return FakeDocument()

                self.Documents = types.SimpleNamespace(Open=lambda *_a, **_k: opened("Documents"))
                self.Workbooks = types.SimpleNamespace(Open=lambda *_a, **_k: opened("Workbooks"))
                self.Presentations = types.SimpleNamespace(Open=lambda *_a, **_k: opened("Presentations"))

            def Quit(self):
                pass

        parent = types.ModuleType("win32com")
        client = types.ModuleType("win32com.client")
        client.DispatchEx = FakeApp
        parent.client = client
        with patch.dict(sys.modules, {"win32com": parent, "win32com.client": client}):
            for ext, out_ext, app_name, opened, method, fmt in (
                (".doc", ".docx", "Word.Application", "Documents", "SaveAs2", 16),
                (".xls", ".xlsx", "Excel.Application", "Workbooks", "SaveAs", 51),
                (".ppt", ".pptx", "PowerPoint.Application", "Presentations", "SaveAs", 24),
            ):
                calls.clear()
                legacy._convert(Path(self.temp.name) / ("sample" + ext),
                                Path(self.temp.name) / ("converted" + out_ext))
                self.assertEqual(calls, [("app", app_name), ("open", opened), (method, fmt)])

    def test_indexer_search_and_rebuild_flow(self) -> None:
        source = Path(self.temp.name) / "live.txt"
        source.write_text("云舟项目验收通过", encoding="utf-8")
        db.add_root(str(source), "file")
        manager = IndexManager()
        try:
            self.assertEqual(manager.enqueue([source], "file", root=str(source)), 1)
            self.assertTrue(manager.wait_idle(10))
            self.assertTrue(search.search("云舟项目"))
            db.reset_db()
            self.assertEqual(len(db.list_roots()), 1)
            manager.rescan_roots()
            self.assertTrue(manager.wait_idle(10))
            self.assertTrue(search.search("验收通过"))
        finally:
            manager.stop()
            if manager._thread is not None:
                manager._thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
