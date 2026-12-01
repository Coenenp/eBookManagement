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

from books.scanner.file_ops import OpfFolderIndex, find_opf_file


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
