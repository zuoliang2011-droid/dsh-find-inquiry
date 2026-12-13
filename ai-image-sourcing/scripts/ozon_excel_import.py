"""把欧众选品表（xlsx）导入成一条条待询价商品。

口径：**一行 = 一个待询价商品**，图片嵌在该行单元格里，另有商品链接一列。

只读 xlsx 的 zip 结构，不引入 openpyxl：离线测试只带 Pillow，
而且绘图锚点（``xdr:from/xdr:row``）比 openpyxl 的 ``_data()`` 更稳
（后者第二次取值会因为文件句柄关闭直接报错）。
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

_NS = {
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
}

# 表头关键词：按顺序匹配，先到先得。用户的实际表头可能带单位或括号，用包含判断。
_URL_HEADERS = ("链接", "网址", "地址", "url", "link")
_TITLE_HEADERS = ("商品名称", "产品名称", "名称", "标题", "商品", "产品", "title", "name")
_SPEC_HEADERS = ("规格", "型号", "尺寸", "包装尺寸", "外箱尺寸", "sku", "spec")
_PRICE_HEADERS = ("参考价", "价格", "售价", "单价", "price")
_IMAGE_HEADERS = ("图片", "主图", "图", "image", "photo")

# WPS / 新版 Excel 的「图片放在单元格内」：单元格里是 =DISPIMG("ID_...",1)，
# 图片本体在 xl/cellimages.xml 里按 ID 登记，不在 drawing 锚点里。
_DISPIMG = re.compile(r'DISPIMG\("(ID_[0-9A-Fa-f]+)"')
_CELLIMAGES = "xl/cellimages.xml"
_CELLIMAGES_RELS = "xl/_rels/cellimages.xml.rels"

_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "png",
    b"\xff\xd8\xff": "jpg",
    b"GIF8": "gif",
    b"BM": "bmp",
}


class WorkbookUnreadable(ValueError):
    """不是可读的 xlsx（旧版 .xls、损坏文件、缺少工作表）。"""


@dataclass(frozen=True)
class ExcelItem:
    """一行可导入的商品。"""

    row: int
    title: str
    url: str
    specs: str
    image: Path
    image_sha256: str
    image_bytes: int
    reference_price: str = ""


@dataclass(frozen=True)
class ExcelSkip:
    """被跳过的一行，带可读原因（导入报告要能解释「为什么少了」）。"""

    row: int
    reason: str


@dataclass(frozen=True)
class ExcelImport:
    items: tuple[ExcelItem, ...]
    skipped: tuple[ExcelSkip, ...]

    def summary(self) -> str:
        lines = [f"导入 {len(self.items)} 行，跳过 {len(self.skipped)} 行"]
        for item in self.items:
            lines.append(f"  第 {item.row} 行 → {item.title or '(无标题)'} | {item.url}")
        for skip in self.skipped:
            lines.append(f"  第 {skip.row} 行跳过：{skip.reason}")
        return "\n".join(lines)


def import_workbook(path: str | Path, out_dir: str | Path, *, sheet: int = 0,
                    price_column: str = "") -> ExcelImport:
    """把第一张（或指定）工作表转成待询价商品，图片落到 ``out_dir/images``。"""
    source = Path(path)
    destination = Path(out_dir)
    if source.suffix.lower() == ".xls":
        raise WorkbookUnreadable("旧版 .xls 请先另存为 .xlsx")
    try:
        archive_context = zipfile.ZipFile(source)
    except (zipfile.BadZipFile, OSError) as error:
        raise WorkbookUnreadable("这个文件不是可读的 xlsx（损坏或不是表格）") from error
    with archive_context as archive:
        cells, images = _read_sheet(archive, sheet)
    if not cells:
        raise WorkbookUnreadable("工作表里没有可读的单元格")

    header_row, columns = _locate_columns(cells, images)
    if price_column:
        letter = price_column.strip().upper()
        if not re.fullmatch(r"[A-Z]{1,3}", letter):
            raise WorkbookUnreadable("参考价列必须是列字母，例如 C")
        columns["price"] = _column_index(letter)
    if "url" not in columns and "title" not in columns:
        raise WorkbookUnreadable("表头里没有找到链接列或商品名称列")

    images_dir = destination / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    items: list[ExcelItem] = []
    skipped: list[ExcelSkip] = []
    seen_urls: dict[str, int] = {}
    seen_hashes: dict[str, int] = {}
    for row in sorted(cells):
        if row <= header_row:
            continue
        values = cells[row]
        if not any(str(value).strip() for value in values.values()):
            continue
        url = str(values.get(columns.get("url", -1), "")).strip()
        title = str(values.get(columns.get("title", -1), "")).strip()
        specs = str(values.get(columns.get("specs", -1), "")).strip()
        price = str(values.get(columns.get("price", -1), "")).strip()
        anchored = images.get(row) or {}
        blob = anchored.get(columns.get("image", -1)) or next(iter(anchored.values()), None)
        if blob is None:
            skipped.append(ExcelSkip(row, "该行没有嵌入图片"))
            continue
        data, extension = blob
        if extension == "ambiguous":
            skipped.append(ExcelSkip(row, "同一单元格关联多张不同图片"))
            continue
        digest = hashlib.sha256(data).hexdigest()
        if not url:
            skipped.append(ExcelSkip(row, "该行没有商品链接"))
            continue
        if url in seen_urls:
            skipped.append(ExcelSkip(row, f"链接与第 {seen_urls[url]} 行重复"))
            continue
        if digest in seen_hashes:
            skipped.append(ExcelSkip(row, f"图片与第 {seen_hashes[digest]} 行重复"))
            continue
        image_path = images_dir / f"row-{row}.{extension}"
        image_path.write_bytes(data)
        seen_urls[url] = row
        seen_hashes[digest] = row
        items.append(ExcelItem(row=row, title=title, url=url, specs=specs, image=image_path,
                               image_sha256=digest, image_bytes=len(data),
                               reference_price=price))
    return ExcelImport(items=tuple(items), skipped=tuple(skipped))


# --------------------------------------------------------------------- 解析


def _read_sheet(archive: zipfile.ZipFile, sheet: int):
    shared = _shared_strings(archive)
    sheet_part = _sheet_part(archive, sheet)
    cells, dispimg, rich_cells = _sheet_cells(archive, sheet_part, shared)
    images = _sheet_images(archive, sheet_part)
    if rich_cells:
        rich_media = _rich_cell_images(archive)
        for (row, column), index in rich_cells.items():
            if index in rich_media:
                blob = rich_media[index]
                _record_image(images, row, column, blob)
    if dispimg:
        media = _cell_images(archive)
        if not media:
            # 单元格里写着 =DISPIMG(...) 但整个包没有 cellimages：
            # 多半是这张表在 Excel 里另存过，图片已经丢了。直接说清楚，
            # 否则只会看到「每一行都没有嵌入图片」，误以为是解析器不认。
            raise WorkbookUnreadable(
                "这张表的图片是 WPS「放在单元格内」的单元格图，但文件里已经没有图片数据"
                "（多半在 Excel 里另存过，图片被丢了）。请用 WPS 保存的原文件。")
        for row, columns in dispimg.items():
            for column, ident in columns.items():
                blob = media.get(ident)
                if blob is not None:
                    _record_image(images, row, column, blob)
    return cells, images


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings = []
    for item in root.findall("main:si", _NS):
        strings.append("".join(node.text or "" for node in item.iter(f"{{{_NS['main']}}}t")))
    return strings


def _sheet_part(archive: zipfile.ZipFile, index: int) -> str:
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    sheets = workbook.findall("main:sheets/main:sheet", _NS)
    if not sheets:
        raise WorkbookUnreadable("工作簿里没有工作表")
    if index >= len(sheets):
        raise WorkbookUnreadable(f"工作簿只有 {len(sheets)} 张工作表")
    relation_id = sheets[index].get(f"{{{_NS['r']}}}id")
    rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    for relation in rels.findall("rel:Relationship", _NS):
        if relation.get("Id") == relation_id:
            target = relation.get("Target", "").lstrip("/")
            return target if target.startswith("xl/") else f"xl/{target}"
    raise WorkbookUnreadable("工作表关系缺失")


def _sheet_cells(archive: zipfile.ZipFile, part: str, shared: list[str]):
    root = ET.fromstring(archive.read(part))
    cells: dict[int, dict[int, str]] = {}
    dispimg: dict[int, dict[int, str]] = {}
    rich_cells: dict[tuple[int, int], str] = {}
    for cell in root.iter(f"{{{_NS['main']}}}c"):
        reference = cell.get("r") or ""
        match = re.fullmatch(r"([A-Z]+)(\d+)", reference)
        if match is None:
            continue
        column = _column_index(match.group(1))
        row = int(match.group(2))
        formula = cell.find("main:f", _NS)
        source = (formula.text or "") if formula is not None else ""
        if "DISPIMG" in source:
            match = _DISPIMG.search(source)
            if match:
                dispimg.setdefault(row, {})[column] = match.group(1)
            continue
        kind = cell.get("t")
        if kind == "e" and (metadata_index := cell.get("vm")):
            rich_cells[row, column] = metadata_index
            continue
        text = ""
        if kind == "inlineStr":
            text = "".join(node.text or "" for node in cell.iter(f"{{{_NS['main']}}}t"))
        else:
            value = cell.find("main:v", _NS)
            if value is not None and value.text is not None:
                raw = value.text
                text = shared[int(raw)] if kind == "s" and raw.isdigit() and int(raw) < len(shared) else raw
        if "DISPIMG" in text:
            match = _DISPIMG.search(text)
            if match:
                dispimg.setdefault(row, {})[column] = match.group(1)
            continue
        if text.strip():
            cells.setdefault(row, {})[column] = text
    return cells, dispimg, rich_cells


def _rich_cell_images(archive: zipfile.ZipFile) -> dict[str, bytes]:
    """Resolve Excel's one-based cell vm index through embedded local-image relationships."""
    base = "xl/richData/"
    rel_part = base + "richValueRel.xml"
    try:
        metadata = ET.fromstring(archive.read("xl/metadata.xml"))
        structures = list(ET.fromstring(archive.read(base + "rdrichvaluestructure.xml")))
        values = list(ET.fromstring(archive.read(base + "rdrichvalue.xml")))
        references = list(ET.fromstring(archive.read(rel_part)))
        relations = ET.fromstring(archive.read(base + "_rels/richValueRel.xml.rels"))
    except KeyError:
        return {}
    types = metadata.findall("main:metadataTypes/main:metadataType", _NS)
    future = metadata.findall("main:futureMetadata[@name='XLRICHVALUE']/main:bk", _NS)
    embedded = {
        relation.get("Id"): _resolve(rel_part, relation.get("Target", ""))
        for relation in relations.findall("rel:Relationship", _NS)
        if (relation.get("Type", "").endswith("/image") and relation.get("Target")
            and relation.get("TargetMode") != "External")
    }

    def at(items, index):
        if not index or not index.isascii() or not index.isdecimal():
            raise ValueError("invalid image index")
        return items[int(index)]

    images = {}
    for index, block in enumerate(metadata.findall("main:valueMetadata/main:bk", _NS), 1):
        records = block.findall("main:rc", _NS)
        if len(records) != 1:
            continue
        record = records[0]
        try:
            type_index = int(record.get("t", "0"))
            if type_index < 1 or types[type_index - 1].get("name") != "XLRICHVALUE":
                continue
            pointer = at(future, record.get("v")).find(".//{*}rvb")
            if pointer is None:
                continue
            value = at(values, pointer.get("i"))
            structure = at(structures, value.get("s"))
            keys = [key.get("n") for key in structure]
            if structure.get("t") != "_localImage" or keys.count("_rvRel:LocalImageIdentifier") != 1:
                continue
            field = list(value)[keys.index("_rvRel:LocalImageIdentifier")]
            relation = at(references, field.text).get(f"{{{_NS['r']}}}id")
            member = embedded[relation]
            if not member.startswith("xl/") or archive.getinfo(member).file_size > 5 * 1024 * 1024:
                continue
            blob = archive.read(member)
            if _extension(blob) in {"png", "jpg", "jpeg"}:
                images[str(index)] = blob
        except (IndexError, KeyError, ValueError):
            continue
    return images


