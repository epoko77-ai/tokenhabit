#!/usr/bin/env python3
"""hook_check.py regression tests — runs the hook as Claude Code would (stdin JSON).

Every test here encodes a bug that shipped once and must not ship again.
Run: python3 tests/test_hook_check.py
"""

from __future__ import annotations

from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "skill" / "scripts" / "hook_check.py"
CATALOG_MD = REPO / "skill" / "references" / "habit_catalog.md"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}{' — ' + detail if detail else ''}")
        FAILURES.append(name)


def run_hook(mode: str, payload: dict, tmp: Path, extra_env: dict | None = None):
    # HOME·TMPDIR 를 격리해 실제 세션 상태(statusline-last.json, /tmp 마커)를 읽지 않는다.
    env = {**os.environ, "HOME": str(tmp), "TMPDIR": str(tmp)}
    env.pop("CLAUDE_SESSION_ID", None)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(HOOK), mode],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )


def test_posttooluse_mode_accepted() -> None:
    # settings.json 이 `posttooluse` 로 등록됐는데 스크립트 choices 에 없어
    # 매 도구 호출마다 argparse 오류(exit 2)가 나던 버그.
    with tempfile.TemporaryDirectory() as d:
        proc = run_hook("posttooluse", {"session_id": "t-accept", "tool_name": "Bash"}, Path(d))
    check("posttooluse 모드가 exit 0", proc.returncode == 0, proc.stderr.strip()[:200])
    check("posttooluse 모드에 argparse 오류 없음", "invalid choice" not in proc.stderr)


def test_long_session_warns_once() -> None:
    env = {"TOKENHABIT_WARN_CALLS": "3", "TOKENHABIT_WARN_CTX": "999999999"}
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        payload = {"session_id": "t-long", "tool_name": "Bash"}
        outs = [run_hook("posttooluse", payload, tmp, env).stderr for _ in range(4)]
    check("임계 미만(1~2회)은 침묵", outs[0] == "" and outs[1] == "", repr(outs[:2]))
    check("임계 도달(3회)에서 경고", "[tokenhabit H1-03]" in outs[2], outs[2][:200])
    check("같은 세션 재경고 없음", outs[3] == "", outs[3][:200])


def test_long_session_id_matches_catalog() -> None:
    # 설치본에서 장기 세션 경고를 H9-01 로 달았는데, 카탈로그의 H9-01 은
    # '구독·플랜 중복 결제'였다. 경고 ID 는 카탈로그의 같은 증상 패턴이어야 한다.
    src = HOOK.read_text(encoding="utf-8")
    ids = set(re.findall(r"\[tokenhabit (H\d-\d\d)\] 장기 세션", src))
    check("장기 세션 경고 ID 는 H1-03", ids == {"H1-03"}, str(ids))
    catalog = CATALOG_MD.read_text(encoding="utf-8")
    check("카탈로그에 H1-03 항목 존재", "### H1-03 ·" in catalog)


def main() -> int:
    for fn in (
        test_posttooluse_mode_accepted,
        test_long_session_warns_once,
        test_long_session_id_matches_catalog,
    ):
        fn()
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}): {', '.join(FAILURES)}")
        return 1
    print("all hook tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
