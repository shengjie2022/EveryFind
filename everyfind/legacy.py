"""旧版 Office 格式 (.doc/.ppt/.xls) 支持。

Windows 上若安装了 Microsoft Office，则通过 COM 自动转换为新版格式后解析；
未安装 Office 时给出明确提示，不影响其它格式。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .parsers.base import Chunk, ParseError


def office_available() -> bool:
    if os.name != "nt":
        return False
    try:
        import win32com.client  # noqa: F401
    except ImportError:
        return False
    return True


def _convert(path: Path, out_path: Path) -> None:
    """按 Word、Excel、PowerPoint 各自的对象模型进行转换。"""
    import win32com.client

    ext = path.suffix.lower()
    apps = {".doc": "Word.Application", ".xls": "Excel.Application",
            ".ppt": "PowerPoint.Application"}
    if ext not in apps:
        raise ParseError(f"不支持的旧版格式：{ext}")
    app = None
    document = None
    try:
        app = win32com.client.DispatchEx(apps[ext])
        if ext == ".doc":
            document = app.Documents.Open(str(path), ReadOnly=True)
            document.SaveAs2(str(out_path), FileFormat=16)  # DOCX
        elif ext == ".xls":
            document = app.Workbooks.Open(str(path), ReadOnly=True)
            document.SaveAs(str(out_path), FileFormat=51)  # XLSX
        else:
            document = app.Presentations.Open(str(path), ReadOnly=True, WithWindow=False)
            document.SaveAs(str(out_path), FileFormat=24)  # PPTX
    except Exception as exc:
        raise ParseError(f"旧版格式转换失败（需要本机安装 Microsoft Office）：{exc}") from exc
    finally:
        if document is not None:
            try:
                document.Close()
            except Exception:
                pass
        try:
            if app is not None:
                app.Quit()
        except Exception:
            pass
    if not out_path.exists():
        raise ParseError("旧版格式转换失败：未生成输出文件")


def parse_legacy(path: Path, opts: dict | None = None) -> tuple[list[Chunk], dict]:
    from .parsers import parse_file

    ext = path.suffix.lower()
    if not office_available():
        raise ParseError(
            f"{ext} 是旧版 Office 格式，需要本机安装 Microsoft Office 才能解析；"
            "也可以先用 Office 另存为新版格式再导入。"
        )

    converted_ext = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}.get(ext)
    if converted_ext is None:
        raise ParseError(f"不支持的旧版格式：{ext}")
    with tempfile.TemporaryDirectory(prefix="everyfind_conv_") as tmp:
        converted = Path(tmp) / (path.stem + converted_ext)
        _convert(path, converted)
        chunks, meta = parse_file(converted, opts)

    meta = dict(meta)
    meta["converted_from"] = ext
    return chunks, meta
