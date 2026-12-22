"""Exercise visual snapshot comparisons without launching a browser."""

import sys

import pytest
from PIL import Image

pytest_plugins = ["pytester"]


@pytest.mark.parametrize(
    ("size", "color", "arguments", "outcomes", "has_artifacts"),
    [
        ((8, 8), "white", (), {"passed": 1}, False),
        ((8, 8), "black", (), {"passed": 1, "errors": 1}, True),
        ((10, 8), "white", ("--ignore-size-diff",), {"passed": 1, "errors": 1}, True),
        ((10, 8), "white", (), {"failed": 1}, False),
        ((8, 8), "black", ("--update-snapshots",), {"passed": 1, "errors": 1}, False),
    ],
    ids=["identical", "pixel-mismatch", "size-artifacts", "strict-size", "update-and-verify"],
)
def test_visual_snapshot_plugin_contract(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    size,
    color,
    arguments,
    outcomes,
    has_artifacts,
) -> None:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    pytester.makeini(
        "[pytest]\n"
        "playwright_visual_snapshots_path = snapshots\n"
        "playwright_visual_snapshot_failures_path = failures\n"
    )
    pytester.makeconftest(
        'import pytest\n@pytest.fixture\ndef browser_name():\n    return "chromium"\n'
    )
    pytester.makepyfile(
        test_capture=f"""from io import BytesIO
from PIL import Image

def test_capture(assert_snapshot):
    image = Image.new("RGBA", {size!r}, {color!r})
    output = BytesIO()
    image.save(output, format="PNG")
    assert_snapshot(output.getvalue())
"""
    )
    name = f"test_capture[{sys.platform}].png"
    baseline = pytester.path / "snapshots" / "test_capture" / "test_capture" / name
    baseline.parent.mkdir(parents=True)
    Image.new("RGBA", (8, 8), "white").save(baseline)
    original = baseline.read_bytes()

    command = ("-q", "-p", "pytest_playwright_visual_snapshot.plugin")
    result = pytester.runpytest_subprocess(*command, *arguments)
    result.assert_outcomes(**outcomes)

    artifacts = pytester.path / "failures" / "test_capture" / f"test_capture[{sys.platform}]"
    assert sorted(path.name for path in artifacts.glob("*.png")) == (
        sorted(f"{prefix}_{name}" for prefix in ("actual", "expected", "diff"))
        if has_artifacts
        else []
    )
    if "--update-snapshots" in arguments:
        with Image.open(baseline) as updated:
            assert updated.size == size
            assert updated.getpixel((0, 0)) == (0, 0, 0, 255)
        pytester.runpytest_subprocess(*command).assert_outcomes(passed=1)
    else:
        assert baseline.read_bytes() == original
