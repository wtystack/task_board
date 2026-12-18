"""Save files attached in a chat so the answering Claude can read (and edit) them.

Images, PDFs and text files are saved as they are, minus hidden metadata.
Word, PowerPoint and Excel files are kept (cleaned of author names) plus a PDF rendering made
by LibreOffice, so Claude sees pictures and layout; without LibreOffice, a text version instead.
"""
import html
import io
import os
import re
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

from privacy import strip_metadata

IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
TEXT_EXT = {"txt", "md", "markdown", "csv", "tsv", "json", "xml", "html", "htm", "css", "js", "ts", "jsx",
            "tsx", "py", "java", "c", "cc", "cpp", "h", "hpp", "cs", "go", "rs", "rb", "php", "swift", "kt",
            "sh", "sql", "yaml", "yml", "toml", "ini", "cfg", "log", "tex", "r", "m", "ipynb"}
OFFICE_EXT = {"docx", "pptx", "xlsx"}
# Older and other office formats: LibreOffice converts them to the modern format on arrival.
CONVERT_EXT = {"xls": "xlsx", "doc": "docx", "ppt": "pptx", "rtf": "docx",
               "odt": "docx", "ods": "xlsx", "odp": "pptx"}
ALLOWED_EXT = IMAGE_EXT | TEXT_EXT | OFFICE_EXT | set(CONVERT_EXT) | {"pdf"}

MAX_UNZIPPED = 60 * 1024 * 1024   # guard against zip bombs
MAX_TEXT_OUT = 2 * 1024 * 1024


def extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def safe_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip() or "file"
    name = re.sub(r"[^\w.\- ()]+", "_", name)       # \w keeps Japanese/Chinese letters
    name = name.lstrip(".") or "file"
    if len(name) > 100:
        ext = extension(name)
        name = name[:90] + ("." + ext if ext else "")
    return name


def _xml_text(xml: str, paragraph_end: str) -> str:
    xml = re.sub(r"<w:tab/>|<a:tab/>", "\t", xml)
    xml = re.sub(r"<w:br/>|<a:br/>", "\n", xml)
    xml = xml.replace(paragraph_end, paragraph_end + "\n")
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def _numbered(names, pattern):
    found = [(int(m.group(1)), n) for n in names if (m := re.fullmatch(pattern, n))]
    return [n for _, n in sorted(found)]


def office_text(data: bytes, ext: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(i.file_size for i in archive.infolist()) > MAX_UNZIPPED:
            raise ValueError("file is too large once unpacked")
        names = archive.namelist()
        read = lambda n: archive.read(n).decode("utf-8", errors="replace")
        if ext == "docx":
            text = _xml_text(read("word/document.xml"), "</w:p>")
        elif ext == "pptx":
            parts = []
            for number, name in enumerate(_numbered(names, r"ppt/slides/slide(\d+)\.xml"), 1):
                parts.append(f"--- Slide {number} ---\n" + _xml_text(read(name), "</a:p>").strip())
            text = "\n\n".join(parts)
        else:  # xlsx
            shared = []
            if "xl/sharedStrings.xml" in names:
                for item in re.findall(r"<si>(.*?)</si>", read("xl/sharedStrings.xml"), re.S):
                    shared.append(html.unescape(re.sub(r"<[^>]+>", "", item)))
            sheets = []
            for number, name in enumerate(_numbered(names, r"xl/worksheets/sheet(\d+)\.xml"), 1):
                rows = []
                for row in re.findall(r"<row[^>]*>(.*?)</row>", read(name), re.S):
                    cells = []
                    for attrs, body in re.findall(r"<c([^>]*?)(?:/>|>(.*?)</c>)", row, re.S):
                        value = re.search(r"<v>(.*?)</v>", body or "", re.S)
                        if 't="s"' in attrs and value:
                            index = int(value.group(1))
                            cells.append(shared[index] if index < len(shared) else "")
                        elif 't="inlineStr"' in attrs:
                            cells.append(html.unescape(re.sub(r"<[^>]+>", "", body or "")))
                        else:
                            cells.append(html.unescape(value.group(1)) if value else "")
                    rows.append("\t".join(cells))
                sheets.append(f"--- Sheet {number} ---\n" + "\n".join(rows))
            text = "\n\n".join(sheets)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT_OUT] or "(No text found in this file.)"


