"""Structural checks for the image and font formats a binary_assets declaration may exempt.

A declared asset is left out of review, so a leading signature alone is not enough: text that
happens to start with a printable signature (GIF89a, OTTO, wOFF) is still runnable source, and
bytes appended after a valid image (a zip with __main__.py) still run. Each check walks the
format's own structure, requires the file to end exactly where the format ends, and must agree
with the file extension. Python finds a zip archive from the end of a file, so an archive in an
image's last body (an ICO image, a font table, a WebP chunk) would still run. The archive
loader (zipimport) only needs an end-of-central-directory signature near the end and ignores
fields zipfile validates, so the check refuses those signature bytes in the loader's own search
window rather than asking whether zipfile accepts the file. Other payloads inside valid chunks
are not interpreted; the declaration's reason and check IDs stay the reviewer's basis for those.
"""
import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_CHUNK_OVERHEAD = 12  # length, type and CRC around each chunk's data
JPEG_SOI, JPEG_EOI, JPEG_SOS = b"\xff\xd8", 0xD9, 0xDA
# JPEG markers that carry no length field: TEM, RST0-RST7, SOI and EOI.
JPEG_STANDALONE = {0x01, *range(0xD0, 0xD8), 0xD8, 0xD9}
GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
GIF_EXTENSION, GIF_IMAGE, GIF_TRAILER = 0x21, 0x2C, 0x3B
GIF_HEADER_BYTES = 13  # signature plus logical screen descriptor
GIF_IMAGE_DESCRIPTOR_BYTES = 10
GIF_COLOR_TABLE_FLAG, GIF_COLOR_TABLE_SIZE = 0x80, 0x07  # packed-field bits of a color table
ICO_HEADER = b"\x00\x00\x01\x00"
ICO_HEADER_BYTES, ICO_ENTRY_BYTES = 6, 16
SFNT_SIGNATURES = (b"\x00\x01\x00\x00", b"OTTO")
SFNT_HEADER_BYTES, SFNT_TABLE_RECORD_BYTES = 12, 16
SFNT_TABLE_ALIGNMENT = 4  # tables are padded to four bytes
WOFF_SIGNATURE, WOFF2_SIGNATURE = b"wOFF", b"wOF2"
WOFF_HEADER_BYTES, WOFF2_HEADER_BYTES = 44, 48
RIFF, WEBP = b"RIFF", b"WEBP"
RIFF_HEADER_BYTES, RIFF_CHUNK_HEADER_BYTES = 12, 8
# End-of-central-directory signatures zipimport looks for: the standard record and the Zip64 one.
ZIP_END_SIGNATURES = (b"PK\x05\x06", b"PK\x06\x06")
# zipimport searches this many trailing bytes: the largest comment, the end record, the Zip64
# end record and its locator (CPython Lib/zipimport.py, _read_directory).
ZIP_LOADER_WINDOW = 0xFFFF + 22 + 56 + 20


def _fail(kind, detail):
    raise ValueError("Not a well-formed %s file: %s" % (kind, detail))


def _png(data):
    if not data.startswith(PNG_SIGNATURE):
        _fail("PNG", "signature missing")
    offset, first, view = len(PNG_SIGNATURE), True, memoryview(data)
    while True:
        if offset + PNG_CHUNK_OVERHEAD > len(data):
            _fail("PNG", "chunk runs past the end of the file")
        length, kind = struct.unpack(">I4s", data[offset:offset + 8])
        end = offset + PNG_CHUNK_OVERHEAD + length
        if end > len(data):
            _fail("PNG", "chunk runs past the end of the file")
        crc, = struct.unpack(">I", data[end - 4:end])
        if zlib.crc32(view[offset + 4:end - 4]) != crc:
            _fail("PNG", "chunk checksum mismatch")
        if first and kind != b"IHDR":
            _fail("PNG", "first chunk is not IHDR")
        first, offset = False, end
        if kind == b"IEND":
            if offset != len(data):
                _fail("PNG", "data after IEND")
            return


def _jpeg(data):
    if not data.startswith(JPEG_SOI):
        _fail("JPEG", "start-of-image marker missing")
    offset = 2
    while True:  # marker segments up to the start of scan
        if offset + 4 > len(data) or data[offset] != 0xFF:
            _fail("JPEG", "marker segment expected")
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1  # fill byte
            continue
        if marker in JPEG_STANDALONE:
            _fail("JPEG", "unexpected marker before the scan")
        length, = struct.unpack(">H", data[offset + 2:offset + 4])
        offset += 2 + length
        if length < 2 or offset > len(data):
            _fail("JPEG", "segment runs past the end of the file")
        if marker != JPEG_SOS:
            continue
        while True:  # entropy-coded data: 0xFF is followed by 0x00, a restart marker or a new marker
            index = data.find(b"\xff", offset)
            if index < 0 or index + 1 >= len(data):
                _fail("JPEG", "end-of-image marker missing")
            following = data[index + 1]
            if following == 0x00 or 0xD0 <= following <= 0xD7 or following == 0xFF:
                offset = index + (1 if following == 0xFF else 2)
                continue
            if following == JPEG_EOI:
                if index + 2 != len(data):
                    _fail("JPEG", "data after the end-of-image marker")
                return
            offset = index  # another segment (progressive scans, DHT between scans)
            break


def _gif_sub_blocks(data, offset):
    while True:
        if offset >= len(data):
            _fail("GIF", "data sub-blocks run past the end of the file")
        size = data[offset]
        offset += 1 + size
        if size == 0:
            return offset


def _gif_color_table(flags):
    """Bytes of the color table a packed field announces: three per entry, 2^(size+1) entries."""
    return 3 * 2 ** ((flags & GIF_COLOR_TABLE_SIZE) + 1) if flags & GIF_COLOR_TABLE_FLAG else 0


