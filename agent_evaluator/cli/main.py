"""
agent-eval CLI — Agent Evaluator 설정 마법사.

사용법:
    agent-eval init       API 키 대화형 설정
    agent-eval check      현재 설정 상태 확인
    agent-eval --version  버전 출력
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import os
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Callable

try:
    __version__ = _pkg_version("agent-evaluator")
except PackageNotFoundError:
    try:
        from agent_evaluator import __version__
    except ImportError:
        __version__ = "unknown"

from agent_evaluator.cli._utils import ColoredHelpFormatter, _supports_color
from agent_evaluator.cli.abtest import build_abtest_subparser, cmd_abtest
from agent_evaluator.cli.benchmark import build_benchmark_subparser, cmd_benchmark
from agent_evaluator.cli.claims import build_claims_subparser, cmd_claims
from agent_evaluator.cli.claude import build_claude_subparser, cmd_claude
from agent_evaluator.cli.dataset import cmd_dataset
from agent_evaluator.cli.decisions import cmd_decisions
from agent_evaluator.cli.diagnose import cmd_diagnose
from agent_evaluator.cli.experiment import build_experiment_subparser, cmd_experiment
from agent_evaluator.cli.feedback import build_feedback_subparser, cmd_feedback
from agent_evaluator.cli.gate import cmd_gate
from agent_evaluator.cli.improve import build_improve_subparser, cmd_improve
from agent_evaluator.cli.monitor import build_monitor_subparser, cmd_monitor
from agent_evaluator.cli.opencode import build_opencode_subparser, cmd_opencode
from agent_evaluator.cli.status import build_status_subparser, cmd_status
from agent_evaluator.cli.targets import build_target_subparser, cmd_target
from agent_evaluator.cli.trend import build_trend_subparser, cmd_trend
from agent_evaluator.config import (
    DEFAULTS,
    find_dotenv,
    get_global_env_path,
    key_source,
    load_env,
)

# ---------------------------------------------------------------------------
# ANSI 색상 (터미널이 아닌 경우 비활성화)
# ---------------------------------------------------------------------------

_COLOR = _supports_color()

R  = "\033[0m"    if _COLOR else ""
B  = "\033[1m"    if _COLOR else ""   # bold
G  = "\033[32m"   if _COLOR else ""   # green
Y  = "\033[33m"   if _COLOR else ""   # yellow
C  = "\033[36m"   if _COLOR else ""   # cyan
D  = "\033[2m"    if _COLOR else ""   # dim
RD = "\033[31m"   if _COLOR else ""   # red
BL = "\033[34m"   if _COLOR else ""   # blue


def _ok(msg: str)   -> str: return f"{G}✅ {msg}{R}"
def _warn(msg: str) -> str: return f"{Y}⚠️  {msg}{R}"
def _err(msg: str)  -> str: return f"{RD}❌ {msg}{R}"
def _info(msg: str) -> str: return f"{BL}ℹ  {msg}{R}"
def _dim(msg: str)  -> str: return f"{D}{msg}{R}"
def _hdr(msg: str)  -> str: return f"{B}{C}{msg}{R}"


# ---------------------------------------------------------------------------
# ColoredHelpFormatter — argparse 도움말 컬러 출력 (agent_evaluator.cli._utils가
# 정의를 갖고 있다 — autopilot.py 등 다른 서브커맨드 모듈과 공유하기 위해서다).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 키 메타데이터
# ---------------------------------------------------------------------------

KEY_DEFS: list[dict] = [
    {
        "env":      "OPENAI_API_KEY",
        "label":    "OpenAI API Key",
        "required": False,
        "used_for": "@agent_eval(framework='openai') · LLMJudge · DeepEval · Ragas (already a core dependency — just add the key)",
        "url":      "https://platform.openai.com/api-keys",
        "prefix":   "sk-",
        "companion": [
            ("OPENAI_MODEL", "gpt-5-nano", "Model name to use"),
            ("AGENT_EVALUATOR_JUDGE_PROVIDER", "auto", "LLM Judge provider (auto / openai / anthropic)"),
        ],
    },
    {
        "env":      "ANTHROPIC_API_KEY",
        "label":    "Anthropic API Key",
        "required": False,
        "used_for": "@agent_eval(framework='anthropic') · Claude evaluation (already a core dependency — just add the key)",
        "url":      "https://console.anthropic.com/settings/keys",
        "prefix":   "sk-ant-",
        "companion": [
            ("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001", "Claude model name to use"),
        ],
    },
]



# ---------------------------------------------------------------------------
# 헬퍼: 마스킹
# ---------------------------------------------------------------------------

def _mask(value: str | None) -> str:
    """API 키를 앞 8자 + ... 형태로 마스킹한다."""
    if not value:
        return ""
    visible = min(8, max(1, len(value) - 3))
    return value[:visible] + "..."


def _current_value(env_var: str) -> tuple[str | None, str]:
    """
    환경 변수의 현재 값과 출처를 반환한다.

    config._PRE_LOAD_KEYS 스냅샷을 통해 시스템 환경 변수와
    .env 로드 값을 정확히 구별한다.

    Returns:
        (value_or_None, source_label)
        source_label: "system env" | "loaded .env" | "not set"
    """
    val = os.environ.get(env_var, "")
    if not _is_real_key(val):
        return None, "not set"
    return val, key_source(env_var)


# ---------------------------------------------------------------------------
# .env 파일 읽기 / 쓰기
# ---------------------------------------------------------------------------

def _read_env_file(path: Path) -> dict[str, str]:
    """기존 .env 파일을 파싱해 {key: value} 딕셔너리로 반환한다."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    result[key] = val
    return result


