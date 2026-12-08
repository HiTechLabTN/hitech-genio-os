"""سكريبت تحقّق الإنتاج: لازم يفرّق بين المتزامن و الماشي، و يرجّع exit code صحيح."""

from __future__ import annotations

import json
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify_production.sh"


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", f"safe.directory={cwd}", *args], cwd=cwd, capture_output=True, text=True
    )


def _sh(args, cwd=ROOT, env=None):
    return subprocess.run(["sh", *args], cwd=cwd, env=env, capture_output=True, text=True)


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "@ZMi HiTech")
    _git(path, "config", "user.email", "azmi.hitech@gmail.com")
    # الملفات الحرجة اللي السكريبت يتحقّق منها
    for rel in (
        "core/proxy.py",
        "web/server.py",
        "web/static/index.html",
        "scripts/setup_githooks.sh",
        ".githooks/commit-msg",
    ):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# placeholder\n", encoding="utf-8")
    # علامات قاعدة الثقة بالـ Cloudflare headers (السكريبت يتحقّق منها)
    (path / "core" / "security.py").write_text(
        "DEFAULT_TRUSTED_NETWORKS = ()\ndef cloudflare_evidence(request):\n    return False\n",
        encoding="utf-8",
    )
    (path / "file.txt").write_text("one\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "first")
    return path


def test_script_and_make_target_exist():
    assert SCRIPT.is_file()
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "\nverify-prod:" in makefile
    assert "verify_production.sh" in makefile


def test_script_covers_every_required_check():
    body = SCRIPT.read_text(encoding="utf-8")
    for needle in (
        "origin/main",
        "/api/status",
        "/api/diag",
        "rule = loopback",
        "peer = 127.0.0.1",
        "api/i18n",
        "x-accel-buffering",
        "no-cache",
        "Secure",
        "login_attempts",
        "cloudflareaccess",
        "CF-Connecting-IP",
        "X-Forwarded-Proto",
    ):
        assert needle in body, needle


@contextmanager
def _stub_server(
    install_dir: Path,
    *,
    rule: str = "loopback",
    peer: str = "127.0.0.1",
    audience_unchecked: bool = False,
    header_only_networks=(),
    omit_trust_fields: bool = False,
):
    """سيرفر HTTP مزيّف: يخلّي السكريبت يعدّي بلا خدمة حقيقية و بلا شبكة."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # بلا ضجيج في stderr
            pass

        def _send(self, code: int, payload, ctype: str = "application/json"):
            raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/diag":
                diag = {
                    "ok": True,
                    "trusted": True,
                    "gate": "trust",
                    "rule": rule,
                    "peer": peer,
                    "client_ip": peer,
                }
                if not omit_trust_fields:
                    diag["audience_unchecked"] = audience_unchecked
                    diag["header_only_networks"] = list(header_only_networks)
                self._send(200, diag)
            elif path == "/api/status":
                self._send(200, {
                    "telemetry": {
                        "version": "9.0.0",
                        "node": "tn",
                        "workspace": str(install_dir / "workspace"),
                    }
                })
            elif path == "/":
                self._send(
                    200,
                    '<div data-i18n="v8.tab.office"></div><script>var gioLocale="ar-TN";</script>',
                    "text/html",
                )
            elif path.startswith("/api/i18n/"):
                code = path.rsplit("/", 1)[-1]
                self._send(200, {
                    "dir": "rtl" if code.startswith("ar") else "ltr",
                    "strings": {"v8.tab.office": "Office", "auth.title.login": "Login"},
                })
            else:
                self._send(404, {"error": "not found"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _live_repo(tmp_path: Path) -> Path:
    repo = _repo(tmp_path / "clone")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _run_full(repo: Path, url: str, *extra):
    return _sh(
        [str(SCRIPT), "--no-public", *extra],
        cwd=repo,
        env={"GENIO_INSTALL_DIR": str(repo), "GENIO_VERIFY_URL": url, "PATH": "/usr/bin:/bin"},
    )


def test_full_run_checks_diag_from_loopback(tmp_path):
    repo = _live_repo(tmp_path)
    with _stub_server(repo) as url:
        result = _run_full(repo, url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "/api/diag" in result.stdout
    assert "diag: rule = loopback" in result.stdout
    assert "diag: peer = 127.0.0.1" in result.stdout
    assert "diag: gate = trust" in result.stdout
    assert "diag: الثقة متحقّقة" in result.stdout


def test_full_run_fails_when_the_audience_is_unchecked(tmp_path):
    """team_domain معمّر بلا audience: التحقّق ما يغطّيش التطبيق ⇒ الإنتاج ما يعدّيش."""
    repo = _live_repo(tmp_path)
    with _stub_server(repo, audience_unchecked=True) as url:
        result = _run_full(repo, url)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "diag: ثقة ضعيفة" in result.stdout
    assert "audience_unchecked=true" in result.stdout
    assert "--allow-weak-trust" in result.stdout
    assert "GENIO_CF_ACCESS_AUD" in result.stdout


def test_full_run_fails_when_header_only_networks_remain(tmp_path):
    """team_domain فارغ: شبكات تتوكّل على هيدر Cloudflare بلا توقيع ⇒ ما يعدّيش."""
    repo = _live_repo(tmp_path)
    with _stub_server(repo, header_only_networks=["10.0.0.0/8", "172.16.0.0/12"]) as url:
        result = _run_full(repo, url)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "diag: ثقة ضعيفة" in result.stdout
    assert "header_only_networks=10.0.0.0/8,172.16.0.0/12" in result.stdout


@pytest.mark.parametrize(
    "kwargs, weak",
    [
        ({"audience_unchecked": True}, "audience_unchecked=true"),
        ({"header_only_networks": ["10.0.0.0/8"]}, "header_only_networks=10.0.0.0/8"),
        (
            {"audience_unchecked": True, "header_only_networks": ["172.16.0.0/12"]},
            "audience_unchecked=true; header_only_networks=172.16.0.0/12",
        ),
    ],
)
def test_allow_weak_trust_downgrades_the_failure_to_a_skip(tmp_path, kwargs, weak):
    """`--allow-weak-trust`: الثقة الضعيفة تتسجّل كتجاوز صريح بدل ما تفشّل."""
    repo = _live_repo(tmp_path)
    with _stub_server(repo, **kwargs) as url:
        result = _run_full(repo, url, "--allow-weak-trust")
    assert result.returncode == 0, result.stdout + result.stderr
    assert weak in result.stdout
    assert "تجاوزناها بـ --allow-weak-trust" in result.stdout
    # تخطّي مسجّل بصراحة، ماشي فشل
    assert "❌ diag: ثقة ضعيفة" not in result.stdout


def test_a_server_without_the_trust_fields_is_only_a_skip(tmp_path):
    """web/server.py قديم ما يعرضش الحقول: تخطّي، ماشي فشل — الفحص 2 يكفي."""
    repo = _live_repo(tmp_path)
    with _stub_server(repo, omit_trust_fields=True) as url:
        result = _run_full(repo, url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ما لقيتش audience_unchecked/header_only_networks" in result.stdout


def test_diag_check_fails_when_the_peer_is_not_loopback(tmp_path):
    repo = _live_repo(tmp_path)
    with _stub_server(repo, rule="blocked", peer="172.30.0.9") as url:
        result = _run_full(repo, url)
    assert result.returncode == 1
    assert "diag: rule = 'blocked'" in result.stdout
    assert "diag: peer = '172.30.0.9'" in result.stdout


def test_diag_check_fails_when_the_service_is_down(tmp_path):
    repo = _live_repo(tmp_path)
    result = _run_full(repo, "http://127.0.0.1:9")  # port مغلوق: curl يفشل
    assert result.returncode == 1
    assert "/api/diag من الـ loopback رجّع 000 " in result.stdout
    assert "000000" not in result.stdout, "رسالة الفشل لازم تعرض 000 مرّة وحدة"
    assert "http://127.0.0.1:9" in result.stdout, "الرسالة لازم تعرض العنوان اللي جُرّب"


def test_code_only_passes_when_head_matches_origin(tmp_path):
    repo = _repo(tmp_path / "clone")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = _sh([str(SCRIPT), "--code-only"], cwd=repo, env={"GENIO_INSTALL_DIR": str(repo), "PATH": "/usr/bin:/bin"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HEAD = origin/main" in result.stdout


def test_code_only_fails_when_the_trust_rule_is_missing(tmp_path):
    """كود قديم في /data/genio-os = 403 على الدومين: لازم يتفشّ

    """
    repo = _repo(tmp_path / "clone")
    (repo / "core" / "security.py").write_text("# نسخة قديمة\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "old security")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = _sh([str(SCRIPT), "--code-only"], cwd=repo, env={"GENIO_INSTALL_DIR": str(repo), "PATH": "/usr/bin:/bin"})
    assert result.returncode == 1
    assert "core/security.py قديم" in result.stdout


def test_code_only_fails_when_the_server_is_behind(tmp_path):
    repo = _repo(tmp_path / "clone")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "file.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "second")  # HEAD ولّى قدام origin/main

    result = _sh([str(SCRIPT), "--code-only"], cwd=repo, env={"GENIO_INSTALL_DIR": str(repo), "PATH": "/usr/bin:/bin"})
    assert result.returncode == 1, result.stdout
    assert "ماشي متزامن" in result.stdout
    assert "update_genio.sh" in result.stdout


def test_missing_installation_fails(tmp_path):
    result = _sh([str(SCRIPT), "--code-only"], env={"GENIO_INSTALL_DIR": str(tmp_path / "roh"), "PATH": "/usr/bin:/bin"})
    assert result.returncode == 1
    assert "ما فمّاش ريبو git" in result.stdout


def test_unknown_argument_exits_2():
    result = _sh([str(SCRIPT), "--nope"])
    assert result.returncode == 2
