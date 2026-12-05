#!/usr/bin/env python3
"""
tokenhabit — hook_check.py  v1.2  (MODE4 런타임 강제 hook)

Claude Code hook으로 등록해 MODE4 행동 룰을 실시간 경고.
경고는 stderr에만, exit 0 고정 — 절대 블로킹하지 않음.

지원 이벤트:
  UserPromptSubmit  — 모호 프롬프트(H5-01/H5-02) · 첫 메시지 긴 설명(H7-01) · 장기 세션(H1-03) 감지
  PreToolUse(Bash)  — 대형 출력 위험 명령(H2-02/H8-02) 감지
  PreToolUse(Read)  — 이미 읽은 파일 재요청(H2-01) 감지
  PostToolUse       — 장기 세션(H1-03) 세션당 1회 비차단 알림

Usage:
  # Claude Code가 stdin으로 hook payload JSON을 전달
  python3 hook_check.py userprompt
  python3 hook_check.py pretooluse
  python3 hook_check.py posttooluse
  python3 hook_check.py self-test

settings.json 등록 예제:
  {
    "hooks": {
      "UserPromptSubmit": [
        {"hooks": [{"type": "command",
          "command": "python3 /path/to/skill/scripts/hook_check.py userprompt"}]}
      ],
      "PreToolUse": [
        {"matcher": "Bash",
          "hooks": [{"type": "command",
            "command": "python3 /path/to/skill/scripts/hook_check.py pretooluse"}]},
        {"matcher": "Read",
          "hooks": [{"type": "command",
            "command": "python3 /path/to/skill/scripts/hook_check.py pretooluse"}]}
      ],
      "PostToolUse": [
        {"hooks": [{"type": "command",
          "command": "python3 /path/to/skill/scripts/hook_check.py posttooluse"}]}
      ]
    }
  }

표준 라이브러리만. LLM 호출 0회.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

# ─── 상수 ────────────────────────────────────────────────────────────────────────

# UserPromptSubmit: 모호 프롬프트 감지 (H5-01/H5-02)
VAGUE_PROMPT_MAX_LEN = 25               # 이 글자 수 이하이면 매우 짧은 프롬프트
VAGUE_PROMPT_PATTERNS = [
    r"^(고쳐줘|수정해줘|분석해줘|확인해줘|개선해줘|리팩토링해줘|설명해줘|만들어줘|작성해줘|검토해줘)[\.\s!?]*$",
    r"^(fix|analyze|check|improve|refactor|explain|create|write|review)\s*\.?\s*$",
]

# UserPromptSubmit: 첫 메시지 긴 설명 감지 (H7-01)
FIRST_MSG_LONG_THRESHOLD = 500          # 첫 메시지가 이 글자 이상이면 CLAUDE.md 영속화 권고

# H1-03: 장기 세션 감지 (세션당 1회 비차단 경고)
# 기준 = 도구 호출 수 또는 누적 컨텍스트 토큰. 환경변수로 조정 가능.
LONG_SESSION_CALLS = int(os.environ.get("TOKENHABIT_WARN_CALLS", "150"))
LONG_SESSION_CTX = int(os.environ.get("TOKENHABIT_WARN_CTX", "350000"))
STATUSLINE_PATH = Path.home() / ".claude" / "statusline-last.json"
STATUSLINE_MAX_AGE_SEC = 1800

# PreToolUse Bash: 대형 출력 위험 명령 패턴 (H2-02/H8-02)
# 필터 없이 대량 출력 가능성이 있는 명령들
RISKY_BASH_PATTERNS = [
    r"\bnpm\s+(test|run\s+build|install)\b",
    r"\bpytest\b",
    r"\bgo\s+test\b",
    r"\bcargo\s+(test|build)\b",
    r"\bnext\s+build\b",
    r"\bcat\s+\S+\.(log|txt|json)\b",
    r"\bjournalctl\b",
    r"\bdocker\s+logs\b",
]
# 필터가 이미 붙어 있으면 경고 면제 (| grep, | head, | tail, > 파일, 2>/dev/null 등)
FILTER_PATTERNS = [
    r"\|\s*(grep|head|tail|awk|sed|wc|cut|sort|uniq)",
    r"\d+>\s*\S+",     # 리디렉션
    r">\s*\S+\.log",
    r"2>/dev/null",
]

# 임시 파일 기반 세션 상태. 훅 payload 의 session_id 가 1순위 —
# 환경변수는 항상 채워지지 않고, ppid 는 재사용되면 다른 세션의 read-set 을 물려받는다.
_PAYLOAD_SESSION_ID: str | None = None


def _set_payload_session_id(payload: dict) -> None:
    global _PAYLOAD_SESSION_ID
    sid = payload.get("session_id")
    if isinstance(sid, str) and sid.strip():
        _PAYLOAD_SESSION_ID = sid.strip()


def _session_key() -> str:
    session_id = (
        _PAYLOAD_SESSION_ID
        or os.environ.get("CLAUDE_SESSION_ID")
        or f"pid{os.getppid()}"
    )
    return re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)[:40]


# H2-01: Read 재읽기 추적 파일
def _session_reads_path() -> Path:
    return Path(tempfile.gettempdir()) / f"tokenhabit_{_session_key()}_reads"


# H7-01: "첫 사용자 프롬프트 이미 봤음" 마커 — Read 추적과 반드시 분리해야
# Read가 먼저 일어나도 H7-01이 정상 발동한다.
def _session_seen_prompt_path() -> Path:
    return Path(tempfile.gettempdir()) / f"tokenhabit_{_session_key()}_seen_prompt"


def _session_calls_path() -> Path:
    return Path(tempfile.gettempdir()) / f"tokenhabit_{_session_key()}_calls"


def _session_warned_long_path() -> Path:
    return Path(tempfile.gettempdir()) / f"tokenhabit_{_session_key()}_warned_long"


def _bump_session_calls(increment: bool) -> int:
    p = _session_calls_path()
    count = 0
    if p.exists():
        try:
            count = int(p.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            count = 0
    if increment:
        count += 1
        try:
            p.write_text(str(count), encoding="utf-8")
        except OSError:
            pass
    return count


def _read_statusline_metrics() -> tuple[int, int]:
    """statusline-last.json에서 (requests, ctx_tokens) 반환. 세션 불일치/만료 시 (0, 0)."""
    if not STATUSLINE_PATH.exists():
        return 0, 0
    try:
        if time.time() - STATUSLINE_PATH.stat().st_mtime > STATUSLINE_MAX_AGE_SEC:
            return 0, 0
        data = json.loads(STATUSLINE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return 0, 0
        if _PAYLOAD_SESSION_ID and data.get("session_id") and data.get("session_id") != _PAYLOAD_SESSION_ID:
            return 0, 0
        pc = data.get("prompt_cache") or {}
        reqs = int(pc.get("requests") or 0) if isinstance(pc, dict) else 0
        cw = data.get("context_window") or {}
        ctx = 0
        if isinstance(cw, dict):
            cu = cw.get("current_usage") or {}
            if isinstance(cu, dict):
                ctx = (
                    int(cu.get("input_tokens") or 0)
                    + int(cu.get("cache_creation_input_tokens") or 0)
                    + int(cu.get("cache_read_input_tokens") or 0)
                )
            if ctx == 0:
                ctx = int(cw.get("total_input_tokens") or 0)
        return reqs, ctx
    except Exception:
        return 0, 0


def _read_transcript_tail_ctx(payload: dict) -> int:
    """statusline이 없을 때 transcript_path 마지막 32KB에서 최근 usage 컨텍스트 추정."""
    tp = payload.get("transcript_path")
    if not isinstance(tp, str) or not tp:
        return 0
    p = Path(tp)
    if not p.exists():
        return 0
    try:
        size = p.stat().st_size
        with p.open("rb") as fp:
            if size > 32768:
                fp.seek(-32768, os.SEEK_END)
            tail = fp.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            if '"usage"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                u = msg["usage"]
                return (
                    int(u.get("input_tokens") or 0)
                    + int(u.get("cache_creation_input_tokens") or 0)
                    + int(u.get("cache_read_input_tokens") or 0)
                )
        return 0
    except Exception:
        return 0


def check_session_boundary(payload: dict, increment_call: bool = False) -> None:
    """H1-03: 장기 세션 감지 — 세션당 1회만 stderr 비차단 경고."""
    warned_marker = _session_warned_long_path()
    if warned_marker.exists():
        return

    calls = _bump_session_calls(increment_call)
    sl_calls, ctx = _read_statusline_metrics()
    if sl_calls > calls:
        calls = sl_calls
    if ctx == 0:
        ctx = _read_transcript_tail_ctx(payload)

    # 테스트/직접 호출 시 payload 오버라이드 지원 (선택)
    if isinstance(payload.get("_test_calls"), int):
        calls = max(calls, payload["_test_calls"])
    if isinstance(payload.get("_test_ctx"), int):
        ctx = max(ctx, payload["_test_ctx"])

    if calls >= LONG_SESSION_CALLS or ctx >= LONG_SESSION_CTX:
        warn(
            f"[tokenhabit H1-03] 장기 세션 감지 (호출 {calls}회 / 컨텍스트 {ctx:,} tok) — "
            "진행 중인 작업은 그대로 마치되, 다음 작업 경계에서 `/compact [포커스]` 또는 짧은 인계 노트 후 /clear 권장. (차단 아님)"
        )
        try:
            warned_marker.write_text("1", encoding="utf-8")
        except OSError:
            pass


def _load_session_reads() -> set[str]:
    p = _session_reads_path()
    if not p.exists():
        return set()
    try:
        return set(p.read_text(encoding="utf-8").splitlines())
    except OSError:
        return set()


def _save_session_reads(paths: set[str]) -> None:
    p = _session_reads_path()
    try:
        p.write_text("\n".join(sorted(paths)), encoding="utf-8")
    except OSError:
        pass  # 쓰기 실패해도 무시


# ─── 이벤트별 경고 생성 ─────────────────────────────────────────────────────────

def warn(msg: str) -> None:
    """stderr에 경고 한 줄 출력."""
    print(msg, file=sys.stderr)


def _extract_message_content(payload: dict) -> str:
    """message.content 폴백 추출. 리스트면 text 블록을 join."""
    mc = payload.get("message", {})
    if not isinstance(mc, dict):
        return ""
    content = mc.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return " ".join(parts)
    return ""


def check_userprompt(payload: dict) -> None:
    """UserPromptSubmit hook 처리."""
    prompt = str(
        payload.get("prompt")
        or payload.get("user_prompt")
        or _extract_message_content(payload)
        or ""
    ).strip()

    if not prompt:
        return

    prompt_len = len(prompt)

    # (a) 매우 짧고 모호한 프롬프트 → H5-01/H5-02
    is_vague = False
    if prompt_len <= VAGUE_PROMPT_MAX_LEN:
        for pat in VAGUE_PROMPT_PATTERNS:
            if re.match(pat, prompt, re.IGNORECASE):
                is_vague = True
                break
        # 패턴 미일치여도 너무 짧고 경로·파일명이 없으면 모호로 판단
        if not is_vague and prompt_len < 15:
            is_vague = True

    if is_vague:
        warn(
            f"[tokenhabit H5-01/H5-02] 모호한 프롬프트 감지: '{prompt[:40]}'\n"
            "  → 파일 경로(@src/foo.py), 증상, 완료 기준을 명시하면 탐색 토큰 절감."
        )

    # (b) 세션 첫 사용자 프롬프트가 긴 프로젝트 설명 → H7-01
    # 첫 프롬프트 여부는 전용 마커 파일로 판단 (Read 추적과 분리 — M4 수정).
    seen_marker = _session_seen_prompt_path()
    is_first_prompt = not seen_marker.exists()
    # 이 프롬프트를 봤다고 마커 기록 (다음 프롬프트는 첫 프롬프트 아님)
    try:
        seen_marker.write_text("1", encoding="utf-8")
    except OSError:
        pass
    if is_first_prompt and prompt_len >= FIRST_MSG_LONG_THRESHOLD:
        warn(
            f"[tokenhabit H7-01] 첫 메시지 길이 {prompt_len:,}자 — 프로젝트 설명이 매 세션 반복되고 있을 수 있음.\n"
            "  → /init 후 CLAUDE.md에 영속화하면 세션당 재타이핑 제거."
        )

    check_session_boundary(payload, increment_call=False)


def check_pretooluse(payload: dict) -> None:
    """PreToolUse hook 처리 — Bash / Read 모두 이 함수로 처리."""
    tool_name = str(
        payload.get("tool_name")
        or payload.get("tool", {}).get("name")
        or ""
    ).strip()

    tool_input = payload.get("tool_input") or payload.get("input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    # ── Bash: 대형 출력 위험 탐지 (H2-02/H8-02) ──────────────────────────────
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if not command:
            return

        # 위험 패턴 일치?
        risky = any(re.search(pat, command, re.IGNORECASE) for pat in RISKY_BASH_PATTERNS)
        if not risky:
            return

        # 이미 필터가 붙어 있으면 면제
        has_filter = any(re.search(pat, command, re.IGNORECASE) for pat in FILTER_PATTERNS)
        if has_filter:
            return

        # 짧은 명령(단순 echo 등) 면제
        if len(command) < 8:
            return

        warn(
            f"[tokenhabit H2-02/H8-02] 대형 stdout 위험 명령: `{command[:80]}`\n"
            "  → | grep -A5 'ERROR\\|FAIL' 또는 > /tmp/out.log 필터 추가 권고. 차단 아님."
        )

    # ── Read: 재읽기 탐지 (H2-01) ─────────────────────────────────────────────
    elif tool_name == "Read":
        file_path = str(tool_input.get("file_path", "")).strip()
        if not file_path:
            return
        # 대형 파일을 offset/limit 으로 나눠 읽는 것은 올바른 패턴이지 재탕이 아니다.
        if tool_input.get("offset") is not None or tool_input.get("limit") is not None:
            return

        already_read = _load_session_reads()
        if file_path in already_read:
            warn(
                f"[tokenhabit H2-01] 이미 읽은 파일 재요청: {file_path}\n"
                "  → '아까 읽은 파일에서 X 부분...' 컨텍스트 참조로 재읽기 생략 권고. 차단 아님."
            )
        else:
            already_read.add(file_path)
            _save_session_reads(already_read)


# ─── self-test ───────────────────────────────────────────────────────────────────

SAMPLE_USERPROMPT_VAGUE = {"prompt": "고쳐줘"}
# 임계(500자) 초과하도록 충분히 길게 — H7-01 실제 발동 검증용
SAMPLE_USERPROMPT_LONG = {"prompt": "안녕하세요. 이 프로젝트는 Next.js 15와 TypeScript를 사용하는 SaaS 플랫폼입니다. " * 12}
SAMPLE_PRETOOLUSE_BASH = {
    "tool_name": "Bash",
    "tool_input": {"command": "npm test"}
}
SAMPLE_PRETOOLUSE_BASH_OK = {
    "tool_name": "Bash",
    "tool_input": {"command": "npm test | grep -A5 FAIL"}
}
SAMPLE_PRETOOLUSE_READ = {
    "tool_name": "Read",
    "tool_input": {"file_path": "/some/file.ts"}
}


def self_test() -> int:
    warn("=== [tokenhabit hook_check self-test] ===\n")

    warn("-- Test 1: 모호한 프롬프트 (H5-01) --")
    check_userprompt(SAMPLE_USERPROMPT_VAGUE)

    warn("\n-- Test 2: 첫 메시지 긴 설명 (H7-01) --")
    # 전용 마커 파일 제거 → '첫 프롬프트' 상태로. (Read 추적과 분리되어 있음)
    seen = _session_seen_prompt_path()
    if seen.exists():
        seen.unlink()
    check_userprompt(SAMPLE_USERPROMPT_LONG)
    warn(f"  (위 H7-01 경고 떠야 정상. 샘플 길이 {len(SAMPLE_USERPROMPT_LONG['prompt'])}자)")

    warn("\n-- Test 2b: Read가 먼저 일어나도 H7-01 발동 확인 (M4 회귀) --")
    # Read 추적 파일을 먼저 생성한 뒤에도 H7-01이 발동해야 한다.
    if seen.exists():
        seen.unlink()
    rp = _session_reads_path()
    if rp.exists():
        rp.unlink()
    check_pretooluse({"tool_name": "Read", "tool_input": {"file_path": "/early/read.ts"}})
    check_userprompt(SAMPLE_USERPROMPT_LONG)
    warn("  (위 H7-01 경고 떠야 정상 — Read 선행에도 침묵하지 않음)")

    warn("\n-- Test 3: Bash 대형 출력 위험 (H2-02) --")
    check_pretooluse(SAMPLE_PRETOOLUSE_BASH)

    warn("\n-- Test 4: Bash 필터 있음 → 경고 없어야 함 --")
    check_pretooluse(SAMPLE_PRETOOLUSE_BASH_OK)
    warn("  (경고 없으면 정상)")

    warn("\n-- Test 5: Read 첫 번째 요청 → 경고 없어야 함 --")
    # 세션 reads 초기화
    if rp.exists():
        rp.unlink()
    check_pretooluse(SAMPLE_PRETOOLUSE_READ)
    warn("  (경고 없으면 정상)")

    warn("\n-- Test 6: Read 동일 파일 재요청 (H2-01) → 경고 있어야 함 --")
    check_pretooluse(SAMPLE_PRETOOLUSE_READ)

    warn("\n-- Test 7: 장기 세션 감지 (H1-03) → 1회 경고 후 동일 세션 침묵 --")
    wm = _session_warned_long_path()
    cp = _session_calls_path()
    if wm.exists():
        wm.unlink()
    if cp.exists():
        cp.unlink()
    check_session_boundary({"_test_calls": LONG_SESSION_CALLS, "_test_ctx": LONG_SESSION_CTX}, increment_call=True)
    warn("  (위 H1-03 경고 1회 출력 후, 아래 재호출은 침묵해야 정상)")
    check_session_boundary({"_test_calls": LONG_SESSION_CALLS + 10, "_test_ctx": LONG_SESSION_CTX + 10000}, increment_call=True)

    warn("\n=== self-test 완료. exit 0 ===")
    return 0


# ─── main ────────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(
        description="tokenhabit hook_check — MODE4 런타임 경고. stderr만, exit 0 고정."
    )
    ap.add_argument(
        "mode",
        choices=["userprompt", "pretooluse", "posttooluse", "self-test"],
        help="훅 이벤트 종류 또는 self-test",
    )
    args = ap.parse_args()

    if args.mode == "self-test":
        return self_test()

    # stdin에서 JSON payload 읽기 (실패 시 빈 dict로 폴백)
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            _set_payload_session_id(payload)
    except Exception:
        payload = {}

    try:
        if args.mode == "userprompt":
            check_userprompt(payload)
        elif args.mode == "pretooluse":
            check_pretooluse(payload)
        elif args.mode == "posttooluse":
            check_session_boundary(payload, increment_call=True)
    except Exception:
        # 어떤 입력에도 크래시 없이 종료
        pass

    return 0  # 항상 exit 0


if __name__ == "__main__":
    raise SystemExit(main())
