from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Repository root: CodeApex/.env
PROJECT_ROOT = Path(__file__).resolve().parents[4]
# Tests set ARGUS_SKIP_DOTENV (tests/conftest.py) so a developer's real .env, with its
# model tiers and API keys, never leaks into test runs; CI has no .env either.
if not os.getenv("ARGUS_SKIP_DOTENV"):
    load_dotenv(PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    artifact_dir: Path = Path(os.getenv("ARGUS_ARTIFACT_DIR", "artifacts"))
    api_token: str = os.getenv("ARGUS_API_TOKEN", "")
    allowed_domains: tuple[str, ...] = tuple(
        domain.strip().lower()
        for domain in os.getenv(
            "ARGUS_ALLOWED_DOMAINS", "localhost,127.0.0.1"
        ).split(",")
        if domain.strip()
    )
    browser: str = os.getenv("ARGUS_BROWSER", "chromium")
    obscura_cdp_url: str = os.getenv("ARGUS_OBSCURA_CDP_URL", "http://127.0.0.1:9222")
    # Live-run budget: keeps a demo run to a few minutes instead of hundreds of cases.
    playbook_max_cases: int = int(os.getenv("ARGUS_PLAYBOOK_MAX_CASES", "100"))
    playbook_max_targets_per_check: int = int(os.getenv("ARGUS_PLAYBOOK_MAX_TARGETS_PER_CHECK", "2"))
    test_concurrency: int = max(1, int(os.getenv("ARGUS_TEST_CONCURRENCY", "4")))
    # Delay before each step of the case shown in the live view, so humans can follow it.
    demo_step_delay_ms: int = int(os.getenv("ARGUS_DEMO_STEP_DELAY_MS", "350"))
    # C-08 DOM replay: record each case with rrweb for the live view and post-run replay.
    replay_enabled: bool = os.getenv("ARGUS_REPLAY_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
    # Ease a real mouse along a curved path to each pointer target, so the live mirror and
    # replays show the cursor travelling. 0 keeps the old timing (for CI and benchmarks).
    #: Longest wait for a page to settle (no animations, nothing busy, DOM quiet) after
    #: each agent action. A page that never settles costs at most this per step.
    settle_timeout_ms: int = int(os.getenv("ARGUS_SETTLE_TIMEOUT_MS", "2000"))
    # Performance rules (Bug-10): an API answer or an empty page slower than this is reported,
    # and so is the same GET sent at least this many times for one user action.
    slow_response_ms: int = max(1, int(os.getenv("ARGUS_SLOW_RESPONSE_MS", "3000")))
    redundant_requests: int = max(2, int(os.getenv("ARGUS_REDUNDANT_REQUESTS", "3")))
    cursor_glide: bool = os.getenv("ARGUS_CURSOR_GLIDE", "1").strip().lower() not in {"0", "false", "no", "off"}
    replay_max_mb: float = max(0.1, float(os.getenv("ARGUS_REPLAY_MAX_MB", "5")))
    # B-09 flake filter (opt-in): re-run each journey this many times with fresh data
    # before exporting it; any failure quarantines the test and the flake rate is
    # written to metrics.json. Use 20 to report the dossier's flake rate over 20 runs.
    flake_filter_enabled: bool = os.getenv("ARGUS_FLAKE_FILTER", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    flake_attempts: int = max(1, int(os.getenv("ARGUS_FLAKE_ATTEMPTS", "3")))
    # Output tokens per Red Team review. Reasoning models spend part of this thinking before
    # they answer, so it is set well above the ~200 tokens the JSON verdict itself needs.
    # Still capped by ARGUS_MODEL_MAX_TOKENS_PER_CALL.
    red_team_max_tokens: int = max(200, int(os.getenv("ARGUS_RED_TEAM_MAX_TOKENS", "2000")))
    # D-07 safety guard. Destructive controls (delete / pay / send) are blocked unless
    # this is on, and a per-host cap keeps a run from hammering the target.
    allow_destructive: bool = os.getenv("ARGUS_ALLOW_DESTRUCTIVE", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    # Accept self-signed certificates, for https builds of an app on your own machine.
    ignore_https_errors: bool = os.getenv("ARGUS_IGNORE_HTTPS_ERRORS", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    guard_max_actions_per_minute: int = max(1, int(os.getenv("ARGUS_GUARD_MAX_ACTIONS_PER_MINUTE", "600")))


settings = Settings()
