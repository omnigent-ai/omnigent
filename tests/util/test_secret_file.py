"""A data-directory secret: made once, in full, readable only by its owner."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from omnigent.util.secret_file import load_or_create_secret


def test_a_new_key_is_made_once_owner_only_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "data" / "service.key"

    secret = load_or_create_secret(path, size=32)

    assert len(secret) == 32
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_or_create_secret(path, size=32) == secret
    # Only the key itself is left: the file it was written in first is gone.
    assert os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("content", ["", "   \n", "not-hex"])
def test_a_key_file_with_no_usable_key_names_the_file(tmp_path: Path, content: str) -> None:
    path = tmp_path / "service.key"
    path.write_text(content)

    with pytest.raises(ValueError, match=re.escape("service.key holds no usable key")):
        load_or_create_secret(path)