def _update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """
    .env 파일의 특정 키만 업데이트하거나 새로 추가한다.
    기존 주석·공백·다른 키는 그대로 보존한다.
    """
    lines: list[str] = []
    updated_keys: set = set()

    if env_path.is_file():
        with open(env_path, encoding="utf-8") as f:
            raw_lines = f.read().splitlines()

        for line in raw_lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in updates:
                    lines.append(f'{key}={updates[key]}')
                    updated_keys.add(key)
                    continue
            lines.append(line)
    else:
        lines = []

    # 파일에 없던 새 키 추가
    new_keys = [k for k in updates if k not in updated_keys]
    if new_keys:
        if lines and lines[-1].strip():   # 빈 줄 구분
            lines.append("")
        lines.append("# Added by agent-eval init")
        for key in new_keys:
            lines.append(f"{key}={updates[key]}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        if lines:
            f.write("\n")
    # API 키 파일은 소유자만 읽기/쓰기 가능하도록 제한 (POSIX: 0o600)
    try:
        env_path.chmod(0o600)
    except OSError:
        pass  # Windows 등 미지원 플랫폼에서는 무시


# ---------------------------------------------------------------------------
# 저장 위치 선택
# ---------------------------------------------------------------------------

def _choose_save_location(detected: Path | None) -> Path | None:
    """
    .env 저장 위치를 대화형으로 묻고 경로를 반환한다.
    None 이면 저장하지 않는다.
    """
    print()
    print(f"{B}Where do you want to save?{R}")

    options: list[tuple[str, Path | None]] = []

    if detected:
        label = f"Update existing file       {_dim(str(detected))}"
        options.append((label, detected))

    cwd_env = Path.cwd() / ".env"
    if not detected or detected != cwd_env:
        label = f"Create in current directory {_dim(str(cwd_env))}"
        options.append((label, cwd_env))

    global_env = get_global_env_path()
    label = f"Global config file         {_dim(str(global_env))}"
    options.append((label, global_env))

    options.append(("Don't save  (set env vars manually)", None))

    for i, (label, _) in enumerate(options, 1):
        print(f"  [{i}] {label}")

    default = 1
    try:
        raw = input(f"\nChoose [{default}]: ").strip()
        idx = int(raw) - 1 if raw else default - 1
        if not (0 <= idx < len(options)):
            raise ValueError
    except (ValueError, EOFError):
        idx = default - 1

    _, chosen_path = options[idx]
    return chosen_path


# ---------------------------------------------------------------------------
# cmd_init
# ---------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> int:  # noqa: C901
    """대화형 API 키 설정 마법사."""

    print()
    print(_hdr(f"  Agent Evaluator v{__version__} — Setup Wizard  "))
    print(_dim("─" * 50))

    # .env 탐색
    detected = find_dotenv()
    global_env = get_global_env_path()

    if detected:
        print(_info(f".env found: {detected}"))
        load_env(detected)
    elif global_env.is_file():
        print(_info(f"Global config loaded: {global_env}"))
        load_env()
    else:
        print(_dim("  No .env file found. A new one will be created."))

    print()

    # 수집할 키값 저장
    to_save: dict[str, str] = {}

    for step_num, key_def in enumerate(KEY_DEFS, 1):
        env_var   = key_def["env"]
        label     = key_def["label"]
        required  = key_def["required"]
        used_for  = key_def["used_for"]
        url       = key_def["url"]
        companions = key_def["companion"]

        badge = f"{RD}required{R}" if required else f"{D}optional{R}"
        print(f"{B}[{step_num}/{len(KEY_DEFS)}] {label}{R}  {badge}")
        print(f"  {_dim('Used for:')} {used_for}")
        print(f"  {_dim('Get key:')} {url}")

        current_val, source = _current_value(env_var)

        if current_val:
            print(f"  Current value: {G}{_mask(current_val)}{R}  {_dim(f'({source})')}")
            try:
                keep = input("  Keep existing? [Y/n]: ").strip().lower()
            except EOFError:
                keep = "y"
            if keep in ("n", "no"):
                # 새 값 입력
                prompt = "  Enter API key (blank to skip): "
                try:
                    new_val = getpass.getpass(prompt).strip()
                except (EOFError, getpass.GetPassWarning):
                    new_val = ""

                if new_val:
                    to_save[env_var] = new_val
                    print(f"  {G}→ Will be saved{R}  {_dim(_mask(new_val))}")
        else:
            print(f"  Current value: {_dim('not set')}")
            # 새 값 입력
            prompt = "  Enter API key (blank to skip): "
            try:
                new_val = getpass.getpass(prompt).strip()
            except (EOFError, getpass.GetPassWarning):
                new_val = ""

            if new_val:
                to_save[env_var] = new_val
                print(f"  {G}→ Will be saved{R}  {_dim(_mask(new_val))}")

        # companion 설정값 처리 (키가 있거나 새로 설정된 경우)
        effective_val = to_save.get(env_var) or current_val
        if effective_val:
            for comp_var, comp_default, comp_desc in companions:
                comp_cur, comp_src = _current_value(comp_var)

                # 모델명 등은 마스킹하지 않음 (키가 아니므로)
                val_display = _mask(comp_cur) if "KEY" in comp_var else (comp_cur or "")

                if comp_cur:
                    print(f"  {comp_var}: {val_display}  {_dim(f'({comp_src})')}")
                    if comp_cur != comp_default:
                        print(f"  {Y}Notice: New code default is {comp_default}{R}")

                    try:
                        keep_comp = input(f"  Keep existing {comp_var}? [Y/n]: ").strip().lower()
                    except EOFError:
                        keep_comp = "y"

                    if keep_comp in ("n", "no"):
                        comp_cur = None  # Force re-entry

                if not comp_cur:
                    try:
                        comp_input = input(
                            f"  {comp_var} [{comp_default}]  ({comp_desc}): "
                        ).strip()
                    except EOFError:
                        comp_input = ""
                    to_save[comp_var] = comp_input or comp_default

        print()

    # 기타 설정 (AGENT_EVALUATOR_OUTPUT_DIR)
    print(f"{B}[Other] Output Directory{R}")
    out_cur, out_src = _current_value("AGENT_EVALUATOR_OUTPUT_DIR")
    if out_cur:
        print(f"  Current value: {out_cur}  {_dim(f'({out_src})')}")
        try:
            keep = input("  Keep existing? [Y/n]: ").strip().lower()
        except EOFError:
            keep = "y"
        if keep in ("n", "no"):
            out_cur = None

    if not out_cur:
        try:
            new_out = input("  Results directory [./results]: ").strip()
        except EOFError:
            new_out = ""
        to_save["AGENT_EVALUATOR_OUTPUT_DIR"] = new_out or "./results"

    print()

    if not to_save:
        print(_ok("No changes. Using existing configuration."))
        return 0

    # 저장 위치 결정
    save_path = _choose_save_location(detected)

    if save_path is None:
        print()
        print(_warn("Not saved. Set environment variables manually:"))
        for k, v in to_save.items():
            # 보안: API 키 값은 마스킹하여 출력 (터미널 스크롤백·로그 노출 방지)
            print(f"  export {k}={_mask(v)}  {_dim('← replace with actual value')}")
        return 0

    # 파일 쓰기
    _update_env_file(save_path, to_save)

    print()
    print(_ok(f"Configuration saved → {save_path}"))
    print()

    # 저장된 키에 따라 필요한 extra 설치 힌트 — "extra"가 없는 KEY_DEFS 항목(예: openai/
    # anthropic는 코어 의존성이라 별도 extra가 없음)은 건너뛴다.
    extras_needed: list[str] = []
    for kd in KEY_DEFS:
        extra = kd.get("extra")
        if kd["env"] in to_save and extra and extra not in extras_needed:
            extras_needed.append(extra)
    if extras_needed:
        print(_dim("  Required packages:"))
        for extra in extras_needed:
            print(f"    {C}pip install 'agent-evaluator[{extra}]'{R}")
        print()

    print(_dim("  To auto-load from your library:"))
    print(f"    {C}from agent_evaluator.config import load_env{R}")
    print(f"    {C}load_env()  # or specify dotenv_path=Path('...'){R}")
    print()
    print(_dim("  The project .env is auto-detected. (CWD → parent directory search)"))
    return 0


# ---------------------------------------------------------------------------
# cmd_check
# ---------------------------------------------------------------------------

def cmd_check(_args: argparse.Namespace) -> int:
    """현재 환경 설정 상태를 출력한다."""

    # .env 로드
    detected = find_dotenv()
    loaded_from = None
    if detected:
        load_env(detected)
        loaded_from = detected
    else:
        load_env()
        global_env = get_global_env_path()
        if global_env.is_file():
            loaded_from = global_env

    print()
    print(_hdr(f"  Agent Evaluator v{__version__} — Configuration Status  "))
    print(_dim("─" * 50))

    if loaded_from:
        print(_info(f"Loaded .env: {loaded_from}"))
    else:
        print(_dim("  No .env file (using system environment variables only)"))
    print()

    # 존재하는 .env 파일들
    existing_files: list[Path] = []
    if detected:
        existing_files.append(detected)
    global_env = get_global_env_path()
    if global_env.is_file() and global_env not in existing_files:
        existing_files.append(global_env)

    if existing_files:
        print(f"{B}Detected .env files:{R}")
        for p in existing_files:
            keys_in_file = list(_read_env_file(p).keys())
            print(f"  {p}  {_dim(f'({len(keys_in_file)} keys)')}")
        print()

    # API 키 상태
    print(f"{B}API Key Status:{R}")
    rows: list[tuple[str, str, str, str]] = []
    for kd in KEY_DEFS:
        env_var = kd["env"]
        label   = kd["label"]
        val, src = _current_value(env_var)
        if val:
            status = f"{G}✅  {_mask(val)}{R}"
        elif kd["required"]:
            status = f"{RD}❌  not set (required){R}"
        else:
            status = f"{D}⚪  not set (optional){R}"
        rows.append((env_var, label, status, src))

    max_env = max(len(r[0]) for r in rows)
    for env_var, _label, status, src in rows:
        pad = " " * (max_env - len(env_var))
        src_label = f"  {_dim(f'({src})')}" if src != "not set" else ""
        print(f"  {env_var}{pad}  {status}{src_label}")

    print()

    # 기타 설정 (DEFAULTS 상수로 단일 출처 유지)
    print(f"{B}Other Settings:{R}")
    for extra_var, _desc in [
        ("AGENT_EVALUATOR_OUTPUT_DIR", "Results directory"),
        ("OPENAI_MODEL",               "OpenAI model"),
        ("ANTHROPIC_MODEL",            "Claude model"),
        ("LANGCHAIN_TRACING_V2",       "LangChain tracing"),
        ("LANGCHAIN_PROJECT",          "LangChain project"),
    ]:
        default_val = DEFAULTS.get(extra_var, "")
        val = os.getenv(extra_var, default_val)
        print(f"  {extra_var:35s}  {val}")

    # 패키지 설치 상태
    print()
    print(f"{B}Package Status:{R}")
    # extra=None → core dependency (openai/anthropic); "not installed" means the base
    # install itself is broken/incomplete, not that an extra is missing.
    _PKG_MAP = [
        ("openai",     None,         "@agent_eval(framework='openai') · LLMJudge · DeepEval · Ragas"),
        ("anthropic",  None,         "@agent_eval(framework='anthropic') · LLMJudge"),
        ("langchain",  "langchain",  "@agent_eval(framework='langchain') · LangChain integration"),
        ("deepeval",   "eval",       "DeepEvalAdapter"),
        ("ragas",      "eval",       "RagasAdapter"),
    ]
    for pkg, extra, usage in _PKG_MAP:
        try:
            importlib.import_module(pkg)
            print(f"  {G}✅{R}  {pkg:12s}  {_dim(usage)}")
        except ImportError:
            hint = (
                "pip install --upgrade agent-evaluator"
                if extra is None else f"pip install agent-evaluator[{extra}]"
            )
            print(f"  {D}⚪{R}  {pkg:12s}  {_dim(f'not installed  →  {hint}')}")

    print()
    print(_dim("  Run 'agent-eval init' to configure missing keys."))
    print()
    return 0


# ---------------------------------------------------------------------------
# cmd_version
# ---------------------------------------------------------------------------

def cmd_version(_args: argparse.Namespace) -> int:
    print(f"agent-evaluator {__version__}")
    return 0


# ---------------------------------------------------------------------------
# _print_welcome — `agent-eval` (인수 없음) 전용 웰컴 화면
# ---------------------------------------------------------------------------

_PLACEHOLDER_PREFIXES = ("your-", "your_", "<", "REPLACE", "CHANGE", "TODO", "FIXME", "example")

def _is_real_key(value: str) -> bool:
    """플레이스홀더나 빈 값을 실제 키로 오인하지 않도록 검증한다."""
    if not value:
        return False
    low = value.lower()
    return not any(low.startswith(p.lower()) for p in _PLACEHOLDER_PREFIXES)


def _print_welcome() -> None:
    """agent-eval 을 인수 없이 실행했을 때의 간결한 시작 화면."""

    # ── API 키 빠른 상태 체크 (import 없이 os.environ 직독) ──────────────
    load_env()
    _key_vars = [
        ("OPENAI_API_KEY",    "OpenAI",    False),
        ("ANTHROPIC_API_KEY", "Anthropic", False),
    ]
    set_count = sum(1 for k, _, _ in _key_vars if _is_real_key(os.environ.get(k, "")))
    total     = len(_key_vars)

    key_lines = []
    for env_var, label, required in _key_vars:
        if _is_real_key(os.environ.get(env_var, "")):
            key_lines.append(f"  {G}✔{R}  {label}")
        elif required:
            key_lines.append(f"  {RD}✘{R}  {label} {RD}(required — run agent-eval init){R}")
        else:
            key_lines.append(f"  {D}–{R}  {label} {D}(optional){R}")

    bar_filled = "█" * set_count
    bar_empty  = "░" * (total - set_count)
    bar_color  = G if set_count == total else (Y if set_count > 0 else RD)
    bar        = f"{bar_color}{bar_filled}{D}{bar_empty}{R}"

    print()
    print(f"  {B}{C}Agent Evaluator{R}  {D}v{__version__}{R}")
    print(f"  {D}{'─' * 36}{R}")
    print()
    print(f"  {B}API Key Status{R}  {bar}  {set_count}/{total}")
    for line in key_lines:
        print(line)
    print()
    print(f"  {B}Commands{R}")
    print(f"  {Y}init{R}       Interactive API key setup wizard")
    print(f"  {Y}check{R}      Show current configuration status")
    print(f"  {Y}dashboard{R}  Run the web dashboard  {D}(default port 8765){R}")
    print(f"  {Y}monitor{R}    Live monitoring  {D}(Phoenix + OTEL){R}")
    print(f"  {Y}gate{R}       CI/CD quality gating  {D}(pass/fail by threshold){R}")
    print(f"  {Y}diagnose{R}   Gate root-cause diagnosis  {D}(RCA, informational){R}")
    print(f"  {Y}abtest{R}     Statistical A/B comparison of 2+ result files")
    print(f"  {Y}trend{R}      Sequential evaluation trend analysis  {D}(TCR·accuracy regression){R}")
    print(f"  {Y}dataset{R}    Golden datasets  {D}(build / promote / health){R}")
    print(f"  {Y}target{R} · {Y}benchmark{R} · {Y}experiment{R} · {Y}improve{R}  "
          f"{D}SLOs, reference frame, and the closed improvement loop (.aoo/){R}")
    print(f"  {Y}claims{R}     Team scope claims  {D}(.aoo/claims.jsonl){R}")
    print(f"  {Y}autopilot{R}  Harness Autopilot M0  {D}(multi-task/team registry, dashboard){R}")
    print(f"  {Y}opencode{R} · {Y}claude{R}  Install the LiveGuardrail plugin / CLI hooks")
    print(f"  {Y}--version{R}  Show version")
    print()
    print(f"  {D}Full options: {R}{C}agent-eval --help{R}")
    print()


# ---------------------------------------------------------------------------
# cmd_dashboard
# ---------------------------------------------------------------------------


def cmd_dashboard(args: argparse.Namespace) -> int:
    """Start the FastAPI server and open /dashboard (developer/QM view)."""
    try:
        import uvicorn
    except ImportError:
        print(
            f"{RD}❌  uvicorn is not installed.{R}\n"
            f"   Install with: pip install 'agent-evaluator[serve]'",
            file=sys.stderr,
        )
        return 1

    try:
        from agent_evaluator.serve.server import create_app
    except ImportError as exc:
        print(f"{RD}❌  Failed to load server module: {exc}{R}", file=sys.stderr)
        return 1

    raw_dir      = getattr(args, "results_dir", None)
    host         = getattr(args, "host",    "127.0.0.1")
    port         = getattr(args, "port",    8765)
    watch        = getattr(args, "watch",   False)
    open_browser = getattr(args, "open",    True)
    offline      = getattr(args, "offline", False)
    title        = getattr(args, "title",   "Agent Evaluator — Dev Dashboard")
    # SPEC-005: CLI 플래그 우선, 없으면 환경변수 폴백. 둘 다 없으면 auth_token=None(무인증, 기존 동작).
    auth_token   = getattr(args, "auth_token", None) or os.environ.get("AGENT_EVALUATOR_DASHBOARD_TOKEN")

    user_specified = raw_dir not in (None, "./results", "results")
    if user_specified:
        results_dir = Path(raw_dir).resolve()
    else:
        default_dir = Path("./results").resolve()
        has_results = default_dir.exists() and any(default_dir.rglob("*.json"))
        if has_results:
            results_dir = default_dir
        else:
            try:
                from agent_evaluator.utils.path_helpers import get_evaluation_results_dir
                detected = get_evaluation_results_dir()
                if detected.exists() and any(detected.rglob("*.json")):
                    results_dir = detected
                    print(f"  {_dim(f'ℹ  Results directory auto-detected: {results_dir}')}")
                else:
                    results_dir = default_dir
            except Exception:
                results_dir = default_dir

    if not results_dir.exists():
        results_dir.mkdir(parents=True, exist_ok=True)

    base_url = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"
    json_files = list(results_dir.rglob("*.json"))
    n_files = len([f for f in json_files
                   if not any(p in str(f) for p in
                              ("traces/", "audit_logs/", "annotations/",
                               "transparent_reports/", "golden_datasets/"))])
    print()
    print(f"  {B}Agent Evaluator Dev Dashboard{R} v{__version__}")
    print(f"  {'─' * 40}")
    print(f"  📁  Results dir   : {results_dir}  ({n_files} files found)")
    print(f"  🗂️   Dev Dashboard : {base_url}/dashboard")
    print(f"  🌐  Dashboard     : {base_url}")
    print(f"  📊  Slides        : {base_url}/slides")
    print(f"  📡  API docs      : {base_url}/api/docs")
    print(f"  🔄  Watch mode    : {'ON' if watch else 'OFF'}")
    print(f"  🔒  Auth          : {'ON (Bearer token required)' if auth_token else 'OFF (localhost-only assumption)'}")
    print()
    print(f"  {_dim('Press Ctrl+C to stop')}")
    print()

    app = create_app(
        results_dir=results_dir,
        title=title,
        watch=watch,
        version=__version__,
        offline=offline,
        auth_token=auth_token,
    )

    if open_browser:
        import threading
        import webbrowser
        url = f"{base_url}/dashboard"

        def _open():
            import time
            time.sleep(1.2)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


# ---------------------------------------------------------------------------
# 라이브러리 사용자용 헬퍼: config 모듈에서 재export
# (cli/main.py 를 라이브러리 모드로 임포트하는 비용 없이 사용 가능)
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# CLI 플러그인 로더 — entry-points 그룹 "agent_evaluator.cli_plugins"
#
# 대부분의 서브커맨드(gate/dashboard/claims/...)는 이 파일이 직접 import한다 —
# 전부 이 SDK 자체의 핵심 기능이라 바꿀 이유가 없다. 반면 Harness Autopilot
# (agent_evaluator/cli/autopilot.py)은 성격이 다르다 — 하니스 메서드론이라는
# 특정 워크플로를 자동화하는, 아직 실험 단계인 별개 도구다. 언젠가 별도
# 배포판(예: agent-evaluator를 의존성으로 갖는 harness-autopilot 패키지)으로
# 분리될 가능성을 열어두기 위해, 이 파일은 autopilot 모듈을 직접 import하지
# 않고 entry-points로만 찾는다 — 분리될 때 pyproject.toml의 entry-points
# 선언만 그 패키지로 옮기면 되고, main.py는 코드 변경이 필요 없다.
# ---------------------------------------------------------------------------

_CLI_PLUGIN_GROUP = "agent_evaluator.cli_plugins"


def _load_cli_plugins(
    sub: argparse._SubParsersAction,  # type: ignore[type-arg]
) -> dict[str, Callable[[argparse.Namespace], int]]:
    """entry-points 그룹에 등록된 CLI 확장을 찾아 서브파서를 붙이고 핸들러를 모은다.

    각 엔트리 포인트는 ``register(sub) -> Callable[[Namespace], int]`` 시그니처의
    함수를 가리켜야 한다 — 서브파서를 등록한 뒤 그 명령의 핸들러를 반환한다
    (``agent_evaluator/cli/autopilot.py::register`` 참고). 플러그인 하나가
    깨져도(오래된 설치, 잘못된 엔트리 포인트 등) 나머지 CLI는 그대로
    동작해야 하므로 예외를 삼키고 경고만 출력한다.
    """
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {}
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover - importlib.metadata는 3.8+ 표준 라이브러리
        return handlers

    try:
        eps = entry_points(group=_CLI_PLUGIN_GROUP)
    except TypeError:
        # Python 3.8/3.9: entry_points()는 group= 키워드를 지원하지 않는다
        # (importlib.metadata의 group= 키워드 지원은 3.10부터). 이 폴백은 그
        # 버전대에서만 실제로 실행되고, 그때의 반환 타입은 dict-like라 최신
        # 스텁(SelectableGroups.get())과 시그니처가 다르다 — 버전별 스텁 불일치.
        eps = entry_points().get(_CLI_PLUGIN_GROUP, [])  # type: ignore[arg-type]

    for ep in eps:
        try:
            register_fn = ep.load()
            handler = register_fn(sub)
        except Exception as exc:
            print(f"Warning: failed to load CLI plugin {ep.name!r}: {exc}", file=sys.stderr)
            continue
        handlers[ep.name] = handler
    return handlers


# ---------------------------------------------------------------------------
# argparse entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="agent-eval",
        description=(
            f"{B}{C}Agent Evaluator CLI{R} — AI agent evaluation framework\n"
            "\n"
            "Setup, the FastAPI dashboard, live Phoenix/OTEL monitoring, CI/CD quality gating,\n"
            "root-cause diagnosis (RCA) and statistical A/B testing, golden-dataset and trend\n"
            "tools, project SLOs / reference frame / the closed improvement loop, team scope\n"
            "claims, and the real-time LiveGuardrail (OpenCode plugin + Claude Code CLI hooks)."
        ),
        formatter_class=ColoredHelpFormatter,
        epilog=(
            f"{B}Commands{R} {D}(grouped by what you're trying to do — most projects only ever "
            f"need the first two groups){R}\n"
            "\n"
            f"  {D}Setup{R}\n"
            f"  {Y}init{R}         Interactively configure OpenAI/Anthropic API keys\n"
            f"  {Y}check{R}        Show API key and configuration status\n"
            "\n"
            f"  {D}Measure & gate (the core loop — run this first){R}\n"
            f"  {Y}dashboard{R}    Run the FastAPI web dashboard for evaluation results\n"
            f"  {Y}gate{R}         CI/CD quality gating — pass/fail by threshold\n"
            f"  {Y}diagnose{R}     Gate root-cause diagnosis (RCA) — informational only\n"
            f"  {Y}abtest{R}       Statistical A/B comparison of 2+ result files\n"
            f"  {Y}trend{R}        Sequential evaluation trend analysis — TCR/accuracy regression\n"
            f"  {Y}monitor{R}      Start Arize Phoenix + OTLP span receiver (live monitoring)\n"
            "\n"
            f"  {D}SLOs & the closed improvement loop — all read/write .aoo/*.json{R}\n"
            f"  {Y}status{R}       One-screen summary of everything in this group "
            f"{D}(start here){R}\n"
            f"  {Y}target{R}       Set / show project SLOs (.aoo/targets.json)\n"
            f"  {Y}benchmark{R}    Set / show an external reference distribution\n"
            f"  {Y}experiment{R}   Register / list / score improvement hypotheses\n"
            f"  {Y}improve{R}      Closed loop: plan / start / verify / patch / apply-verify\n"
            f"  {Y}decisions{R}    Review / record human decisions on gate runs (deploy ledger)\n"
            f"               {D}(same ledger + logic as{R} autopilot decisions {D}below — but "
            f"that alias defaults the log path to .aoo/decisions.jsonl; this one needs it "
            f"typed){R}\n"
            f"  {Y}dataset{R}      Golden datasets: build / promote / health / review-candidates\n"
            f"  {Y}feedback{R}     Export A/B preference rows as a JSONL dataset\n"
            f"  {Y}claims{R}       Manage .aoo/claims.jsonl team scope claims\n"
            "\n"
            f"  {D}Team workflow (optional — a separate HITL layer on top of the above){R}\n"
            f"  {Y}autopilot{R}    Harness Autopilot — HITL approval queue on .aoo/ "
            "(tasks/team/phase/approvals/decisions/skills, + a local dashboard)\n"
            "\n"
            f"  {D}Real-time guardrail (blocks a risky tool call before it runs){R}\n"
            f"  {Y}opencode{R} · {Y}claude{R}  LiveGuardrail plugin / CLI hooks —\n"
            f"               install / upgrade / doctor / test-config / uninstall / violations\n"
            "\n"
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval init{R}\n"
            f"  {G}agent-eval check{R}\n"
            f"  {G}agent-eval dashboard ./results --port 8080 --watch --no-open{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --tcr 85 --accuracy 70{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --save-baseline{R}\n"
            f"  {G}agent-eval diagnose results/ci_run.json --baseline results/baseline.json{R}\n"
            f"  {G}agent-eval abtest results/v1.json results/v2.json --sequential{R}\n"
            f"  {G}agent-eval trend results/ --window 10 --fail-on-regression{R}\n"
            f"  {G}agent-eval dataset build --source results/ --max-cases 30{R}\n"
            f"  {G}agent-eval status{R}\n"
            f"  {G}agent-eval target set --gate A=0.85 --tcr 90{R}\n"
            f"  {G}agent-eval improve plan results/v3.json --baseline results/v2.json{R}\n"
            f"  {G}agent-eval monitor --check{R}\n"
            f"  {G}agent-eval opencode install --with-violation-search{R}\n"
            f"  {G}agent-eval claude install --with-violation-search{R}\n"
            f"  {G}agent-eval claims add src/ --developer auto{R}\n"
            f"  {G}agent-eval autopilot install --platform ac{R}\n"
            f"  {G}agent-eval autopilot dashboard{R}\n"
            f"  {G}agent-eval --version{R}\n"
            "\n"
            f"{B}More help:{R}\n"
            f"  {D}agent-eval <command> --help{R}"
        ),
    )

    sub = parser.add_subparsers(dest="command")

    sub.add_parser(
        "init",
        help="Interactive API key setup wizard",
        description=(
            "Interactively enter OpenAI and Anthropic API keys\n"
            "and save them to a .env file.\n"
            "\n"
            f"{B}Settings:{R}\n"
            f"  {C}OPENAI_API_KEY{R}              {D}(optional){R} @agent_eval(framework='openai') · LLMJudge · DeepEval · Ragas\n"
            f"  {C}ANTHROPIC_API_KEY{R}           {D}(optional){R} @agent_eval(framework='anthropic') · Claude evaluation\n"
            f"  {C}AGENT_EVALUATOR_OUTPUT_DIR{R}  Evaluation results directory {D}(default: ./results){R}\n"
            "\n"
            f"{B}Save location:{R} chosen interactively at runtime\n"
            f"  • Update detected existing .env {D}(if found){R}\n"
            f"  • Create .env in current directory\n"
            f"  • Global config {D}(~/.agent-evaluator/.env — used by all projects){R}\n"
            f"  • Don't save {D}(print export commands){R}\n"
            "\n"
            f"{B}Load priority:{R}\n"
            f"  system env > explicit path > CWD .env search > ~/.agent-evaluator/.env"
        ),
        formatter_class=ColoredHelpFormatter,
    )
    sub.add_parser(
        "check",
        help="Show current configuration status",
        description=(
            "Show API key and configuration status for the current environment.\n"
            "\n"
            f"{B}Output includes:{R}\n"
            f"  {Y}API key status{R}    {C}OPENAI_API_KEY{R}, {C}ANTHROPIC_API_KEY{R}\n"
            f"  {Y}Other settings{R}    {C}AGENT_EVALUATOR_OUTPUT_DIR{R}, {C}OPENAI_MODEL{R},\n"
            f"                   {C}ANTHROPIC_MODEL{R}, {C}LANGCHAIN_TRACING_V2{R},\n"
            f"                   {C}LANGCHAIN_PROJECT{R}\n"
            f"  {Y}Package status{R}    openai, anthropic, langchain, deepeval, ragas installed\n"
            f"  {Y}.env location{R}     path of loaded .env file\n"
            "\n"
            f"{D}API keys are shown as the first 8 characters only (rest masked).{R}"
        ),
        formatter_class=ColoredHelpFormatter,
    )
    # dashboard subcommand
    dash_p = sub.add_parser(
        "dashboard",
        help="Run the evaluation results web dashboard (default port 8765)",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Run the FastAPI web dashboard for visualizing evaluation results.\n"
            f"{D}Requires: pip install 'agent-evaluator[serve]'{R}\n"
            "\n"
            f"{B}URLs:{R}\n"
            f"  {C}http://localhost:8765/dashboard{R}  Dev dashboard (main, auto-opens browser)\n"
            f"  {C}http://localhost:8765{R}            Dashboard\n"
            f"  {C}http://localhost:8765/slides{R}     Slides view\n"
            f"  {C}http://localhost:8765/sdk-docs{R}   SDK docs\n"
            f"  {C}http://localhost:8765/api/docs{R}   Swagger UI\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dashboard{R}\n"
            f"  {G}agent-eval dashboard ./results --port 8080{R}\n"
            f"  {G}agent-eval dashboard ./results --watch{R}\n"
            f"  {G}agent-eval dashboard ./results --no-open{R}\n"
            f"  {G}agent-eval dashboard ./results --offline{R}\n"
        ),
    )
    dash_p.add_argument(
        "results_dir", nargs="?", default="./results",
        help="Evaluation results JSON directory (default: ./results)",
    )
    dash_p.add_argument("--host",  default="127.0.0.1", metavar="HOST",
                        help="Bind host (default: 127.0.0.1)")
    dash_p.add_argument("--port",  default=8765, type=int, metavar="PORT",
                        help="Port number (default: 8765)")
    dash_p.add_argument("--open",  action="store_true", default=True,
                        help="Auto-open browser after server starts (default)")
    dash_p.add_argument("--no-open", dest="open", action="store_false",
                        help="Disable auto-open browser")
    dash_p.add_argument("--watch", action="store_true",
                        help="Watch result files for changes and auto-refresh")
    dash_p.add_argument("--offline", action="store_true",
                        help="Cache CDN assets locally for offline use")
    dash_p.add_argument("--title", default="Agent Evaluator — Dev Dashboard",
                        metavar="TITLE",
                        help="Dashboard title (default: 'Agent Evaluator — Dev Dashboard')")
    dash_p.add_argument(
        "--auth-token", dest="auth_token", default=None, metavar="TOKEN",
        help="Require Bearer token (or AGENT_EVALUATOR_DASHBOARD_TOKEN env var) to access "
             "the dashboard. Default: no authentication (localhost-only assumption).",
    )

    # gate subcommand
    gate_p = sub.add_parser(
        "gate",
        help="CI/CD quality gating — pass/fail by threshold",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Read evaluation result JSON and determine pass/fail by threshold.\n"
            "Use as a quality gate in CI/CD pipelines (GitHub Actions, GitLab CI, etc.).\n"
            "\n"
            f"{B}Common thresholds{R} (see below for the full list):\n"
            f"  {Y}--tcr{R}               Task Completion Rate (%)\n"
            f"  {Y}--accuracy{R}          Accuracy (%)\n"
            f"  {Y}--p95-latency{R}       P95 latency upper bound (seconds)\n"
            f"  {Y}--hallucination{R}     Hallucination rate upper bound (%)\n"
            f"  {Y}--llm-judge{R}         LLM Judge overall score lower bound (0–5)\n"
            f"  {Y}--fail-on-regression{R} Allowed regression vs baseline (%)\n"
        ),
        epilog=(
            f"{B}Exit codes:{R}\n"
            f"  {G}0{R}   All criteria passed\n"
            f"  {RD}1{R}   Below threshold\n"
            f"  {RD}2{R}   Regression vs previous version (--fail-on-regression)\n"
            f"  {RD}3{R}   Golden set regression (--golden-set + --fail-on-golden-regression)\n"
            f"  {RD}4{R}   Case regression (--fail-on-case-regression) / HIGH review items "
            f"(--max-review-high) / uncovered requirement (--require-spec-coverage)\n"
            f"  {Y}75{R}  Verdict held for human review (--hold-on-undecided; would-be PASS, "
            f"borderline)\n"
            "\n"
            f"{RD}{B}⚠  exit 75 is NOT a failure{R} — it means \"ask a human,\" never \"the agent "
            f"regressed.\"\n"
            f"   A plain {C}if [ $? -ne 0 ]{R} CI check mis-reads it as a failure. Branch on it "
            f"explicitly:\n"
            f"     {G}agent-eval gate results/ci_run.json --tcr 85 --hold-on-undecided{R}\n"
            f"     {G}code=$?{R}\n"
            f"     {G}if [ \"$code\" -eq 75 ]; then echo \"HOLD: needs human review\" && exit 0; "
            f"fi{R}\n"
            f"     {G}if [ \"$code\" -ne 0 ]; then exit \"$code\"; fi  "
            f"{D}# real fail → propagate{R}\n"
            "\n"
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --tcr 85{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --tcr 85 --accuracy 70 --p95-latency 3.0{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --save-baseline{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --tcr 85 --fail-on-regression 10{R}\n"
            f"  {G}agent-eval gate results/ci_run.json --tcr 85 --junit-xml test-results.xml{R}\n"
            f"  {G}agent-eval gate results/v2.json --save-baseline --baseline-version v2-cot{R}\n"
            f"  {G}agent-eval gate results/v2.json --baseline-version v2-cot "
            f"--fail-on-regression 10{R}\n"
            f"  {G}agent-eval gate results/v2.json --golden-set data/golden_datasets/golden_1.json "
            f"--fail-on-golden-regression{R}\n"
        ),
    )
    gate_p.add_argument("result_file", help="Evaluation result JSON file path")
    gate_p.add_argument("--tcr", type=float, metavar="PCT", help="Minimum TCR (%%)")
    gate_p.add_argument("--accuracy", type=float, metavar="PCT", help="Minimum accuracy (%%)")
    gate_p.add_argument(
        "--p95-latency", type=float, metavar="SEC", dest="p95_latency",
        help="Maximum P95 latency (seconds)",
    )
    gate_p.add_argument(
        "--hallucination", type=float, metavar="PCT",
        help="Maximum hallucination rate (%%)",
    )
    gate_p.add_argument(
        "--llm-judge", type=float, metavar="SCORE", dest="llm_judge",
        help="Minimum LLM Judge overall score (0–5)",
    )
    gate_p.add_argument(
        "--max-cost-per-task", type=float, metavar="USD", dest="max_cost_per_task",
        help=(
            "Maximum average cost per task in USD (total_cost / task count) — "
            "a cost SLO gate."
        ),
    )
    gate_p.add_argument(
        "--fail-on-regression", type=float, metavar="PCT", dest="fail_on_regression",
        help="Allowed regression vs baseline (%%) — returns exit code 2 if exceeded",
    )
    gate_p.add_argument(
        "--baseline", metavar="PATH",
        help="Baseline file path (default: <result_dir>/baseline.json)",
    )
    gate_p.add_argument(
        "--baseline-version", metavar="TAG", dest="baseline_version",
        help=(
            "Use <result_dir>/baselines/<TAG>.json as the baseline instead of the single "
            "baseline.json — lets multiple prompt/agent versions keep independent baselines. "
            "Ignored if --baseline is also given."
        ),
    )
    gate_p.add_argument(
        "--save-baseline", action="store_true", dest="save_baseline",
        help="Save current results as baseline",
    )
    gate_p.add_argument(
        "--junit-xml", metavar="PATH", dest="junit_xml",
        help="JUnit XML output path (for CI system integration)",
    )
    gate_p.add_argument(
        "--min-gate-score", type=float, metavar="SCORE", dest="min_gate_score",
        help=(
            "Harness Gate A–G composite score lower bound (0.0–1.0). "
            "Fails if weighted group average falls below this value."
        ),
    )
    gate_p.add_argument(
        "--group-weights", metavar="WEIGHTS", dest="group_weights",
        help=(
            "Per-gate group weights (default: all 1.0). "
            "Format: 'A:2.0,B:1.5,E:3.0'. "
            "Used with --min-gate-score."
        ),
    )
    gate_p.add_argument(
        "--gate-thresholds", metavar="THRESHOLDS", dest="gate_thresholds",
        help=(
            "Per-gate minimum score thresholds (0.0–1.0). "
            "Format: 'A:0.8,D:0.9,E:0.95'. "
            "Gates not listed fall back to --min-gate-score."
        ),
    )
    gate_p.add_argument(
        "--required-gates", metavar="GATES", dest="required_gates",
        help=(
            "Comma-separated list of Gates to check. "
            "Format: 'A,D,E'. Default: all Gates with data."
        ),
    )
    gate_p.add_argument(
        "--fail-on-gate-warn", action="store_true", dest="fail_on_gate_warn",
        help="Treat Gate status 'warn' as failure.",
    )
    gate_p.add_argument(
        "--golden-set", metavar="PATH", dest="golden_set",
        help=(
            "Golden dataset JSON (from 'agent-eval dataset build' / dashboard "
            "approval, e.g. data/golden_datasets/golden_*.json). Checks whether "
            "each case's task_id (or question, as a fallback) is present in "
            "result_file's tasks and succeeded."
        ),
    )
    gate_p.add_argument(
        "--fail-on-golden-regression", action="store_true", dest="fail_on_golden_regression",
        help="Return exit code 3 if any --golden-set case is missing or failed.",
    )
    gate_p.add_argument(
        "--explain", action="store_true", dest="explain",
        help=(
            "On failure, print a short RCA summary — for each fail/warn Gate, the "
            "weakest measured score components and how to address them. Informational; "
            "does not change the exit code."
        ),
    )
    gate_p.add_argument(
        "--no-explain", action="store_false", dest="explain",
        help="Suppress the RCA summary even on failure (quiet CI).",
    )
    gate_p.set_defaults(explain=None)
    gate_p.add_argument(
        "--digest", action="store_true", dest="digest",
        help=(
            "Also print the audience-targeted briefs (PM one-liner / QA "
            "paragraph / engineer checklist) after the gate table."
        ),
    )
    gate_p.add_argument(
        "--baseline-result", metavar="PATH", dest="baseline_result",
        help=(
            "Full prior result JSON (with tasks[]) for case-level regression "
            "lineage and --notify context. Distinct from --baseline, which is a "
            "metrics/gate-score summary. If omitted, --baseline is reused when "
            "that file itself carries tasks[]."
        ),
    )
    gate_p.add_argument(
        "--fail-on-case-regression", action="store_true", dest="fail_on_case_regression",
        help=(
            "Return exit code 4 if any task passed in the baseline result but "
            "fails now (insights.failure_lineage.regressed). Needs --baseline-result."
        ),
    )
    gate_p.add_argument(
        "--max-review-high", type=int, metavar="N", dest="max_review_high",
        help=(
            "Return exit code 4 if the human-review queue has more than N "
            "HIGH-priority items (insights.review_queue.by_priority.high)."
        ),
    )
    gate_p.add_argument(
        "--requirements", metavar="PATH", dest="requirements",
        help=(
            "Plain-text requirement list ('REQ-ID: description' per line, '#' "
            "comments ignored). Feeds insights.spec_coverage — each golden case "
            "declares which requirements it tests via extra.covers."
        ),
    )
    gate_p.add_argument(
        "--require-spec-coverage", action="store_true", dest="require_spec_coverage",
        help=(
            "Return exit code 4 if any requirement in --requirements has no golden "
            "case declaring it in extra.covers. Needs --requirements."
        ),
    )
    gate_p.add_argument(
        "--notify", action="append", metavar="TARGET", dest="notify",
        help=(
            "Send the gate result (narrative + regressed cases + cohort winner) "
            "to a target: slack://<webhook-host/path>, webhook://<host/path>, or a "
            "raw http(s):// URL. 'slack://' / 'webhook://' with an empty body fall "
            "back to $SLACK_WEBHOOK / $ALERT_WEBHOOK_URL. Repeatable. Delivery "
            "failures are reported but never change the exit code."
        ),
    )
    gate_p.add_argument(
        "--hold-on-undecided", action="store_true", dest="hold_on_undecided",
        help=(
            "Turn a would-be PASS (exit 0) into exit 75 ('hold for human review') "
            "when insights.verdict.decision_ready is false — the binary pass-rate "
            "Wilson CI straddles the TCR target, or the verdict flips within +/-0.05 "
            "of the gate line. Opt-in; 75 is a project convention "
            "(BSD EX_TEMPFAIL), so a pipeline must handle it explicitly. Clear "
            "fails (1/2/3/4) are unaffected."
        ),
    )
    gate_p.add_argument(
        "--decision-log", metavar="PATH", dest="decision_log",
        help=(
            "Append this gate run (exit code, verdict, gate scores) to a deploy-"
            "decision ledger (append-only JSONL). Record the human's decision "
            "afterward with `agent-eval decisions record`. Does "
            "not change the exit code."
        ),
    )
    gate_p.add_argument(
        "--html-out", metavar="PATH", dest="html_out",
        help=(
            "Also write the full HTML report to PATH. Uses the "
            "same baseline as the gate. Does not change the exit code."
        ),
    )
    gate_p.add_argument(
        "--html-summary", action="store_true", dest="html_summary",
        help=(
            "Also print a short Markdown block to stdout — verdict + path-to-green "
            "+ the one next command — for a PR body."
        ),
    )
    gate_p.add_argument(
        "--locale", choices=["en", "ko"], default=None,
        help=(
            "Language of the --html-out report. Default: en. Has no effect without "
            "--html-out."
        ),
    )
    _gate_scope = gate_p.add_mutually_exclusive_group()
    _gate_scope.add_argument(
        "--provider", metavar="NAME",
        help=(
            "Resolve .aoo/targets.json against this model provider's override "
            "(agent-eval target set --provider NAME ...) instead of the base targets."
        ),
    )
    _gate_scope.add_argument(
        "--pipeline-template-id", metavar="ID", dest="pipeline_template_id",
        help=(
            "Resolve .aoo/targets.json against this pipeline template's override "
            "(agent-eval target set --pipeline-template-id ID ...) instead of the "
            "base targets."
        ),
    )

    # decisions subcommand (SPEC-043 REQ-3 — deploy-decision ledger)
    dec_p = sub.add_parser(
        "decisions",
        help="Review / record human decisions on gate runs (deploy-decision ledger)",
        formatter_class=ColoredHelpFormatter,
        description=(
            "The deploy-decision ledger written by `agent-eval gate --decision-log`. "
            "`list` shows gate runs and their recorded outcomes; `record` appends a "
            "human decision (accepted / held / overridden / rejected).\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval decisions list .aoo/decisions.jsonl{R}\n"
            f"  {G}agent-eval decisions list .aoo/decisions.jsonl --pending{R}\n"
            f"  {G}agent-eval decisions record .aoo/decisions.jsonl --outcome overridden "
            f"--by sungwoo --rationale \"borderline TCR, small eval set — shipping with a "
            f"nightly repeat check\"{R}\n"
        ),
    )
    dec_sub = dec_p.add_subparsers(dest="decisions_command", metavar="{list,record}")
    _dl = dec_sub.add_parser("list", help="List gate runs + outcomes",
                             formatter_class=ColoredHelpFormatter)
    _dl.add_argument("log", help="Path to the decision-log JSONL")
    _dl.add_argument("--pending", action="store_true",
                     help="Only gate runs with no recorded outcome yet")
    _dl.add_argument("--json", action="store_true", dest="as_json",
                     help="Emit the summary as JSON")
    _dr = dec_sub.add_parser("record", help="Append a human decision",
                             formatter_class=ColoredHelpFormatter)
    _dr.add_argument("log", help="Path to the decision-log JSONL")
    _dr.add_argument("--outcome", required=True,
                     choices=["accepted", "held", "overridden", "rejected"],
                     help="The decision made on the gate run")
    _dr.add_argument("--by", required=True, dest="decided_by", metavar="NAME",
                     help="Who made the decision")
    _dr.add_argument("--rationale", metavar="TEXT", help="Why (free text)")
    _dr.add_argument("--gate-run-id", metavar="ID", dest="gate_run_id",
                     help="Which gate run (default: the most recent pending one)")

    # diagnose subcommand (Phase 4 — RCA)
    diag_p = sub.add_parser(
        "diagnose",
        help="Gate root-cause diagnosis (RCA) — not a CI gate, informational only",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Automates the 3-stage RCA procedure (detect -> attribute -> cross-reference) "
            "behind a Gate score regression. Reports candidate causes and evidence only — "
            "it never asserts a verdict (HOTL principle).\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval diagnose results/ci_run.json{R}\n"
            f"  {G}agent-eval diagnose results/ci_run.json --baseline results/baseline.json{R}\n"
            f"  {G}agent-eval diagnose results/ci_run.json --baseline results/baseline.json "
            f"--violation-db results/violations.db{R}\n"
        ),
    )
    diag_p.add_argument("result_file", help="Evaluation result JSON file path")
    diag_p.add_argument(
        "--baseline", metavar="PATH",
        help="Baseline result JSON — enables regression-based detection. "
             "Without it, falls back to detecting Gates whose current status is fail/warn.",
    )
    diag_p.add_argument(
        "--regression-threshold", type=float, default=10.0, metavar="PCT", dest="regression_threshold",
        help="Allowed regression vs baseline (%%), same definition as 'agent-eval gate "
             "--fail-on-regression'. Default: 10.",
    )
    diag_p.add_argument(
        "--violation-db", metavar="PATH", dest="violation_db",
        help="SQLite DB path (from storage_backend='sqlite') for stage-3 cross-referencing "
             "via search_violations(). Skipped if omitted or missing.",
    )
    diag_p.add_argument(
        "--json", action="store_true",
        help="Print the raw diagnosis result as JSON instead of the formatted report.",
    )
    diag_p.add_argument(
        "--show-diff", action="store_true", dest="show_diff",
        help="With --baseline: also resolve the actual git commit range between the two "
             "reports' lineage.git_commit (via plain 'git diff --stat'/'git log' — no 'gh' "
             "CLI needed) and show which files/commits changed. Requires both reports to "
             "carry lineage.git_commit and this to be a git repo containing those commits. "
             "Silently omitted if unavailable.",
    )
    diag_p.add_argument(
        "--repo-path", metavar="PATH", dest="repo_path", default=".",
        help="Git repository path to resolve --show-diff against. Default: current directory.",
    )

    # dataset subcommand
    ds_p = sub.add_parser(
        "dataset",
        help="Golden dataset management (build — auto-extract from results)",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Manage golden datasets.\n"
            "Auto-extract high-quality cases from production results for regression testing.\n"
            f"{D}For Phoenix upload use 'agent-eval monitor --sync-datasets'.{R}\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dataset build{R}\n"
            f"  {G}agent-eval dataset build --source results/ --strategy failure_cases edge_cases{R}\n"
            f"  {G}agent-eval dataset build --max-cases 30 --output data/golden_datasets/{R}\n"
        ),
    )
    ds_sub = ds_p.add_subparsers(dest="dataset_command")

    build_p = ds_sub.add_parser(
        "build",
        help="Auto-extract golden dataset candidates from result files",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Auto-extract golden dataset candidates from production evaluation result JSON files.\n"
            "\n"
            f"{B}Extraction strategies (--strategy){R}\n"
            f"  {Y}failure_cases{R}  Failed tasks → regression test material {D}(default){R}\n"
            f"  {Y}edge_cases{R}     Outliers (abnormal length, special chars, etc.) {D}(default){R}\n"
            f"  {Y}high_value{R}     Cases with high positive feedback\n"
            f"  {Y}coverage_gap{R}   Types not yet covered by existing golden set\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dataset build{R}\n"
            f"  {G}agent-eval dataset build --source results/ --strategy failure_cases high_value{R}\n"
            f"  {G}agent-eval dataset build --max-cases 30 --output data/golden_datasets/{R}\n"
            f"  {G}agent-eval dataset build --no-review --name my_golden.json{R}\n"
        ),
    )
    build_p.add_argument(
        "--source", default="./results", metavar="DIR",
        help="Results JSON directory (default: ./results)",
    )
    build_p.add_argument(
        "--output", default=None, metavar="DIR",
        help="Golden set output directory (default: <source>/golden_datasets/)",
    )
    build_p.add_argument(
        "--strategy", nargs="+",
        default=["failure_cases", "edge_cases"],
        metavar="STRATEGY",
        help="Extraction strategy — multiple values allowed (default: failure_cases edge_cases)",
    )
    build_p.add_argument(
        "--max-cases", type=int, default=50, dest="max_cases", metavar="N",
        help="Maximum number of cases to extract (default: 50)",
    )
    build_p.add_argument(
        "--no-review", action="store_true", dest="no_review",
        help="Save immediately without human review (default: includes review-needed flag)",
    )
    build_p.add_argument(
        "--name", default=None, metavar="FILENAME",
        help="Output filename (default: candidates_YYYYMMDD_HHMMSS.json)",
    )

    promote_p = ds_sub.add_parser(
        "promote",
        help="Promote a result file's human-review queue into golden regression cases",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Turn the tasks in a result file's insights.review_queue —\n"
            "the ones whose automated verdict is least trustworthy (judge/heuristic\n"
            "disagreement, suspicious labels, regressed failures, borderline scores) —\n"
            "into golden dataset cases, closing the failure -> regression-test loop.\n"
            "Every promoted case is flagged needs_human_review.\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dataset promote results/v3.json{R}\n"
            f"  {G}agent-eval dataset promote results/v3.json --baseline results/v2.json "
            f"--min-priority high{R}\n"
            f"  {G}agent-eval dataset promote results/v3.json --out data/golden_datasets/ "
            f"--name review_v3.json --tag v3-review{R}\n"
        ),
    )
    promote_p.add_argument(
        "result_file", metavar="RESULT_FILE",
        help="Evaluation result JSON file to pull the review queue from",
    )
    promote_p.add_argument(
        "--baseline", default=None, metavar="FILE",
        help="Baseline result JSON — enables 'regressed failure' review items",
    )
    promote_p.add_argument(
        "--min-priority", default="medium", choices=["high", "medium", "low"],
        dest="min_priority",
        help="Only promote review items at this priority or higher (default: medium)",
    )
    promote_p.add_argument(
        "--out", default=None, metavar="DIR",
        help="Golden dataset output directory (default: <result dir>/golden_datasets/)",
    )
    promote_p.add_argument(
        "--name", default=None, metavar="FILENAME",
        help="Output filename (default: golden_<version>_YYYYMMDD_HHMMSS.json)",
    )
    promote_p.add_argument(
        "--tag", default="review", metavar="TAG", dest="promote_version",
        help="Version tag stored in the golden dataset (default: review)",
    )

    health_p = ds_sub.add_parser(
        "health",
        help="Assess a golden set against a run — failure-mode coverage, stale cases",
        formatter_class=ColoredHelpFormatter,
        description=(
            "Check whether a golden set still earns its keep against a recent run:\n"
            "which current failure modes NO golden case exercises (the blind spot),\n"
            "which cases are stale / trivial, and which are near-duplicates.\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dataset health data/golden_datasets/golden_1.json "
            f"--against results/v3.json{R}\n"
            f"  {G}agent-eval dataset health golden.json --against v3.json "
            f"--history results/ --json{R}\n"
        ),
    )
    health_p.add_argument("golden_file", metavar="GOLDEN_FILE",
                          help="Golden dataset JSON (list / {items} / {cases})")
    health_p.add_argument("--against", required=True, metavar="RESULT_FILE",
                          help="Evaluation result JSON to assess coverage against")
    health_p.add_argument("--history", default=None, metavar="DIR",
                          help="Sibling-results dir — adds a passed_streak per stale case")
    health_p.add_argument("--json", action="store_true", dest="as_json")

    rc_p = ds_sub.add_parser(
        "review-candidates",
        help="Review the auto-collected production golden-set candidate queue",
        formatter_class=ColoredHelpFormatter,
        description=(
            "StreamingEvaluator(golden_candidate_sink=…) appends production failures /\n"
            "low-confidence answers / anomaly-flagged tasks to a JSON Lines queue.\n"
            "This lists the pending ones and records a human decision on each:\n"
            "  --accept ID   merge the candidate into a golden set (labels stay yours)\n"
            "  --reject ID   drop it\n"
            "  --defer  ID   leave it pending, mark it seen\n"
            "With no --accept/--reject/--defer it just lists the pending queue.\n"
        ),
        epilog=(
            f"{B}Examples:{R}\n"
            f"  {G}agent-eval dataset review-candidates results/golden_candidates.jsonl{R}\n"
            f"  {G}agent-eval dataset review-candidates q.jsonl --accept a1b2c3 "
            f"--to data/golden_datasets/prod.json --by alice{R}\n"
            f"  {G}agent-eval dataset review-candidates q.jsonl --reject a1b2c3{R}\n"
        ),
    )
    rc_p.add_argument("candidates_file", metavar="CANDIDATES_JSONL",
                      help="The golden_candidates.jsonl queue")
    rc_p.add_argument("--accept", default=None, metavar="ID",
                      help="Candidate id to accept into a golden set")
    rc_p.add_argument("--reject", default=None, metavar="ID",
                      help="Candidate id to reject")
    rc_p.add_argument("--defer", default=None, metavar="ID",
                      help="Candidate id to mark seen but keep pending")
    rc_p.add_argument("--to", default=None, metavar="GOLDEN_FILE", dest="accept_to",
                      help="Golden set file to merge an --accept'd candidate into")
    rc_p.add_argument("--by", default=None, metavar="NAME", dest="reviewed_by",
                      help="Who reviewed (recorded in the queue)")
    rc_p.add_argument("--json", action="store_true", dest="as_json")

    # monitor subcommand
    build_monitor_subparser(sub)

    # opencode subcommand
    build_opencode_subparser(sub)

    # claude subcommand
    build_claude_subparser(sub)

    # trend subcommand
    build_trend_subparser(sub)

    # claims subcommand
    build_claims_subparser(sub)

    # experiment subcommand (SPEC-041 P27)
    build_experiment_subparser(sub)

    # target subcommand (SPEC-041 P43)
    build_target_subparser(sub)

    # improve subcommand (SPEC-041 P49)
    build_improve_subparser(sub)

    # benchmark subcommand (SPEC-041 P53)
    build_benchmark_subparser(sub)

    # feedback subcommand (SPEC-043 REQ-6b)
    build_feedback_subparser(sub)

    # abtest subcommand
    build_abtest_subparser(sub)

    # status subcommand — one-screen .aoo/ state summary
    build_status_subparser(sub)

    # 플러그인 CLI 확장 (Harness Autopilot 등) — entry-points로 검색·등록
    plugin_handlers = _load_cli_plugins(sub)

    parser.add_argument(
        "--version", action="store_true",
        help="Show package version",
    )

    args = parser.parse_args()

    if args.version:
        sys.exit(cmd_version(args))

    handlers = {
        "init":      cmd_init,
        "check":     cmd_check,
        "dashboard": cmd_dashboard,
        "monitor":   cmd_monitor,
        "opencode":  cmd_opencode,
        "claude":    cmd_claude,
        "gate":      cmd_gate,
        "decisions": cmd_decisions,
        "diagnose":  cmd_diagnose,
        "dataset":   cmd_dataset,
        "trend":     cmd_trend,
        "claims":    cmd_claims,
        "experiment": cmd_experiment,
        "target":    cmd_target,
        "improve":   cmd_improve,
        "benchmark": cmd_benchmark,
        "feedback":  cmd_feedback,
        "abtest":    cmd_abtest,
        "status":    cmd_status,
        **plugin_handlers,
    }

    if args.command is None:
        _print_welcome()
        sys.exit(0)

    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    sys.exit(handler(args))


if __name__ == "__main__":
    main()