SOFFICE = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
_soffice_lock = threading.Lock()   # LibreOffice can't run twice on one profile


def clean_office(data: bytes) -> bytes:
    """Remove author, company and comment-author names from a Word/PowerPoint/Excel file."""
    source = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in source.infolist()) > MAX_UNZIPPED:
        raise ValueError("file is too large once unpacked")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            content = source.read(info.filename)
            name = info.filename
            if name == "docProps/core.xml":
                content = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                           b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                           b'xmlns:dc="http://purl.org/dc/elements/1.1/"/>')
            elif name == "docProps/app.xml":
                content = re.sub(rb"<(Company|Manager)>.*?</\1>", rb"<\1></\1>", content, flags=re.S)
            elif name == "docProps/custom.xml":
                content = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Properties '
                           b'xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"/>')
            elif name.endswith(".xml") and name.startswith(("word/", "ppt/", "xl/")):
                # Comment and tracked-change authors, PowerPoint comment authors, Excel comment/person names.
                content = re.sub(rb'\b(w:author|w:initials|w15:userId|w15:providerId)="[^"]*"', rb'\1=""', content)
                if name == "ppt/commentAuthors.xml" or name.startswith("xl/persons/"):
                    content = re.sub(rb'\b(name|initials|displayName|userId|providerId)="[^"]*"', rb'\1=""', content)
                if name.startswith("xl/comments"):
                    content = re.sub(rb"<author>.*?</author>", b"<author></author>", content, flags=re.S)
            elif "/media/" in name:
                content = strip_metadata(content, extension(name))   # GPS in embedded photos
            target.writestr(info, content)
    return out.getvalue()


def convert(path: Path, target_ext: str, profile: Path):
    """Convert a file with LibreOffice; returns the converted bytes, or None."""
    if not SOFFICE.exists():
        return None
    with _soffice_lock, tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run([str(SOFFICE), f"-env:UserInstallation=file://{profile}", "--headless",
                            "--convert-to", target_ext, "--outdir", tmp, str(path)],
                           capture_output=True, timeout=180, check=True)
        except (OSError, subprocess.SubprocessError):
            return None
        made = list(Path(tmp).glob(f"*.{target_ext}"))
        return made[0].read_bytes() if made else None


# Windows fonts for Chinese and Japanese that Macs don't have. Without them LibreOffice falls back
# to fonts that have no Chinese or Japanese characters, and the PDF loses the text. The PDF is
# rendered from a copy that uses the Mac's own fonts instead (the stored original is unchanged).
MAC_FONT = {
    "PingFang SC": ["微软雅黑", "Microsoft YaHei", "Microsoft YaHei UI", "宋体", "SimSun", "新宋体", "NSimSun",
                    "黑体", "SimHei", "等线", "DengXian", "等线 Light", "DengXian Light", "楷体", "KaiTi",
                    "楷体_GB2312", "KaiTi_GB2312", "仿宋", "FangSong", "仿宋_GB2312", "FangSong_GB2312",
                    "华文细黑", "STXihei", "华文宋体", "STSong", "华文楷体", "STKaiti", "华文仿宋", "STFangsong",
                    "方正书宋简体", "方正黑体简体", "思源黑体", "Source Han Sans SC", "Noto Sans SC", "Noto Serif SC"],
    "PingFang TC": ["微軟正黑體", "Microsoft JhengHei", "Microsoft JhengHei UI", "新細明體", "PMingLiU",
                    "細明體", "MingLiU", "標楷體", "DFKai-SB"],
    "Hiragino Sans": ["MS Mincho", "ＭＳ 明朝", "MS PMincho", "ＭＳ Ｐ明朝", "MS Gothic", "ＭＳ ゴシック",
                      "MS PGothic", "ＭＳ Ｐゴシック", "MS UI Gothic", "Meiryo", "メイリオ", "Meiryo UI",
                      "Yu Gothic", "游ゴシック", "Yu Gothic UI", "Yu Mincho", "游明朝"],
}
_FONT_SWAP = {f'"{old}"'.encode(): f'"{new}"'.encode() for new, olds in MAC_FONT.items() for old in olds}


