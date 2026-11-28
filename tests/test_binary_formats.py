"""Structural binary asset checks: well-formed images and fonts pass; scripts and polyglots do not."""
import io
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
import zipimport

from ase.binary_formats import check_format
from binary_format_samples import ARCHIVE_BODIES, LOADER_ONLY_ARCHIVES, SAMPLES, png, zip_with_main

# Before 3.13 zipimport searched a smaller window and ignored Zip64, so it may not load the
# loader-only variants; they are still refused (refusing more is safe on every version).
LOADER_SEARCH_CHANGED = (3, 13)


class BinaryFormatTests(unittest.TestCase):
    def test_well_formed_images_and_fonts_pass(self):
        for name, sample in SAMPLES.items():
            with self.subTest(name=name):
                check_format("src/assets/" + name, sample())

    def test_extension_must_name_an_image_or_font_format_the_bytes_pass(self):
        with self.assertRaisesRegex(ValueError, "image or font"):
            check_format("src/plugin.py", png())  # a real PNG renamed to a script is not an asset
        with self.assertRaisesRegex(ValueError, "image or font"):
            check_format("src/LOGO", png())
        with self.assertRaisesRegex(ValueError, "well-formed"):
            check_format("src/logo.gif", png())  # bytes of another format than the extension names
        check_format("src/LOGO.PNG", png())

    def test_scripts_starting_with_printable_signatures_are_refused(self):
        script = b'GIF89a=1\n# -*- coding: latin-1 -*-\nimport os\n# \xff\n'
        for name, prefix in (("src/plugin.gif", b"GIF89a"), ("src/font.otf", b"OTTO"),
                             ("src/font.woff", b"wOFF"), ("src/font.woff2", b"wOF2"), ("src/font.ttf", b"\x00\x01\x00\x00")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "well-formed"):
                check_format(name, script.replace(b"GIF89a", prefix))

    def test_data_after_the_end_of_the_format_is_refused(self):
        payload = zip_with_main()
        for name, sample in SAMPLES.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "well-formed"):
                check_format("src/assets/" + name, sample() + payload)

    def test_an_archive_in_the_last_body_is_refused(self):
        for name, sample in ARCHIVE_BODIES.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "zip end-record bytes"):
                check_format("src/assets/" + name, sample())

    def test_the_samples_are_archives_the_zip_loader_runs(self):
        # The refusal matters only if Python's own loader would run the file; a zipfile check misses some.
        with tempfile.TemporaryDirectory(prefix="ase-zip-loader-") as folder:
            for name, sample in ARCHIVE_BODIES.items():
                path = Path(folder) / name
                path.write_bytes(sample())
                with self.subTest(name=name):
                    if sys.version_info < LOADER_SEARCH_CHANGED and name.split(".")[0] in LOADER_ONLY_ARCHIVES:
                        try:
                            zipimport.zipimporter(str(path))
                        except zipimport.ZipImportError:
                            continue
                    self.assertIsNotNone(zipimport.zipimporter(str(path)).find_spec("__main__"))
        for name, archive in LOADER_ONLY_ARCHIVES.items():
            with self.subTest(name=name):
                self.assertFalse(zipfile.is_zipfile(io.BytesIO(archive())))

    def test_truncated_or_corrupted_files_are_refused(self):
        for name, sample in SAMPLES.items():
            data = sample()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "well-formed"):
                check_format("src/assets/" + name, data[:len(data) // 2])
        broken = bytearray(png())
        broken[-20] ^= 0xFF  # inside the IDAT chunk: its checksum no longer matches
        with self.assertRaisesRegex(ValueError, "checksum"):
            check_format("src/logo.png", bytes(broken))


if __name__ == "__main__":
    unittest.main()