def _resolve(part: str, target: str) -> str:
    """把关系里的 Target 解析成包内路径（相对路径按所在 part 的目录解析）。"""
    if target.startswith("/"):
        return target.lstrip("/")
    base = part.rsplit("/", 1)[0] if "/" in part else ""
    return posixpath.normpath(posixpath.join(base, target))


def _sheet_images(archive: zipfile.ZipFile, part: str) -> dict[int, dict[int, tuple[bytes, str]]]:
    """锚点行/列 → 图片字节。不同图片共用锚点时保留冲突状态。"""
    root = ET.fromstring(archive.read(part))
    drawing = root.find("main:drawing", _NS)
    if drawing is None:
        return {}
    relation_id = drawing.get(f"{{{_NS['r']}}}id")
    rels_path = f"{part.rsplit('/', 1)[0]}/_rels/{part.rsplit('/', 1)[1]}.rels"
    relations = ET.fromstring(archive.read(rels_path))
    drawing_part = None
    for relation in relations.findall("rel:Relationship", _NS):
        if relation.get("Id") == relation_id:
            drawing_part = _resolve(part, relation.get("Target", ""))
            break
    if drawing_part is None:
        return {}
    drawing_root = ET.fromstring(archive.read(drawing_part))
    media = _drawing_media(archive, drawing_part)

    images: dict[int, dict[int, tuple[bytes, str]]] = {}
    anchors = (drawing_root.findall("xdr:oneCellAnchor", _NS)
               + drawing_root.findall("xdr:twoCellAnchor", _NS))
    for anchor in anchors:
        origin = anchor.find("xdr:from", _NS)
        if origin is None:
            continue
        row_node, col_node = origin.find("xdr:row", _NS), origin.find("xdr:col", _NS)
        if row_node is None or col_node is None:
            continue
        blob = anchor.find(".//a:blip", _NS)
        if blob is None:
            continue
        data = media.get(blob.get(f"{{{_NS['r']}}}embed", ""))
        if data is None:
            continue
        row = int(row_node.text or 0) + 1  # 锚点是 0 起，行号按 1 起算
        column = int(col_node.text or 0) + 1
        _record_image(images, row, column, data)
    return images


