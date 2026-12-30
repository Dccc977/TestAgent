"""代码读取工具的路径边界测试。"""

from types import SimpleNamespace

from tools.code import list_code_files_value, read_code_file_value


def test_code_tools_read_inside_code_root(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "tools.code.get_settings",
        lambda: SimpleNamespace(CODE_ROOT=str(tmp_path)),
    )
    source = tmp_path / "inside.py"
    source.write_text("print('ok')", encoding="utf-8")

    assert read_code_file_value("inside.py") == "print('ok')"
    assert "inside.py" in list_code_files_value(".")


def test_code_tools_reject_path_outside_code_root(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "tools.code.get_settings",
        lambda: SimpleNamespace(CODE_ROOT=str(tmp_path)),
    )
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("secret", encoding="utf-8")

    result = read_code_file_value(str(outside))

    assert result.startswith("错误：路径超出 CODE_ROOT")