# Word and PowerPoint name a separate font for East Asian text. Whatever that font is, the PDF
# uses a Mac font for it, so Chinese and Japanese never depend on a font this Mac lacks.
_EAST_ASIAN_SLOT = [
    (re.compile(rb'(<w:rFonts\b[^>]*?\bw:eastAsia=")[^"]*(")'), rb"\1PingFang SC\2"),        # Word
    (re.compile(rb'(<w:rFonts\b[^>]*?\bw:eastAsiaTheme=")[^"]*(")'), None),                    # Word theme font
    (re.compile(rb'(<a:ea\b[^>]*?\btypeface=")[^"]*(")'), rb"\1PingFang SC\2"),              # PowerPoint, themes
]


def with_mac_fonts(data: bytes) -> bytes:
    """A copy of a Word/PowerPoint/Excel file that renders Chinese and Japanese with Mac fonts:
    the East Asian font of every run becomes PingFang, and known Windows CJK fonts are swapped
    wherever they appear (Excel names only one font per cell)."""
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename.endswith(".xml") and info.filename.startswith(("word/", "ppt/", "xl/")):
                for old, new in _FONT_SWAP.items():
                    if old in content:
                        content = content.replace(old, new)
                for pattern, replacement in _EAST_ASIAN_SLOT:
                    if replacement is None:     # a theme reference would bring the Windows font back
                        content = re.sub(rb'\sw:eastAsiaTheme="[^"]*"', b"", content)
                    else:
                        content = pattern.sub(replacement, content)
            target.writestr(info, content)
    return out.getvalue()


def to_pdf(path: Path, profile: Path):
    """Render an Office file to PDF with LibreOffice, so Claude sees slides and pages as they look."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / path.name
            copy.write_bytes(with_mac_fonts(path.read_bytes()))
            data = convert(copy, "pdf", profile)
    except (OSError, zipfile.BadZipFile):
        data = convert(path, "pdf", profile)
    if data is None:
        return None
    target = path.with_name(path.name + ".pdf")
    target.write_bytes(strip_metadata(data, "pdf"))
    os.chmod(target, 0o600)
    return target.name


def _write(path: Path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)


def store(folder: Path, file_id: str, name: str, data: bytes, profile: Path) -> dict:
    """Save one attachment. Returns the stored file names inside folder:
    {"stored": the file itself, "text": text of an Office file, "pdf": picture version of an Office file}."""
    ext = extension(name)
    if ext not in ALLOWED_EXT:
        raise ValueError(f"file type .{ext or '?'} is not supported")
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    stored = f"{file_id}__{safe_name(name)}"
    if ext in CONVERT_EXT:
        # The old-format original isn't kept (it carries author details LibreOffice may copy, which
        # clean_office removes from the converted file); Claude works on the modern version.
        target_ext = CONVERT_EXT[ext]
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / f"upload.{ext}"
            original.write_bytes(data)
            data = convert(original, target_ext, profile)
        if data is None:
            raise ValueError(f"could not convert {name}; please save it as .{target_ext} and send it again")
        stored = stored[: -len(ext)] + target_ext
        ext = target_ext
    result = {"stored": stored}
    if ext in OFFICE_EXT:
        try:
            data = clean_office(data)
            text = office_text(data, ext)
        except (zipfile.BadZipFile, KeyError, ValueError) as error:
            raise ValueError(f"could not read {name}: {error}") from error
        _write(folder / stored, data)
        # The text version always exists: Claude can read the words even if the PDF comes out wrong
        # or code running is off. The PDF shows layout and pictures.
        _write(folder / (stored + ".txt"), text.encode("utf-8"))
        result["text"] = stored + ".txt"
        pdf = to_pdf(folder / stored, profile)
        if pdf:
            result["pdf"] = pdf
    else:
        _write(folder / stored, strip_metadata(data, ext))   # GPS location, camera model, author names
    return result
