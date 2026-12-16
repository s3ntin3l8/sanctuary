"""storage_usage(): what the files under DATA_DIR take, per group."""

import os

import pytest

import app.config
from app.services.storage_usage import storage_usage

pytestmark = pytest.mark.unit


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(app.config, "DATA_DIR", root)
    return root


def _write(root, rel, size):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_files_are_counted_in_their_group(data_dir):
    for rel, size in (
        ("ADV-024-A/letter.pdf", 1),
        ("_TRIAGE/ib-1/scan.pdf", 2),
        ("email_sources/1/7.eml", 4),
        ("gmail_raw/1/abc.eml", 8),
        ("scans/processed/x/page.pdf", 16),
        ("ai_debug/runs.jsonl", 32),
        ("gmail_replay/previous_imports.json", 64),
        ("loose.txt", 128),
    ):
        _write(data_dir, rel, size)

    usage = storage_usage()

    assert (usage.documents.bytes, usage.documents.files) == (3, 2)
    assert (usage.mail.bytes, usage.mail.files) == (12, 2)
    assert (usage.scans.bytes, usage.scans.files) == (16, 1)
    assert (usage.other.bytes, usage.other.files) == (224, 3)
    assert usage.complete


def test_missing_folders_are_zero(data_dir):
    usage = storage_usage()
    for group in (usage.documents, usage.mail, usage.scans, usage.other):
        assert (group.bytes, group.files) == (0, 0)
    assert usage.complete


def test_hard_link_counts_once_and_symlinks_are_not_followed(data_dir, tmp_path):
    original = _write(data_dir, "ADV-1/a.pdf", 10)
    os.link(original, data_dir / "ADV-1" / "b.pdf")
    outside = _write(tmp_path, "outside/big.bin", 1000).parent
    (data_dir / "ADV-1" / "dir-link").symlink_to(outside)
    (data_dir / "ADV-1" / "file-link").symlink_to(outside / "big.bin")
    (data_dir / "ADV-2").symlink_to(outside)

    usage = storage_usage()

    assert (usage.documents.bytes, usage.documents.files) == (10, 1)
    assert usage.other.files == 0
    assert usage.complete


def test_file_removed_during_the_walk_is_skipped(data_dir, monkeypatch):
    _write(data_dir, "ADV-1/stays.pdf", 3)
    gone = _write(data_dir, "ADV-1/gone.pdf", 5)
    real_lstat = os.lstat

    def lstat(path, **kwargs):  # shutil.rmtree passes dir_fd
        if path == str(gone):
            gone.unlink(missing_ok=True)
        return real_lstat(path, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)

    usage = storage_usage()

    assert (usage.documents.bytes, usage.documents.files) == (3, 1)
    assert usage.complete


def test_unreadable_folder_marks_the_result_incomplete(data_dir, monkeypatch, caplog):
    _write(data_dir, "ADV-1/a.pdf", 3)
    locked = _write(data_dir, "ADV-2/b.pdf", 5).parent
    real_scandir = os.scandir

    def scandir(path):
        if os.fspath(path) == str(locked):
            raise PermissionError(13, "Permission denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)

    usage = storage_usage()

    assert (usage.documents.bytes, usage.documents.files) == (3, 1)
    assert not usage.complete
    assert "Could not read" in caplog.text
