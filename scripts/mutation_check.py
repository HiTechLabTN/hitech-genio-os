#!/usr/bin/env python3
"""هارنس الميوتيشن: كل عطب نعرفو (follow-up #7) لازم يستخبّى في التستات.

الفكرة: نبدّلو الكود شوية (طفرة) و نشغّلو **التستات اللي يلزم** تطيح. كان
طفرة عدّات بلا ما تطيّح حتى تست ⇒ العامود الفقري متاع الحماية مكسور (تست
ناقص ولا ضعيف)، و الهارنس يفشل.

كل طفرة:
- النصّ الأصلي لازم يظهر **مرّة وحدة** بالضبط (وإلا الكود تبدّل و الهارنس عيّا).
- بعد التشغيل، الملف يرجّع بايت ببايت و sha256 يتأكّد.
- لازم **كل** تست مسمّى يطيح؛ كان طفرة عدّات، ولا تست واحد ما طاحش ⇒ exit 1.

الاستعمال: `make test-mutations` ولا `python scripts/mutation_check.py`.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAILED_RE = re.compile(r"^FAILED (\S+)", re.MULTILINE)


@dataclass(frozen=True)
class Mutation:
    """طفرة: نصّ في ملف، و التستات اللي لازم تطيح كي نطبّقو."""

    name: str
    path: str
    old: str
    new: str
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        name="negative_cache",
        path="core/security.py",
        old=(
            "    failure = _JWKS_FAILURES.get(url)\n"
            "    if failure and now - failure[0] < _JWKS_FAILURE_TTL:\n"
            '        raise JwksUnavailable(f"cached failure: {failure[1]}")\n'
        ),
        new=(
            "    failure = _JWKS_FAILURES.get(url)\n"
            "    # MUTATION (harness): الكاش السلبي تحيّد — كل طلب يعاود يكلّم الشبكة\n"
        ),
        tests=(
            "tests/test_jwks_cache_and_loop.py::test_a_jwks_failure_is_cached_and_not_refetched",
            "tests/test_jwks_cache_and_loop.py::test_a_successful_fetch_clears_the_negative_cache",
        ),
    ),
    Mutation(
        name="_authorize_on_the_event_loop",
        path="web/server.py",
        old="        user = await run_in_threadpool(_authorize, request)\n",
        new="        user = _authorize(request)  # MUTATION (harness): البوّابة في الـ loop\n",
        tests=(
            "tests/test_jwks_cache_and_loop.py::test_the_gateway_checks_the_identity_off_the_event_loop",
            "tests/test_jwks_cache_and_loop.py::test_a_slow_jwks_fetch_does_not_block_another_request",
        ),
    ),
    Mutation(
        name="audience_required",
        path="core/security.py",
        old='    if conf["errors"]:\n        # إعداد ناقص',
        new=(
            '    if False and conf["errors"]:  # MUTATION (harness): إعداد ناقص يعدّي\n'
            '        # إعداد ناقص'
        ),
        tests=(
            "tests/test_trust_config_enforced.py::test_a_missing_audience_with_verification_on_is_refused",
            "tests/test_trust_config_enforced.py::test_a_placeholder_audience_is_refused",
            "tests/test_trust_config_enforced.py::test_a_malformed_team_domain_is_refused",
        ),
    ),
    Mutation(
        name="header_only_warning",
        path="core/security.py",
        old="    if networks:\n",
        new="    if False and networks:  # MUTATION (harness): تحذير header_only تحيّد\n",
        tests=(
            "tests/test_shipped_cloudflare_config.py::test_header_only_warning_names_the_internal_networks",
            "tests/test_shipped_cloudflare_config.py::test_requests_do_not_repeat_the_header_only_warning",
        ),
    ),
    Mutation(
        name="bootstrap_loopback_gate",
        path="web/routers/auth.py",
        old='    if _is_loopback_peer(request):\n        return "loopback"\n',
        new=(
            "    if True:  # MUTATION (harness): كل peer عندو حقّ أوّل حساب\n"
            '        return "loopback"\n'
        ),
        tests=(
            "tests/test_bootstrap_gate.py::test_a_trusted_tunnel_peer_cannot_create_the_owner",
            "tests/test_bootstrap_gate.py::test_the_data_api_is_closed_before_bootstrap_for_a_trusted_tunnel_peer",
            "tests/test_bootstrap_gate.py::test_a_wrong_or_missing_token_is_refused",
        ),
    ),
)


def _run_tests(tests: tuple[str, ...]) -> tuple[int, set[str], str]:
    """يشغّل التستات المسمّاة بالضبط، و يرجّع (exit code، set متاع FAILED، output)."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=no",
            "-rf",
            "-p",
            "no:cacheprovider",
            *tests,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
    )
    output = proc.stdout + proc.stderr
    return proc.returncode, set(FAILED_RE.findall(proc.stdout)), output


def _check(mutation: Mutation) -> list[str]:
    """يطبّق طفرة، يشغّل تستاتها، يرجّع الملف، و يرجّع لائحة المشاكل."""
    path = ROOT / mutation.path
    original = path.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")

    occurrences = text.count(mutation.old)
    if occurrences != 1:
        return [
            f"{mutation.name}: النصّ الأصلي ظهر {occurrences} مرّة في {mutation.path} "
            "(الميكانيزم تبدّل) — حدّث الهارنس قبل ما تعتمد عليه"
        ]

    try:
        path.write_bytes(text.replace(mutation.old, mutation.new, 1).encode("utf-8"))
        code, failed, output = _run_tests(mutation.tests)
    finally:
        path.write_bytes(original)

    problems: list[str] = []
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        problems.append(f"{mutation.name}: {mutation.path} ما رجعش بايت ببايت كيما كان")

    # تست parametrized يطيح بـ id فيه `[...]`: يكفي أنّ الاسم المسمّى يطابق
    # الأساس، وإلا الهارنس يقول «عاشت» على طفرة قتلت الحالات الكل.
    def _killed(test: str) -> bool:
        return test in failed or any(item.startswith(test + "[") for item in failed)

    survivors = [test for test in mutation.tests if not _killed(test)]
    if code == 0 and not failed:
        problems.append(f"{mutation.name}: الطفرة عاشت — حتى تست ما طاح (تست ناقص ولا ضعيف)")
    elif code != 1:
        tail = "\n".join(output.strip().splitlines()[-12:])
        problems.append(f"{mutation.name}: pytest رجع {code} (ماشي 1 = تستات طايحة)\n{tail}")
    elif survivors:
        problems.append(
            f"{mutation.name}: ما قتلتش {len(survivors)} تست: " + ", ".join(survivors)
        )

    killed = len(mutation.tests) - len(survivors)
    status = "طاح" if killed else "عاشت"
    print(
        f"  [{mutation.name}] {killed}/{len(mutation.tests)} تست {status} "
        f"(sha256 رجع: {digest[:12]})"
    )
    return problems


def main() -> int:
    print(f"mutation_check: {len(MUTATIONS)} طفرات — كل وحدة لازم تطيّح تستاتها")
    problems: list[str] = []
    for mutation in MUTATIONS:
        problems.extend(_check(mutation))

    if problems:
        print(f"\n❌ {len(problems)} مشكلة:")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    print(f"\n✅ كل الطفرات ({len(MUTATIONS)}) تقتلت في تستاتها، و الملفات رجعت كيما كانت")
    return 0


if __name__ == "__main__":
    sys.exit(main())
