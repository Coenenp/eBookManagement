"""Parity and linear-work tests for the folder-scoped OPF index.

``find_opf_file`` used to scan the whole OPF and ebook lists on every call, and
``_handle_orphans`` called it once per ebook, so a scan was quadratic in the
number of ebooks. These tests pin the new behaviour: an ``OpfFolderIndex`` built
once per scan answers every ebook without re-scanning the lists, and it returns
exactly what the original list-scanning implementation returned for every input.
"""

import os
import shutil
import tempfile
import unicodedata
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from books.models import Book, BookFile, ScanFolder
from books.scanner import folder as folder_module
from books.scanner.file_ops import OpfFolderIndex, find_opf_file
from books.scanner.folder import _collect_files, scan_directory


# ---------------------------------------------------------------------------
# Test-only oracle: a frozen, self-contained copy of the ORIGINAL list-scanning
# find_opf_file. It must never be changed, so a behavioural regression in the
# indexed implementation fails the parity comparison below.
# ---------------------------------------------------------------------------
def _oracle_dirname(file_path):
    return os.path.dirname(file_path.replace("\\", "/"))


def _oracle_basename(file_path):
    return os.path.basename(file_path.replace("\\", "/"))


def _oracle_stem(file_path):
    return unicodedata.normalize("NFC", os.path.splitext(_oracle_basename(file_path))[0]).casefold()


def oracle_find_opf_file(ebook_path, opf_files, ebook_files=None):
    ebook_dir = _oracle_dirname(ebook_path)
    ebook_stem = _oracle_stem(ebook_path)
    stem_matches = [
        opf_file
        for opf_file in opf_files
        if _oracle_dirname(opf_file) == ebook_dir and _oracle_stem(opf_file) == ebook_stem
    ]
    if len(stem_matches) == 1:
        return stem_matches[0]
    if len(stem_matches) > 1:
        return ""
    if ebook_files is not None:
        same_folder_ebooks = [f for f in ebook_files if _oracle_dirname(f) == ebook_dir]
        if len(same_folder_ebooks) == 1:
            for opf_file in opf_files:
                if _oracle_dirname(opf_file) == ebook_dir and _oracle_basename(opf_file).casefold() == "metadata.opf":
                    return opf_file
    return ""


class FindOpfFileParityTests(TestCase):
    """The indexed implementation agrees with the original on every rule."""

    def _path(self, *parts):
        return str(self._temp / Path(*parts))

    def setUp(self):
        self._temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self._temp), ignore_errors=True)

    def _check(self, ebook_path, opf_files, ebook_files, label):
        expected = oracle_find_opf_file(ebook_path, opf_files, ebook_files)

        # One-off call (index=None) must match the oracle.
        self.assertEqual(
            find_opf_file(ebook_path, opf_files, ebook_files),
            expected,
            f"{label}: one-off call disagreed with oracle",
        )

        # A prebuilt index for the same lists must also match the oracle.
        index = OpfFolderIndex(opf_files, ebook_files)
        self.assertEqual(
            find_opf_file(ebook_path, opf_files, ebook_files, index=index),
            expected,
            f"{label}: prebuilt-index call disagreed with oracle",
        )

    def test_parity_covers_every_rule(self):
        author = self._path("author")
        single = self._path("single")
        singlestray = self._path("singlestray")
        caseonly = self._path("caseonly")
        other = self._path("other")
        nested = self._path("nested")
        sub = self._path("nested", "sub")
        archive = self._path("Archive")

        # Same-stem match, among several OPFs in the same folder.
        opf_author = [
            self._path("author", "metadata.opf"),
            self._path("other", "metadata.opf"),
            self._path("author", "a.opf"),
        ]
        ebooks_author = [
            self._path("author", "a.epub"),
            self._path("author", "b.epub"),
            self._path("author", "c.epub"),
        ]
        self._check(self._path("author", "a.epub"), opf_author, ebooks_author, "same stem")

        # Sole metadata.opf in a single-ebook folder.
        self._check(
            self._path("single", "only.epub"),
            [self._path("single", "metadata.opf")],
            [self._path("single", "only.epub")],
            "sole metadata.opf",
        )

        # Unrelated stray OPF beside a single ebook: nothing matches.
        self._check(
            self._path("singlestray", "one.epub"),
            [self._path("singlestray", "stray.opf")],
            [self._path("singlestray", "one.epub")],
            "stray opf single ebook",
        )

        # Several OPF candidates with the same stem (case variant) is ambiguous.
        self._check(
            self._path("author", "a.epub"),
            [self._path("author", "a.opf"), self._path("author", "A.OPF")],
            ebooks_author,
            "ambiguous stem",
        )

        # metadata.opf is not matched when the folder holds several ebooks.
        self._check(
            self._path("author", "b.epub"),
            [self._path("author", "metadata.opf")],
            ebooks_author,
            "metadata.opf with several ebooks",
        )

        # No candidate at all: empty result.
        self._check(self._path("author", "a.epub"), [], ebooks_author, "no candidate")

        # Case-insensitive stem match.
        self._check(
            self._path("caseonly", "book.epub"),
            [self._path("caseonly", "other.opf"), self._path("caseonly", "BOOK.opf")],
            [self._path("caseonly", "book.epub")],
            "case-insensitive stem",
        )

        # An OPF whose stem belongs to another ebook: not matched.
        self._check(
            self._path("other", "book.epub"),
            [self._path("other", "otherbook.opf")],
            [self._path("other", "book.epub"), self._path("other", "otherbook.epub")],
            "opf belonging to another ebook",
        )

        # Nested folder: an OPF in a subfolder never matches the parent ebook.
        self._check(
            self._path("nested", "n.epub"),
            [self._path("nested", "sub", "n.opf")],
            [self._path("nested", "n.epub")],
            "nested folder",
        )

        # Ignored/archived folder: an OPF inside the archive folder is a different
        # folder, so it never matches an ebook that sits beside it.
        self._check(
            self._path("Archive", "a.epub"),
            [self._path("Archive", "a.opf")],
            None,
            "archived folder (no ebook list)",
        )

        # Windows-style paths.
        win_ebook = "C:\\Books\\Author\\book.epub"
        win_opfs = ["C:\\Books\\Author\\metadata.opf", "C:\\Books\\Other\\metadata.opf"]
        self._check(win_ebook, win_opfs, [win_ebook], "windows paths")


