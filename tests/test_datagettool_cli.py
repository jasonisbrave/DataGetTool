from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import gzip
import pytest

from datagettool_core import ToolError, extract_ba, inspect_bak, process_xml, split_large_xml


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
