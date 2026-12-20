# Rust CLI 测试夹具

## multi_year_set.ba_

模拟用友 U8 多年度账套备份集：一个 7z 固实（solid）归档，目录条目夹在文件中间。

```text
账套备份/2015/UFDATA_003_2015.bak   60000 字节
账套备份/2016/UFDATA_003_2016.bak   60000 字节
账套备份/2017/UFDATA_003_2017.bak   60000 字节
账套备份/说明.txt                      87 字节
```

`rust/tests/cli.rs::ba_7z_multi_year_set_extracts_every_file` 用它做回归：旧版 `sevenz-rust` 0.6.1 解压这类布局时，会不报错地漏掉最后一个年度的 `.bak` 和 `说明.txt`。

文件由 py7zr 1.1.0 生成（`tests/cli.rs` 的 `multi_year_fixture_files` 按同样的规则重建内容并逐字节比对）。需要重新生成时运行：

```python
import pathlib
import py7zr

src = pathlib.Path("账套备份")
for year in (2015, 2016, 2017):
    (src / str(year)).mkdir(parents=True, exist_ok=True)
    text = "".join(f"{year} 账套备份数据 {i:06d} ABCDEFGH\n" for i in range(1500))
    (src / str(year) / f"UFDATA_003_{year}.bak").write_text(text, encoding="utf-8", newline="\n")
(src / "说明.txt").write_text(
    "用友 U8 多年度账套备份说明\n2015、2016、2017 三个年度各一个 .bak。\n", encoding="utf-8", newline="\n"
)
with py7zr.SevenZipFile("multi_year_set.ba_", "w") as archive:
    archive.writeall(src, "账套备份")
```