def _gif(data):
    if not data.startswith(GIF_SIGNATURES) or len(data) < GIF_HEADER_BYTES:
        _fail("GIF", "header missing")
    offset = GIF_HEADER_BYTES + _gif_color_table(data[10])
    while True:
        if offset >= len(data):
            _fail("GIF", "trailer missing")
        block = data[offset]
        if block == GIF_TRAILER:
            if offset + 1 != len(data):
                _fail("GIF", "data after the trailer")
            return
        if block == GIF_EXTENSION:
            offset = _gif_sub_blocks(data, offset + 2)
        elif block == GIF_IMAGE:
            if offset + GIF_IMAGE_DESCRIPTOR_BYTES > len(data):
                _fail("GIF", "image descriptor runs past the end of the file")
            offset += GIF_IMAGE_DESCRIPTOR_BYTES + _gif_color_table(data[offset + 9])
            offset = _gif_sub_blocks(data, offset + 1)  # skip the LZW minimum code size
        else:
            _fail("GIF", "unknown block 0x%02x" % block)


def _ico(data):
    if not data.startswith(ICO_HEADER) or len(data) < ICO_HEADER_BYTES:
        _fail("ICO", "header missing")
    count, = struct.unpack("<H", data[4:6])
    directory_end = ICO_HEADER_BYTES + ICO_ENTRY_BYTES * count
    if count == 0 or directory_end > len(data):
        _fail("ICO", "image directory runs past the end of the file")
    end = directory_end
    for index in range(count):
        entry = ICO_HEADER_BYTES + ICO_ENTRY_BYTES * index
        size, offset = struct.unpack("<II", data[entry + 8:entry + 16])
        if offset < directory_end or offset + size > len(data):
            _fail("ICO", "image runs past the end of the file")
        end = max(end, offset + size)
    if end != len(data):
        _fail("ICO", "data after the last image")


def _sfnt(data):
    if not data.startswith(SFNT_SIGNATURES) or len(data) < SFNT_HEADER_BYTES:
        _fail("font", "sfnt header missing")
    count, = struct.unpack(">H", data[4:6])
    directory_end = SFNT_HEADER_BYTES + SFNT_TABLE_RECORD_BYTES * count
    if count == 0 or directory_end > len(data):
        _fail("font", "table directory runs past the end of the file")
    end = directory_end
    for index in range(count):
        record = SFNT_HEADER_BYTES + SFNT_TABLE_RECORD_BYTES * index
        offset, length = struct.unpack(">II", data[record + 8:record + 16])
        if length == 0:
            continue  # some font tools write empty tables with offset 0
        if offset < directory_end or offset + length > len(data):
            _fail("font", "table runs past the end of the file")
        end = max(end, offset + length)
    if len(data) - end >= SFNT_TABLE_ALIGNMENT:
        _fail("font", "data after the last table")


def _woff(data, signature, header_bytes):
    if not data.startswith(signature) or len(data) < header_bytes:
        _fail("WOFF", "header missing")
    length, = struct.unpack(">I", data[8:12])
    count, = struct.unpack(">H", data[12:14])
    if length != len(data) or count == 0:
        _fail("WOFF", "declared length differs from the file size")


def _webp(data):
    if not data.startswith(RIFF) or data[8:12] != WEBP or len(data) < RIFF_HEADER_BYTES:
        _fail("WebP", "RIFF WEBP header missing")
    size, = struct.unpack("<I", data[4:8])
    if size + 8 != len(data):  # the RIFF size excludes its own eight-byte header
        _fail("WebP", "RIFF size differs from the file size")
    offset = RIFF_HEADER_BYTES
    while offset < len(data):
        if offset + RIFF_CHUNK_HEADER_BYTES > len(data):
            _fail("WebP", "chunk runs past the end of the file")
        length, = struct.unpack("<I", data[offset + 4:offset + 8])
        offset += RIFF_CHUNK_HEADER_BYTES + length + (length & 1)  # odd chunks carry one pad byte
    if offset != len(data):
        _fail("WebP", "chunk runs past the end of the file")


# Extension -> structural check. A declared asset's extension must name a format whose
# structure its bytes pass, so a script cannot borrow an image extension or signature.
FORMAT_CHECKS = {
    ".png": _png,
    ".jpg": _jpeg, ".jpeg": _jpeg,
    ".gif": _gif,
    ".ico": _ico,
    ".webp": _webp,
    ".ttf": _sfnt, ".otf": _sfnt,
    ".woff": lambda data: _woff(data, WOFF_SIGNATURE, WOFF_HEADER_BYTES),
    ".woff2": lambda data: _woff(data, WOFF2_SIGNATURE, WOFF2_HEADER_BYTES),
}


def check_format(path, data):
    """Raise ValueError unless data is a well-formed file of the image/font format its extension names."""
    suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    check = FORMAT_CHECKS.get(suffix)
    if check is None:
        raise ValueError("Only image or font files (%s) can be declared binary assets; bind a readable "
                         "representation for other native formats: %s" % (", ".join(sorted(FORMAT_CHECKS)), path))
    try:
        check(data)
    except (struct.error, IndexError) as ex:
        raise ValueError("Not a well-formed %s file: %s" % (suffix[1:].upper(), ex)) from ex
    tail = data[-ZIP_LOADER_WINDOW:]
    if any(signature in tail for signature in ZIP_END_SIGNATURES):
        raise ValueError("Refused %s file: it carries zip end-record bytes where the zip loader looks, so "
                         "Python could run it as an archive; bind a readable representation instead" % suffix[1:].upper())