# ---------------------------------------------------------------------------
# Scan-level tests. A scan builds one index and reuses it: find_opf_file must no
# longer scan the whole ebook list on every call, and the OPF assignment per
# ebook must be byte-for-byte the "no index" (one-off) result.
# ---------------------------------------------------------------------------


def _write_ebook(root, rel, body="ebook"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return str(path)


def _write_opf(root, rel):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<package/>")
    return str(path)


class ScanOpfIndexWorkTests(TestCase):
    """A scan reads the ebook list a constant number of times, not once per ebook."""

    def _scan_once(self, n_ebooks):
        """Scan a temp tree of ``n_ebooks`` ebooks, counting find_opf_file calls
        that performed a full list scan (no prebuilt index)."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(root), ignore_errors=True)
        for i in range(n_ebooks):
            _write_ebook(root, f"folder{i % 4}/book{i:02d}.epub")
        sf = ScanFolder.objects.create(name="Linear", path=str(root), is_active=True)

        full_scans = []
        real_find = folder_module.find_opf_file

        def spy(ebook_path, opf_files, ebook_files=None, index=None):
            if index is None:
                full_scans.append(ebook_path)
            return real_find(ebook_path, opf_files, ebook_files, index=index)

        with patch("books.scanner.folder.find_opf_file", side_effect=spy):
            scan_directory(str(root), sf, enable_external_apis=False)
        return len(full_scans)

    def test_ebook_list_read_count_does_not_grow_with_N(self):
        count_10 = self._scan_once(10)
        count_40 = self._scan_once(40)
        self.assertEqual(count_10, count_40)


class ScanOpfIndexResultsTests(TestCase):
    """The scan with the index assigns the same OPF per ebook as without it."""

    def test_scan_opfs_match_one_off_results(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(root), ignore_errors=True)

        # stem match, sole metadata.opf, stray opf among several ebooks, nested.
        _write_ebook(root, "pair/a.epub")
        _write_opf(root, "pair/a.opf")
        _write_ebook(root, "single/only.epub")
        _write_opf(root, "single/metadata.opf")
        _write_ebook(root, "multi/m1.epub")
        _write_ebook(root, "multi/m2.epub")
        _write_opf(root, "multi/stray.opf")
        _write_ebook(root, "nested/n.epub")
        _write_opf(root, "nested/sub/n.opf")

        ebook_files, cover_files, opf_files = _collect_files(str(root), {".epub"}, {".jpg"})

        sf = ScanFolder.objects.create(name="Results", path=str(root), is_active=True)
        scan_directory(str(root), sf, enable_external_apis=False)

        # Every ebook's recorded OPF equals the one-off (index=None) result.
        for ebook_path in ebook_files:
            expected = find_opf_file(ebook_path, opf_files, ebook_files)
            book_file = BookFile.objects.get(file_path=ebook_path)
            self.assertEqual(book_file.opf_path or "", expected, f"opf mismatch for {ebook_path}")

        # The unclaimed OPFs (by the one-off rule) become placeholders, nothing else.
        claimed = {find_opf_file(e, opf_files, ebook_files) for e in ebook_files}
        unclaimed = [o for o in opf_files if o not in claimed]
        placeholders = Book.objects.filter(scan_folder=sf, is_placeholder=True)
        self.assertEqual(sorted(p.primary_file.opf_path for p in placeholders), sorted(unclaimed))
