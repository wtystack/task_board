"""Privacy filters applied before anything reaches Claude or is saved on this Mac.

redact_text():   replaces emails, phone numbers and IP addresses typed in messages.
strip_metadata(): removes hidden personal data (GPS location, camera/phone model,
                  author names) from uploaded images and PDFs.
Word/PowerPoint/Excel files need no stripping: only their body text is kept
(file_store.py), never their author or company fields.
"""
import re
import struct

# ---------------------------------------------------------------- typed text
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
IPV6 = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])"
                  r"|(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{1,4}:){1,6}:(?:[0-9A-Fa-f]{1,4}:){0,5}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])")
# Digit groups joined by single spaces, dashes, dots or brackets; a phone number if 10-15 digits.
PHONE = re.compile(r"(?<![A-Za-z0-9_+])\+?\(?\d{1,4}\)?(?:[ .\-]?\(?\d{2,5}\)?){1,5}(?![A-Za-z0-9_])(?!\.\d)")
DATE_START = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
LABELS = {"email": "[email]", "phone": "[phone]", "ip": "[IP address]"}


def redact_text(text: str) -> str:
    text = EMAIL.sub(LABELS["email"], text)
    text = IPV4.sub(LABELS["ip"], text)
    text = IPV6.sub(lambda m: LABELS["ip"] if any(c.isdigit() for c in m.group()) else m.group(), text)

    def phone(match):
        found = match.group()
        digits = sum(c.isdigit() for c in found)
        if not 10 <= digits <= 15 or DATE_START.match(found.lstrip("+(")):
            return found
        return LABELS["phone"]
    return PHONE.sub(phone, text)


# ---------------------------------------------------------------- images
def _jpeg_orientation(exif: bytes):
    """Read the rotation flag from an EXIF block, so photos stay upright."""
    try:
        tiff = exif[6:]
        endian = {b"II": "<", b"MM": ">"}[tiff[:2]]
        offset = struct.unpack(endian + "I", tiff[4:8])[0]
        count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
        for i in range(count):
            entry = tiff[offset + 2 + 12 * i: offset + 14 + 12 * i]
            if struct.unpack(endian + "H", entry[:2])[0] == 0x0112:
                return struct.unpack(endian + "H", entry[8:10])[0]
    except (KeyError, struct.error, IndexError):
        pass
    return None


def _orientation_only_exif(value: int) -> bytes:
    tiff = b"MM\x00*\x00\x00\x00\x08" + struct.pack(">H", 1) + \
        struct.pack(">HHIHH", 0x0112, 3, 1, value, 0) + b"\x00\x00\x00\x00"
    body = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def strip_jpeg(data: bytes) -> bytes:
    if not data.startswith(b"\xff\xd8"):
        return data
    out, i, orientation = [b"\xff\xd8"], 2, None
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return data  # unexpected layout: leave the file alone
        marker = data[i + 1]
        if marker == 0xDA:  # start of image data: copy the rest unchanged
            if orientation and orientation != 1:
                out.insert(1, _orientation_only_exif(orientation))
            out.append(data[i:])
            return b"".join(out)
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        segment = data[i:i + 2 + length]
        if marker == 0xE1 and segment[4:10] == b"Exif\x00\x00":
            orientation = orientation or _jpeg_orientation(segment[4:])
        # Drop EXIF/XMP (APP1), IPTC/Photoshop (APP13), other APPn with metadata, comments.
        if not (marker in (0xE1, 0xED, 0xFE) or 0xE3 <= marker <= 0xEF and marker != 0xEE):
            out.append(segment)
        i += 2 + length
    return data


def strip_png(data: bytes) -> bytes:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data
    out, i = [data[:8]], 8
    while i + 8 <= len(data):
        length = struct.unpack(">I", data[i:i + 4])[0]
        kind = data[i + 4:i + 8]
        chunk = data[i:i + 12 + length]
        if kind not in (b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"):
            out.append(chunk)
        i += 12 + length
        if kind == b"IEND":
            break
    return b"".join(out)


def strip_webp(data: bytes) -> bytes:
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data
    chunks, i = [], 12
    while i + 8 <= len(data):
        kind = data[i:i + 4]
        length = struct.unpack("<I", data[i + 4:i + 8])[0]
        chunk = data[i:i + 8 + length + (length & 1)]
        if kind == b"VP8X":
            chunk = chunk[:8] + bytes([chunk[8] & ~0x0C]) + chunk[9:]  # clear EXIF and XMP flags
        if kind not in (b"EXIF", b"XMP "):
            chunks.append(chunk)
        i += 8 + length + (length & 1)
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


# ---------------------------------------------------------------- PDF
# Blank personal fields in place, keeping the file length (and so its internal offsets) intact.
# Best effort: fields stored inside compressed object streams can't be reached this way.
PDF_FIELDS = re.compile(rb"/(Author|Creator|Producer|Title|Subject|Keywords)\s*(\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>)", re.S)
XMP_FIELDS = re.compile(rb"(<(dc:creator|dc:title|dc:description|dc:subject|pdf:Author|pdf:Keywords|pdf:Producer|"
                        rb"xmp:CreatorTool|photoshop:AuthorsPosition|xmpRights:Owner)\b[^>]*>)(.*?)(</\2>)", re.S)


def strip_pdf(data: bytes) -> bytes:
    def blank_value(match):
        value = match.group(2)
        if value.startswith(b"("):
            new = b"(" + b" " * (len(value) - 2) + b")"
        else:
            new = b"<" + b"0" * (len(value) - 2) + b">"
        return match.group(0)[:len(match.group(0)) - len(value)] + new

    def blank_xmp(match):
        inner = re.sub(rb"(?<=>)[^<]+(?=<)|^[^<]+$", lambda m: b" " * len(m.group()), match.group(3))
        return match.group(1) + inner + match.group(4)
    return XMP_FIELDS.sub(blank_xmp, PDF_FIELDS.sub(blank_value, data))


def strip_metadata(data: bytes, ext: str) -> bytes:
    try:
        if ext in ("jpg", "jpeg"):
            return strip_jpeg(data)
        if ext == "png":
            return strip_png(data)
        if ext == "webp":
            return strip_webp(data)
        if ext == "pdf":
            return strip_pdf(data)
    except (struct.error, IndexError, ValueError):
        pass
    return data
