"""قفل الاعتماديات: requirements.lock مقابل requirements.txt.

`requirements.txt` يبقى النيّة (`>=`)، و `requirements.lock` هو اللي يتثبّت
(نسخ `==` + hashes). هالتست يمنع قفل ناقص ولا قفل بلا hashes، و يثبّت أنّ
التركيب في CI و في venv متاع TN يقراو نفس الملفّات.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "requirements.lock"
DEV_LOCK = ROOT / "requirements-dev.lock"


def _pins(path: Path) -> dict[str, list[str]]:
    """كل `name[extra]==version` مع الـ hashes متاعها."""
    pins: dict[str, list[str]] = {}
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removesuffix("\\").strip()
        if line.startswith("--hash="):
            assert current is not None, f"hash بلا package في {path.name}"
            pins[current].append(line.split("=", 1)[1])
            continue
        if "==" in line:
            current = line.split("==", 1)[0].strip()
            pins[current] = []
    return pins


def _top_level_names(path: Path) -> set[str]:
    names = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "-")):
            continue
        names.add(re.split(r"[\[<>=!~; ]", line, maxsplit=1)[0].strip().lower())
    return names


def test_lock_pins_every_package_with_a_sha256_hash():
    pins = _pins(LOCK)
    assert pins, "requirements.lock فارغ"
    assert not [name for name, hashes in pins.items() if not hashes], "packages بلا hashes"
    assert all(h.startswith("sha256:") for hashes in pins.values() for h in hashes)
    # كل سطر نسخة لازم يكون `==` ماشي `>=`
    for raw in LOCK.read_text(encoding="utf-8").splitlines():
        line = raw.strip().removesuffix("\\").strip()
        if not line or line.startswith(("#", "--hash=")):
            continue
        assert "==" in line, f"سطر بلا تثبيت: {line}"


def test_lock_covers_the_declared_runtime_names():
    pins = _pins(LOCK)
    pinned = {name.split("[")[0].lower() for name in pins}
    declared = _top_level_names(ROOT / "requirements.txt")
    assert declared <= pinned, f"تبعيات في requirements.txt ماشي في الـ lock: {sorted(declared - pinned)}"
    # الإنتاج ما يحتاجش أدوات التست
    assert "pytest" not in pinned
    # التحقّق من Cf-Access JWT: الـ extra و cryptography لازم يبقاو مقفولين
    assert "pyjwt[crypto]" in pins
    assert "cryptography" in pinned


def test_dev_lock_is_a_superset_of_the_runtime_lock():
    runtime = _pins(LOCK)
    dev = _pins(DEV_LOCK)
    assert "pytest" in dev
    for name, hashes in runtime.items():
        assert name in dev, f"{name} ناقص من requirements-dev.lock"
        assert dev[name] == hashes, f"{name}: نسخة/هاش مختلفة بين الـ lock-ين"


def test_install_paths_use_the_locks():
    venv = (ROOT / "scripts" / "make_venv.sh").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    installer = (ROOT / "install_genio_os.sh").read_text(encoding="utf-8")
    for name, text in (("make_venv.sh", venv), ("ci.yml", ci), ("install_genio_os.sh", installer)):
        assert "requirements.lock" in text, f"{name} ما يقراش requirements.lock"
        assert "--require-hashes" in text, f"{name} ما يفرضش الـ hashes"
