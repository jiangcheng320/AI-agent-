import hashlib
import os
from unittest.mock import patch

from content_quality import license_binding


def test_authorized_file_modified_after_creation(tmp_path):
    path = tmp_path / "license.txt"
    path.write_bytes(b"first")
    path.write_bytes(b"final")
    os.utime(path, (1700000000, 1700000000))
    assert license_binding.compute_sha256(path) == hashlib.sha256(b"final").hexdigest()


def test_file_changed_during_verification_is_rejected(tmp_path):
    path = tmp_path / "license.txt"
    path.write_bytes(b"first")
    real = os.fstat
    calls = []

    def checked(fd):
        calls.append(fd)
        if len(calls) == 2:
            path.write_bytes(b"different")
        return real(fd)

    with patch.object(license_binding.os, "fstat", checked):
        assert license_binding.compute_sha256(path) == ""
    assert len(calls) == 2
