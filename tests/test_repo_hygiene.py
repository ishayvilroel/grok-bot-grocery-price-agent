"""Check the files a publication would include and exercise the Git path guard."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LEGACY_TERMS = (
    "ma" + "rom",
    "מר" + "ום",
    "נו" + "וה",
    "תר" + "צה",
    "נג" + "בה",
    "לנ" + "דאו",
    "בור" + "סה",
    "המכ" + "תש",
    "Ramat " + "Gan",
    "רמת " + "גן",
    "רמת-" + "גן",
    "רמת" + "גן",
    "Giva" + "tayim",
    "גבע" + "תיים",
    "גבע" + "תים",
    "ish" + "ay",
    "/home/" + "box",
    "/work" + "space",
    "agent-" + "data",
    "ta" + "mar",
    "ri" + "na",
)
OLD_BRANCHES = "|".join(("0?7" + "0", "84" + "4", "0?4" + "0"))
PATTERNS = {
    "personal string": "|".join(map(re.escape, LEGACY_TERMS)),
    "email address": r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}\b",
    "phone number": r"(?<!\w)(?:\+972[- .]?(?:0?\d{1,2})|0[2-9]\d?)[- .]?\d{3}[- .]?\d{4}(?!\w)",
    "UUID": r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    "credential in URL": r"[?&](?:sv|sig|token|api[_-]?key|sessionid)=[\w%+/.-]+",
    "credential assignment": (
        r"\b(?:set-cookie|cookie|sessionid|csrftoken|access[_-]?token|api[_-]?key)"
        r"[\"']?\s*[:=]\s*[\"']?(?:[\w.-]+=)?[\w%+/.-]{8,}[\"']?"
    ),
    "authorization value": r"\bauthorization\s*:\s*(?:bearer|basic)\s+[\w%+/.-]{8,}",
    "old branch identifier": (
        rf"(?:\b(?:store[_-]?id|branch[_-]?id)[\"']?\s*[:=>]\s*[\"']?|"
        rf"\b(?:price|promo)(?:full)?\d{{13}}-\d{{3}}-|\b(?:price|promo)_|"
        rf"\b(?:shufersal|freshmarket)(?:[\"']\s*,\s*[\"']|[ /_-]+))(?:{OLD_BRANCHES})(?!\d)"
    ),
}


def _git_directory(path: Path) -> Path:
    """Create scratch Git metadata without initializing or writing any history."""
    (path / "objects").mkdir(parents=True)
    (path / "refs").mkdir()
    (path / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return path


def _git(*args: str, cwd: Path = ROOT, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def test_publication_has_no_personal_data(tmp_path: Path) -> None:
    listed = _git("ls-files", "-z", check=False)
    if listed.returncode:
        # The source bundle can also be distributed without a Git index.
        git_dir = _git_directory(tmp_path / "git")
        listed = _git(f"--git-dir={git_dir}", "ls-files", "--others", "--exclude-standard", "-z")
    paths = [Path(path) for path in listed.stdout.split("\0") if path]
    assert Path("pyproject.toml") in paths, "Publication file inventory is empty or incomplete"

    patterns = {label: re.compile(pattern, re.IGNORECASE) for label, pattern in PATTERNS.items()}
    violations = []
    for path in paths:
        if path == Path("LICENSE"):
            continue
        content = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for label, pattern in patterns.items():
            if pattern.search(path.as_posix()) or pattern.search(content):
                violations.append(f"{path}: {label}")
    assert not violations, "\n".join(violations)


def test_guard_tracked_files(tmp_path: Path) -> None:
    _git_directory(tmp_path / ".git")
    guard = ROOT / "scripts" / "guard_tracked_files.sh"
    allowed = ("ilgp.example.toml", "docs/cookies.md", "docs/raw-material.md", "docs/raw", "my.db.txt")
    forbidden = (
        "nested/session cookies.txt",
        "ilgp.toml",
        "nested/ilgp.toml",
        "snapshot.db",
        "snapshot.db-wal",
        "nested/raw/fixture.xml",
        "raw/another.xml",
        "nested/error\nreport.log",
    )
    for name in (*allowed, *forbidden):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    _git("add", "--", *allowed, cwd=tmp_path)
    subprocess.run(["bash", str(guard)], cwd=tmp_path, check=True, capture_output=True, text=True)

    _git("add", "--", *forbidden, cwd=tmp_path)
    rejected = subprocess.run(["bash", str(guard)], cwd=tmp_path, check=False, capture_output=True, text=True)
    assert rejected.returncode == 1
    assert rejected.stderr.count("Forbidden tracked path:") == len(forbidden)
    assert "raw/fixture.xml" in rejected.stderr
    assert "error\\nreport.log" in rejected.stderr
