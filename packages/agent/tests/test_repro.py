from __future__ import annotations

import importlib.metadata
import importlib.util
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from argus import cli
from argus.reporter import repro
from argus.reporter.repro import VerifyResult, VerifyStatus, find_repro, verify_repro
from typer.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parents[3]
GOLDEN_SUITE = Path(__file__).parent / "golden" / "playwright_export"
URL = "http://127.0.0.1:3101"


def _make_project(root: Path, bug_id: str = "SH-03", *, with_deps: bool = True) -> Path:
    """Create the minimal exported-suite layout and return the repro file."""
    repro_file = root / "tests" / "repro" / f"{bug_id}.spec.ts"
    repro_file.parent.mkdir(parents=True)
    repro_file.write_text("// repro\n", encoding="utf-8")
    if with_deps:
        (root / "node_modules" / "@playwright" / "test").mkdir(parents=True)
    return repro_file


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def ready(monkeypatch):
    """Pretend Node exists and the target is reachable, so only the run is under test."""
    monkeypatch.setattr(repro, "_find_npx", lambda: "npx")
    monkeypatch.setattr(repro, "_find_npm", lambda: "npm")
    monkeypatch.setattr(repro, "_target_reachable", lambda url: None)


# --- find_repro ---------------------------------------------------------------


def test_find_repro_uses_explicit_project_dir(tmp_path: Path):
    repro_file = _make_project(tmp_path)
    assert find_repro("SH-03", project_dir=tmp_path) == repro_file


def test_find_repro_uses_explicit_run_dir(tmp_path: Path):
    repro_file = _make_project(tmp_path)
    assert find_repro("SH-03", run_dir=tmp_path) == repro_file


def test_find_repro_missing_file_raises(tmp_path: Path):
    _make_project(tmp_path)
    with pytest.raises(FileNotFoundError):
        find_repro("SH-99", project_dir=tmp_path)


def test_find_repro_maps_unsafe_ids_like_the_exporter(tmp_path: Path):
    repro_file = _make_project(tmp_path, "SH-03")
    assert find_repro("SH/03", project_dir=tmp_path) == repro_file


def test_find_repro_searches_all_runs(tmp_path: Path):
    repro_file = _make_project(tmp_path / "run-a")
    assert find_repro("SH-03", runs_root=tmp_path) == repro_file


def test_find_repro_nothing_found_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        find_repro("SH-03", runs_root=tmp_path)


def test_find_repro_ambiguous_runs_raise_and_name_them(tmp_path: Path):
    _make_project(tmp_path / "run-a")
    _make_project(tmp_path / "run-b")
    with pytest.raises(ValueError, match="run-a.*run-b"):
        find_repro("SH-03", runs_root=tmp_path)


# --- verify_repro: checks before the run -------------------------------------


@pytest.mark.parametrize("bug_id", ["", "   "])
def test_empty_bug_id_is_an_error(bug_id: str):
    result = verify_repro(bug_id, URL)
    assert result.status is VerifyStatus.ERROR
    assert "bug_id" in (result.error or "")


