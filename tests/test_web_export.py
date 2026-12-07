"""Formula 统一工作区文件导出核心逻辑与路由单元测试。"""
from __future__ import annotations

import base64
from pathlib import Path
import py_compile
import tempfile
import unittest

from formula.web_export import ExportError, create_export_dir, list_export_dirs, save_export_file


class FormulaWebExportTests(unittest.TestCase):
    def test_dirs_mkdir_save_overwrite_and_security(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listing = list_export_dirs(root, "")
            self.assertEqual(listing["dir"], "")
            self.assertIsNone(listing["parent"])

            mk = create_export_dir(root, "", "exports")
            self.assertEqual(mk["dir"], "exports")
            self.assertTrue(mk["created"])
            self.assertIn("exports", list_export_dirs(root, "")["dirs"])

            saved = save_export_file(root, rel_dir="exports/formula", filename="rules.json", content='{"ok":true}')
            self.assertEqual(saved["relative_path"], "exports/formula/rules.json")
            target = root / "exports" / "formula" / "rules.json"
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok":true}')

            with self.assertRaises(ExportError) as ctx:
                save_export_file(root, rel_dir="exports/formula", filename="rules.json", content="v2")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "file_exists")

            save_export_file(root, rel_dir="exports/formula", filename="rules.json", content="v2", overwrite=True)
            self.assertEqual(target.read_text(encoding="utf-8"), "v2")

            raw = b"%PDF-1.4\n\x00formula"
            save_export_file(
                root,
                rel_dir="exports",
                filename="manual.pdf",
                content=base64.b64encode(raw).decode("ascii"),
                encoding="base64",
            )
            self.assertEqual((root / "exports" / "manual.pdf").read_bytes(), raw)

            for bad in (
                {"rel_dir": "../outside", "filename": "a.json"},
                {"rel_dir": "C:/temp", "filename": "a.json"},
                {"rel_dir": ".git", "filename": "a.json"},
                {"rel_dir": "exports", "filename": "formula.db"},
            ):
                with self.assertRaises(ExportError) as err_ctx:
                    save_export_file(root, content="x", **bad)
                self.assertEqual(err_ctx.exception.status, 400)

    def test_app_syntax_and_static_assets(self):
        pkg_dir = Path(__file__).resolve().parents[1] / "formula"
        py_compile.compile(str(pkg_dir / "app.py"), doraise=True)
        src = (pkg_dir / "app.py").read_text(encoding="utf-8")
        for route in ("/api/export/dirs", "/api/export/mkdir", "/api/export/save"):
            self.assertIn(route, src)
        self.assertTrue((pkg_dir / "web" / "file-export.js").is_file())
        self.assertTrue((pkg_dir / "web" / "file-export.css").is_file())


if __name__ == "__main__":
    unittest.main()