def _record_image(images, row, column, data):
    columns = images.setdefault(row, {})
    existing = columns.setdefault(column, (data, _extension(data)))
    if existing[0] != data:
        columns[column] = (b"", "ambiguous")


def _drawing_media(archive: zipfile.ZipFile, drawing_part: str) -> dict[str, bytes]:
    rels_path = f"{drawing_part.rsplit('/', 1)[0]}/_rels/{drawing_part.rsplit('/', 1)[1]}.rels"
    try:
        relations = ET.fromstring(archive.read(rels_path))
    except KeyError:
        return {}
    media: dict[str, bytes] = {}
    for relation in relations.findall("rel:Relationship", _NS):
        target = relation.get("Target", "")
        if relation.get("TargetMode") == "External" or not target:
            continue
        try:
            media[relation.get("Id", "")] = archive.read(_resolve(drawing_part, target))
        except KeyError:
            continue
    return media


def _cell_images(archive: zipfile.ZipFile) -> dict[str, bytes]:
    """DISPIMG 的图片池：ID_xxx → 图片字节。"""
    try:
        root = ET.fromstring(archive.read(_CELLIMAGES))
        relations = ET.fromstring(archive.read(_CELLIMAGES_RELS))
    except KeyError:
        return {}
    targets = {}
    for relation in relations.findall("rel:Relationship", _NS):
        target = relation.get("Target", "")
        if relation.get("TargetMode") == "External" or not target:
            continue
        targets[relation.get("Id", "")] = _resolve(_CELLIMAGES, target)
    media: dict[str, bytes] = {}
    for picture in root.iter():
        if not picture.tag.endswith("}pic"):
            continue
        name = None
        for node in picture.iter():
            if node.tag.endswith("}cNvPr"):
                name = node.get("name") or ""
                break
        blob = None
        for node in picture.iter():
            if node.tag.endswith("}blip"):
                blob = node.get(f"{{{_NS['r']}}}embed")
                break
        if not name or not blob or blob not in targets:
            continue
        try:
            media[name] = archive.read(targets[blob])
        except KeyError:
            continue
    return media


