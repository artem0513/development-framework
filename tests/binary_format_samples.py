"""Tiny invented, well-formed image and font files for binary asset tests (stdlib only).

Each builder takes an optional body so a test can place other bytes (an archive) in the
format's last body, where a structural walk alone does not look.
"""
import io
import struct
import zipfile
import zlib


def png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width=1, height=1, extra_chunks=()):
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit grayscale
    rows = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header) + b"".join(png_chunk(*item) for item in extra_chunks)
            + png_chunk(b"IDAT", zlib.compress(rows)) + png_chunk(b"IEND", b""))


def gif(frames=1):
    screen = struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + b"\x00\x00\x00\xff\xff\xff"  # 2-color global table
    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"  # application extension: loop forever
    frame = (b"\x21\xf9\x04\x00\x0a\x00\x00\x00"  # graphic control extension: 0.1 s delay
             + b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\x00")
    return b"GIF89a" + screen + (loop if frames > 1 else b"") + b"\x21\xfe\x03abc\x00" + frame * frames + b"\x3b"


def jpeg(progressive=False):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sos = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    scan = sos + b"\x12\xff\x00\x34\xff\xd0\x56"
    # A progressive image has several scans with a Huffman table segment between them.
    dht = b"\xff\xc4" + struct.pack(">H", 5) + b"\x00\x00\x00"
    return b"\xff\xd8" + app0 + scan + ((dht + scan) * 2 if progressive else b"") + b"\xff\xd9"


def ico(image=None):
    image = png() if image is None else image
    entry = struct.pack("<BBBBHHII", 1, 1, 0, 0, 1, 32, len(image), 6 + 16)
    return b"\x00\x00\x01\x00" + struct.pack("<H", 1) + entry + image


def webp(body=None):
    if body is None:
        chunk = b"VP8L" + struct.pack("<I", 5) + b"\x2f\x00\x00\x00\x00" + b"\x00"  # odd chunk, one pad byte
    else:
        chunk = b"VP8L" + struct.pack("<I", len(body)) + body + b"\x00" * (len(body) & 1)
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def ttf(signature=b"\x00\x01\x00\x00", table=None, empty_table=False):
    table = b"\x00\x01\x00\x00" * 2 if table is None else table
    count = 2 if empty_table else 1
    directory = b"head" + struct.pack(">III", 0, 12 + 16 * count, len(table))
    if empty_table:
        directory += b"DSIG" + struct.pack(">III", 0, 0, 0)  # an empty table some tools write at offset 0
    return signature + struct.pack(">HHHH", count, 16, 0, 0) + directory + table


def woff(signature=b"wOFF", header_bytes=44, body=b"\x00\x00\x00\x00"):
    header = signature + b"\x00\x01\x00\x00" + struct.pack(">IH", header_bytes + len(body), 1)
    header += b"\x00" * (header_bytes - len(header))
    return header + body


def zip_with_main():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__main__.py", "print('payload')\n")
    return buffer.getvalue()


SAMPLES = {"logo.png": png, "chart.gif": gif, "photo.jpg": jpeg, "favicon.ico": ico, "banner.webp": webp,
           "body.ttf": ttf, "heading.otf": lambda: ttf(b"OTTO"), "body.woff": woff,
           "body.woff2": lambda: woff(b"wOF2", 48),
           "progressive.jpg": lambda: jpeg(progressive=True), "animated.gif": lambda: gif(frames=3),
           "labelled.png": lambda: png(extra_chunks=[(b"tEXt", b"Title\x00Logo")]),
           "signed.ttf": lambda: ttf(empty_table=True)}


def zip_on_another_disk():
    """An archive zipfile refuses (its end record names disk 1) but zipimport still loads."""
    archive = bytearray(zip_with_main())
    archive[-22 + 4:-22 + 6] = b"\x01\x00"
    return bytes(archive)


def zip_far_from_the_end():
    """An end record beyond zipfile's search window but inside zipimport's."""
    return zip_with_main() + b"\x00" * (0xFFFF + 22 + 40 - 22)


# Archives that zipfile rejects although zipimport loads them, so a zipfile check misses them.
LOADER_ONLY_ARCHIVES = {"disk": zip_on_another_disk, "far": zip_far_from_the_end}

# The same formats with a runnable archive as their last body, ending at the end of the file.
ARCHIVE_BODIES = {
    "favicon.ico": lambda: ico(zip_with_main()),
    "banner.webp": lambda: webp(zip_with_main()),
    "body.ttf": lambda: ttf(table=zip_with_main()),
    "body.woff": lambda: woff(body=zip_with_main()),
    "body.woff2": lambda: woff(b"wOF2", 48, zip_with_main()),
    "logo.png": lambda: png(extra_chunks=[(b"zzZz", zip_with_main())]),
    "disk.woff": lambda: woff(body=zip_on_another_disk()),
    "far.woff": lambda: woff(body=zip_far_from_the_end()),
}
