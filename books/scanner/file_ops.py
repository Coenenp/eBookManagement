"""File operation utilities for ebook scanning.

This module provides functions for detecting ebook file formats,
finding cover images, and handling OPF metadata files.
"""

import os
import unicodedata
from pathlib import Path


def _dirname(file_path: str) -> str:
    """Directory of a path, treating both ``/`` and ``\\`` as separators."""
    return os.path.dirname(file_path.replace("\\", "/"))


def _basename(file_path: str) -> str:
    """Base name of a path, treating both ``/`` and ``\\`` as separators."""
    return os.path.basename(file_path.replace("\\", "/"))


def _normalized_stem(file_path: str) -> str:
    """Return the NFC-normalized, casefolded stem of a file path."""
    return unicodedata.normalize("NFC", os.path.splitext(_basename(file_path))[0]).casefold()


def get_file_format(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    return {
        ".epub": "epub",
        ".mobi": "mobi",
        ".pdf": "pdf",
        ".azw": "azw",
        ".azw3": "azw3",
        ".cbr": "cbr",
        ".cbz": "cbz",
    }.get(ext, "unknown")


def find_cover_file(ebook_path: str, cover_files: list) -> str:
    """Find cover file located in the same folder as the ebook"""
    ebook_dir = os.path.dirname(ebook_path)
    for cover_file in cover_files:
        if os.path.dirname(cover_file) == ebook_dir:
            return cover_file
    return ""


class OpfFolderIndex:
    """A per-folder lookup index over the OPF and ebook file lists.

    Built once per scan from the flat ``opf_files`` and ``ebook_files`` lists so
    that :func:`find_opf_file` can answer for any ebook without scanning either
    list again. It holds no matching rules: it only precomputes, per folder, the
    OPFs grouped by normalized stem, the ``metadata.opf`` (if any, first in list
    order), and the number of ebooks. The matching rules live exclusively in
    :func:`find_opf_file`, which reads through this index whether it was passed
    in or built for a single call.
    """

    _EMPTY = ()

    def __init__(self, opf_files, ebook_files):
        opf_files = opf_files or []
        ebook_files = ebook_files or []

        opfs_by_folder = {}
        for opf_file in opf_files:
            opfs_by_folder.setdefault(_dirname(opf_file), []).append(opf_file)

        ebook_counts = {}
        for ebook_file in ebook_files:
            folder = _dirname(ebook_file)
            ebook_counts[folder] = ebook_counts.get(folder, 0) + 1

        self._folders = {}
        for folder in set(opfs_by_folder) | set(ebook_counts):
            stem_to_opfs = {}
            metadata_opf = None
            for opf_file in opfs_by_folder.get(folder, self._EMPTY):
                # Keep the first metadata.opf in list order to match the original
                # rule 2, which returns the first matching entry.
                if metadata_opf is None and _basename(opf_file).casefold() == "metadata.opf":
                    metadata_opf = opf_file
                stem_to_opfs.setdefault(_normalized_stem(opf_file), []).append(opf_file)
            self._folders[folder] = {
                "stem_to_opfs": stem_to_opfs,
                "metadata_opf": metadata_opf,
                "ebook_count": ebook_counts.get(folder, 0),
            }

    def stem_matches(self, folder, stem):
        """OPF files in ``folder`` whose normalized stem equals ``stem``."""
        entry = self._folders.get(folder)
        if entry is None:
            return self._EMPTY
        return entry["stem_to_opfs"].get(stem, self._EMPTY)

    def metadata_opf(self, folder):
        """The ``metadata.opf`` in ``folder``, or ``None``."""
        entry = self._folders.get(folder)
        if entry is None:
            return None
        return entry["metadata_opf"]

    def ebook_count(self, folder):
        """The number of ebooks in ``folder``."""
        entry = self._folders.get(folder)
        if entry is None:
            return 0
        return entry["ebook_count"]


def find_opf_file(ebook_path: str, opf_files: list, ebook_files: list = None, index=None) -> str:
    """Find the OPF file that belongs to the ebook.

    Returns, in order:
    1. the OPF in the same folder whose file stem equals the ebook's stem
       (compared NFC-normalized and case insensitive, independent of list order);
       when more than one OPF matches the stem the match is ambiguous and an
       empty string is returned;
    2. otherwise ``metadata.opf`` in that folder, but only when the folder holds
       exactly one ebook file (this rule needs ``ebook_files`` and is skipped when
       it is not passed);
    3. otherwise an empty string.

    ``index`` is an optional, already built :class:`OpfFolderIndex`. When it is
    ``None`` the index is built from ``opf_files`` and ``ebook_files`` for this
    single call, so every existing caller keeps working unchanged. A scan builds
    one index and passes it so the two lists are never scanned once per ebook.
    """
    if index is None:
        index = OpfFolderIndex(opf_files, ebook_files)

    ebook_dir = _dirname(ebook_path)
    ebook_stem = _normalized_stem(ebook_path)

    # Rule 1: stem match in the same folder, independent of list order. More than
    # one stem match is ambiguous: no OPF is assigned so the OPFs surface as
    # orphans instead of being silently guessed.
    stem_matches = index.stem_matches(ebook_dir, ebook_stem)
    if len(stem_matches) == 1:
        return stem_matches[0]
    if len(stem_matches) > 1:
        return ""

    # Rule 2: metadata.opf, only when the folder holds exactly one ebook file.
    # ``ebook_files is None`` means there is no ebook list, so the index built for
    # this call has an ebook count of zero and this rule is skipped, exactly as
    # before.
    if ebook_files is not None and index.ebook_count(ebook_dir) == 1:
        metadata_opf = index.metadata_opf(ebook_dir)
        if metadata_opf is not None:
            return metadata_opf

    return ""