def _extension(data: bytes) -> str:
    for magic, extension in _MAGIC.items():
        if data.startswith(magic):
            return extension
    return "bin"


def _column_index(letters: str) -> int:
    index = 0
    for letter in letters:
        index = index * 26 + (ord(letter) - ord("A") + 1)
    return index


def _locate_columns(cells: dict[int, dict[int, str]],
                    images: dict[int, dict[int, tuple[bytes, str]]] | None = None
                    ) -> tuple[int, dict[str, int]]:
    """找表头行并映射出 url/title/specs/image 四类列。

    用户的表很可能**没有表头**（第 1 行就是商品）。所以先判断候选表头行
    是不是数据：里面有网址、有嵌入图、或有长文本，就当数据，表头行记 0。
    """
    images = images or {}
    candidate = None
    for row in sorted(cells)[:10]:
        if len({str(value).strip() for value in cells[row].values()}) >= 2:
            candidate = row
            break
    if candidate is None:
        return 0, {}

    looks_like_data = bool(images.get(candidate)) or any(
        re.match(r"https?://", str(value).strip()) or len(str(value).strip()) > 25
        for value in cells[candidate].values()
    )
    if looks_like_data:
        return 0, _infer_columns(cells, images)

    columns: dict[str, int] = {}
    for column, value in sorted(cells[candidate].items()):
        text = str(value).strip().lower()
        for key, keywords in (("url", _URL_HEADERS), ("title", _TITLE_HEADERS),
                              ("specs", _SPEC_HEADERS), ("price", _PRICE_HEADERS),
                              ("image", _IMAGE_HEADERS)):
            if key in columns:
                continue
            if any(keyword in text for keyword in keywords):
                columns[key] = column
                break
    if "url" in columns or "title" in columns:
        return candidate, {**{key: value for key, value in _infer_columns(cells, images).items()
                              if key not in columns}, **columns}
    return candidate, {**_infer_columns(cells, images), **columns}