@pytest.mark.parametrize("url", ["", "localhost:3101", "ftp://example.test"])
def test_non_http_url_is_an_error(url: str, tmp_path: Path):
    _make_project(tmp_path)
    result = verify_repro("SH-03", url, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert "http" in (result.error or "")


def test_missing_repro_is_an_error(tmp_path: Path):
    result = verify_repro("SH-03", URL, runs_root=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert result.repro_path is None


def test_missing_node_is_an_error(tmp_path: Path, monkeypatch):
    _make_project(tmp_path)
    monkeypatch.setattr(repro, "_find_npx", lambda: None)
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert "npx" in (result.error or "")


def test_missing_dependencies_without_install_flag_is_an_error(tmp_path: Path, ready):
    _make_project(tmp_path, with_deps=False)
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert "npm install" in (result.error or "")


def test_install_flag_runs_npm_install_then_the_repro(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path, with_deps=False)
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _completed(0)

    monkeypatch.setattr(repro.subprocess, "run", fake_run)
    result = verify_repro("SH-03", URL, project_dir=tmp_path, install_deps=True)
    assert result.status is VerifyStatus.PASS
    assert calls[0][:2] == ["npm", "install"]
    assert calls[1][:3] == ["npx", "playwright", "test"]


def test_failed_install_is_an_error(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path, with_deps=False)
    monkeypatch.setattr(repro.subprocess, "run", lambda *a, **k: _completed(1, stderr="boom"))
    result = verify_repro("SH-03", URL, project_dir=tmp_path, install_deps=True)
    assert result.status is VerifyStatus.ERROR
    assert "npm install failed" in (result.error or "")


def test_unreachable_target_is_an_error_not_a_fail(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path)
    monkeypatch.setattr(repro, "_target_reachable", lambda url: f"Target {url} is unreachable")
    monkeypatch.setattr(
        repro.subprocess, "run", lambda *a, **k: pytest.fail("must not run Playwright")
    )
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert "unreachable" in (result.error or "")


# --- verify_repro: classifying the run ---------------------------------------


def test_exit_zero_is_pass_and_passes_the_right_arguments(tmp_path: Path, ready, monkeypatch):
    repro_file = _make_project(tmp_path)
    seen: dict = {}

    def fake_run(command, **kwargs):
        seen.update(command=command, **kwargs)
        return _completed(0, stdout="1 passed")

    monkeypatch.setattr(repro.subprocess, "run", fake_run)
    result = verify_repro("SH-03", URL, project_dir=tmp_path, timeout_s=33)
    assert result.status is VerifyStatus.PASS
    assert result.exit_code == 0
    assert result.repro_path == repro_file
    assert seen["command"] == [
        "npx", "playwright", "test", "tests/repro/SH-03.spec.ts", "--reporter=line",
    ]
    assert seen["cwd"] == tmp_path
    assert seen["env"]["BASE_URL"] == URL
    assert seen["timeout"] == 33
    assert not seen.get("shell")


def test_failed_test_summary_is_fail(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path)
    monkeypatch.setattr(
        repro.subprocess, "run", lambda *a, **k: _completed(1, stdout="Error: expect\n  1 failed\n")
    )
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.FAIL
    assert result.exit_code == 1
    assert "1 failed" in result.output_tail


@pytest.mark.parametrize(
    "stdout",
    [
        "browserType.launch: Executable doesn't exist\n  1 failed\n",
        "page.goto: net::ERR_CONNECTION_REFUSED\n  1 failed\n",
    ],
)
def test_environment_failures_are_errors_not_fails(tmp_path: Path, ready, monkeypatch, stdout: str):
    _make_project(tmp_path)
    monkeypatch.setattr(repro.subprocess, "run", lambda *a, **k: _completed(1, stdout=stdout))
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert result.output_tail


def test_nonzero_exit_without_failed_summary_is_an_error(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path)
    monkeypatch.setattr(
        repro.subprocess, "run", lambda *a, **k: _completed(1, stderr="config syntax error")
    )
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert result.status is VerifyStatus.ERROR
    assert "without a failed-test summary" in (result.error or "")


def test_timeout_is_an_error(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path)

    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(repro.subprocess, "run", fake_run)
    result = verify_repro("SH-03", URL, project_dir=tmp_path, timeout_s=1)
    assert result.status is VerifyStatus.ERROR
    assert "timed out" in (result.error or "")


def test_output_tail_keeps_only_the_last_lines(tmp_path: Path, ready, monkeypatch):
    _make_project(tmp_path)
    noisy = "\n".join(f"line {i}" for i in range(200)) + "\n  1 failed\n"
    monkeypatch.setattr(repro.subprocess, "run", lambda *a, **k: _completed(1, stdout=noisy))
    result = verify_repro("SH-03", URL, project_dir=tmp_path)
    assert len(result.output_tail.splitlines()) <= 40
    assert "1 failed" in result.output_tail
    assert "line 0" not in result.output_tail


# --- CLI ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "exit_code", "text"),
    [
        (VerifyStatus.PASS, 0, "PASS"),
        (VerifyStatus.FAIL, 1, "FAIL"),
        (VerifyStatus.ERROR, 2, "ERROR"),
    ],
)
def test_cli_verify_maps_status_to_exit_code(monkeypatch, tmp_path: Path, status, exit_code, text):
    monkeypatch.setattr(
        repro,
        "verify_repro",
        lambda bug_id, url, **kwargs: VerifyResult(
            bug_id=bug_id, status=status, base_url=url, output_tail="tail ╔═╗", error="why"
        ),
    )
    result = CliRunner().invoke(
        cli.app, ["verify", "SH-03", "--url", URL, "--output", str(tmp_path)]
    )
    assert result.exit_code == exit_code
    assert text in result.output


def test_cli_verify_resolves_run_id_under_output(monkeypatch, tmp_path: Path):
    seen: dict = {}

    def fake_verify(bug_id, url, **kwargs):
        seen.update(kwargs)
        return VerifyResult(bug_id=bug_id, status=VerifyStatus.PASS, base_url=url)

    monkeypatch.setattr(repro, "verify_repro", fake_verify)
    result = CliRunner().invoke(
        cli.app,
        ["verify", "SH-03", "--url", URL, "--output", str(tmp_path), "--run-id", "run-1",
         "--timeout", "9", "--install"],
    )
    assert result.exit_code == 0
    assert seen["run_dir"] == tmp_path / "runs" / "run-1"
    assert seen["runs_root"] == tmp_path / "runs"
    assert seen["timeout_s"] == 9
    assert seen["install_deps"] is True


def test_cli_verify_rejects_unsafe_run_id(tmp_path: Path):
    result = CliRunner().invoke(
        cli.app, ["verify", "SH-03", "--url", URL, "--output", str(tmp_path), "--run-id", ".."]
    )
    assert result.exit_code == 2


def test_cli_verify_requires_url():
    assert CliRunner().invoke(cli.app, ["verify", "SH-03"]).exit_code == 2


# --- Integration: red on the buggy app, green on the clean app ----------------


def test_verify_fails_on_buggy_app_and_passes_on_clean_app(tmp_path: Path, monkeypatch):
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not shutil.which("npx.cmd") and not shutil.which("npx") or not npm:
        pytest.skip("Node.js npm/npx is not installed in this environment")

    suite = tmp_path / "suite"
    shutil.copytree(GOLDEN_SUITE, suite)
    # Match the browsers installed for the Python Playwright instead of the template's ^range.
    version = importlib.metadata.version("playwright")
    install = subprocess.run(
        [npm, "install", "--no-audit", "--no-fund", "--save-exact", f"@playwright/test@{version}"],
        cwd=suite, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if install.returncode != 0:
        pytest.skip(f"@playwright/test {version} is not installable here: {install.stderr[-200:]}")

    loader = importlib.util.spec_from_file_location(
        "demo_shop_c05", REPO_ROOT / "apps" / "demo-shop" / "app.py"
    )
    assert loader is not None and loader.loader is not None
    demo_shop = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(demo_shop)

    server = ThreadingHTTPServer(("127.0.0.1", 0), demo_shop.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        demo_shop.BUGS = demo_shop.BugRegistry("SH-03")
        demo_shop.reset_state()
        buggy = verify_repro("SH-03", url, project_dir=suite, timeout_s=120)
        if buggy.status is VerifyStatus.ERROR and "Executable doesn't exist" in buggy.output_tail:
            pytest.skip("Playwright browsers are not installed for this @playwright/test version")
        assert buggy.status is VerifyStatus.FAIL, buggy.output_tail

        demo_shop.BUGS = demo_shop.BugRegistry("none")
        demo_shop.reset_state()
        clean = verify_repro("SH-03", url, project_dir=suite, timeout_s=120)
        assert clean.status is VerifyStatus.PASS, clean.output_tail
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
