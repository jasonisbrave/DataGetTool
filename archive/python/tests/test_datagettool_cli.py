from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import gzip
import pytest

import datagettool_core as core
from datagettool_core import (
    ToolError,
    copy_split_companions,
    extract_ba,
    inspect_bak,
    process_xml,
    split_large_xml,
)


def test_inspect_unknown(tmp_path: Path):
    with pytest.raises(ToolError):
        inspect_bak(str(tmp_path / "missing.bak"))


def test_ba_gzip(tmp_path: Path):
    source = tmp_path / "backup.ba_"
    with gzip.open(source, "wb") as handle:
        handle.write(b"SQL Server backup bytes")
    output = tmp_path / "out"
    output.mkdir()
    result = extract_ba(str(source), str(output))
    assert result.get("ok") is True
    assert result.get("bak_files")


def test_xml_utf8(tmp_path: Path):
    source = tmp_path / "data.xml"
    source.write_text('<?xml version="1.0" encoding="utf-8"?><root />', encoding="utf-8")
    result = process_xml(str(source))
    assert result.get("ok") is True


def test_split_large_xml_keeps_every_top_level_element(tmp_path: Path):
    source = tmp_path / "big.xml"
    rows = "".join(
        f"<item><id>{i}</id><empty></empty><nested><a>1</a><b/></nested><item><deep/></item></item>"
        for i in range(12)
    )
    source.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><root><header><name>x</name></header>{rows}<tail/></root>',
        encoding="utf-8",
    )
    output = tmp_path / "split"
    output.mkdir()
    logs: list[str] = []
    files, error = split_large_xml(source, output, logs, max_lines=30, min_lines=10)
    assert error is None
    assert len(files) == 6
    roots = [ET.parse(name).getroot() for name in files]
    assert all(root.tag == "root" for root in roots)
    assert [child.tag for child in roots[0]] == ["header", "item", "item"]
    assert roots[-1].find("tail") is not None
    assert roots[0].find("item/nested/b") is not None
    assert roots[0].find("item/item/deep") is not None
    ids = [child.findtext("id") for root in roots for child in root if child.tag == "item"]
    assert ids == [str(i) for i in range(12)]


def test_split_large_xml_below_threshold(tmp_path: Path):
    source = tmp_path / "small.xml"
    source.write_text("<root><a>1</a><b>2</b></root>", encoding="utf-8")
    output = tmp_path / "split"
    output.mkdir()
    files, error = split_large_xml(source, output, [])
    assert (files, error) == ([], None)
    assert list(output.iterdir()) == []


def test_copy_split_companions_copies_and_skips_self(tmp_path: Path):
    (tmp_path / "公共档案.xml").write_text("<公共档案/>", encoding="utf-8")
    split = tmp_path / "拆分_1"
    split.mkdir()
    logs: list[str] = []
    copied = copy_split_companions(tmp_path, tmp_path / "总账.xml", split, logs)
    assert copied == [str(split / "公共档案.xml")]
    assert (split / "公共档案.xml").read_text(encoding="utf-8") == "<公共档案/>"
    assert (tmp_path / "公共档案.xml").exists()
    assert copy_split_companions(tmp_path, tmp_path / "公共档案.xml", split, logs) == []


def test_copy_split_companions_absent(tmp_path: Path):
    split = tmp_path / "拆分_1"
    split.mkdir()
    logs: list[str] = []
    assert copy_split_companions(tmp_path, tmp_path / "总账.xml", split, logs) == []
    assert any("公共档案.xml" in line for line in logs)
    assert list(split.iterdir()) == []


def test_process_xml_split_copies_converted_companion(tmp_path: Path, monkeypatch):
    (tmp_path / "公共档案.xml").write_text("<公共档案><单位名称>甲</单位名称></公共档案>", encoding="gbk")
    (tmp_path / "总账.xml").write_text(
        "<总账>" + "".join(f"<item>{i}</item>" for i in range(10)) + "</总账>", encoding="gbk"
    )
    real_split = core.split_large_xml
    monkeypatch.setattr(core, "split_large_xml", lambda p, out, logs: real_split(p, out, logs, max_lines=5, min_lines=2))
    result = process_xml(str(tmp_path / "总账.xml"), split_threshold_mb=0)
    assert len(result["split_files"]) == 2
    assert result["copied_files"] == [str(Path(result["split_folder"]) / "公共档案.xml")]
    companion = Path(result["copied_files"][0])
    assert companion.read_bytes() == (Path(result["converted_folder"]) / "公共档案.xml").read_bytes()
    assert companion.read_bytes() != (tmp_path / "公共档案.xml").read_bytes()
    assert (tmp_path / "公共档案.xml").exists() and (tmp_path / "总账.xml").exists()