def _infer_columns(cells: dict[int, dict[int, str]],
                   images: dict[int, dict[int, tuple[bytes, str]]]) -> dict[str, int]:
    """无表头时按内容推断：网址列、最长文本列、图片列、长宽高列。"""
    widths: dict[int, int] = {}
    for row, values in cells.items():
        for column, value in values.items():
            widths[column] = max(widths.get(column, 0), len(str(value).strip()))
    url_column = None
    for column in sorted(widths):
        hits = sum(1 for values in cells.values()
                   if re.match(r"https?://", str(values.get(column, "")).strip()))
        if hits and (url_column is None or hits > url_column[1]):
            url_column = (column, hits)
    inferred: dict[str, int] = {}
    if url_column:
        inferred["url"] = url_column[0]
        # 参考价：紧挨在网址左边、且多数值带小数点的数字列（真实表 C 列就是这样）。
        neighbour = url_column[0] - 1
        numeric = [str(values.get(neighbour, "")).strip() for values in cells.values()
                   if str(values.get(neighbour, "")).strip()]
        if numeric and sum(1 for value in numeric if re.fullmatch(r"[0-9]+\.[0-9]+", value)) * 2 >= len(numeric):
            inferred["price"] = neighbour
    specs_column = None
    for column in sorted(widths):
        if sum(1 for values in cells.values() if "长:" in str(values.get(column, ""))
               and "宽:" in str(values.get(column, ""))) >= 2:
            specs_column = column
            break
    if specs_column is not None:
        inferred["specs"] = specs_column
    # 标题列：排除网址与尺寸后，取值个数最多的那一列（再按宽度兜底），
    # 不能只按最长文本 —— 「长:10.0,宽:20.0,高:30.0」比标题还长。
    distinct = {column: len({str(values[column]).strip() for values in cells.values() if column in values})
                for column in widths}
    title_column = None
    for column, count in sorted(distinct.items(), key=lambda item: (-item[1], -widths[item[0]])):
        if column in (inferred.get("url"), specs_column) or widths[column] < 4 or count < 2:
            continue
        title_column = column
        break
    if title_column is not None:
        inferred["title"] = title_column
    if images:
        busiest = max(((column, sum(1 for row in images.values() if column in row))
                       for row in images.values() for column in row), default=None, key=lambda item: item[1])
        if busiest:
            inferred["image"] = busiest[0]
    return inferred


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="把欧众选品表导入成待询价商品")
    parser.add_argument("xlsx")
    parser.add_argument("--out", default="import-out")
    parser.add_argument("--sheet", type=int, default=0)
    arguments = parser.parse_args(argv)
    report = import_workbook(arguments.xlsx, arguments.out, sheet=arguments.sheet)
    print(report.summary())
    return 0 if report.items else 1


if __name__ == "__main__":
    raise SystemExit(main())
