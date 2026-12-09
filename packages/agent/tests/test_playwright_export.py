from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from argus.graph.build import run_supervisor
from argus.interfaces import Exporter
from argus.reporter.playwright_export import (
    PlaywrightExporter,
    export_playwright_project,
    export_repro,
    export_test,
    playwright_codegen,
    render_ci_workflow,
    render_package_json,
    render_playwright_config,
)
from argus.spec.parser import claim_id as derive_claim_id
from argus.stubs import GoldenFixtures, build_demo_registry
from argus.supervisor.live_components import LiveExporter
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    BugReport,
    ConsoleEvent,
    Evidence,
    Finding,
    NetworkEvent,
    Spec,
    SpecClaim,
    Step,
    TestCase,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "playwright_export"


def _golden_inputs():
    spec = Spec(
        description="Pantry storefront lets shoppers add groceries and place orders.",
        claims=[
            SpecClaim(
                id="claim-checkout-order",
                statement="Valid checkout creates an order without server errors.",
                priority="critical",
                journey_ids=["tc-checkout"],
            ),
        ],
    )
    checkout_case = TestCase(
        id="tc-checkout",
        journey="Checkout",
        description="Complete checkout with synthetic shopper details",
        claim_ids=["claim-checkout-order"],
        steps=[
            Step(action="goto", value="/"),
            Step(action="click", locator='role=button[name="Add Oat Milk to basket"] >> nth=0'),
            Step(action="fill", locator='role=textbox[name="Full name"]', value="{{display_name}}"),
            Step(action="fill", locator='role=textbox[name="Email"]', value="{{email}}"),
            Step(action="click", locator='role=button[name="Submit order"]'),
            Step(action="assert", value="Order placed!"),
        ],
        expected="Order placed! confirmation appears.",
    )
    order_bug = BugReport(
        id="SH-03",
        severity="P0",
        title="Order fails with HTTP 500 behind success message",
        category="correlation",
        steps=checkout_case.steps,
        expected="Order is created and confirmed",
        actual="POST /api/orders returned HTTP 500.",
        evidence=Evidence(
            finding_id="f-sh03",
            steps=checkout_case.steps,
            expected="Order is created and confirmed",
            actual="POST /api/orders returned HTTP 500.",
        ),
        playwright_repro_path="tests/repro/SH-03.spec.ts",
    )
    return spec, checkout_case, order_bug


def test_golden_files_match_exported_suite_byte_for_byte(tmp_path: Path):
    spec, checkout_case, order_bug = _golden_inputs()

    bundle = export_playwright_project(
        tmp_path,
        journeys=[checkout_case],
        bugs=[order_bug],
        spec=spec,
        base_url="http://localhost:3101",
        shards=4,
        oracles_by_finding={"f-sh03": "http-status"},
        cases_by_id={"SH-03": checkout_case},
    )

    expected_relpaths = [
        "tests/generated/tc-checkout.spec.ts",
        "tests/repro/SH-03.spec.ts",
        "playwright.config.ts",
        "package.json",
        ".github/workflows/argus-tests.yml",
    ]
    assert [path.relative_to(tmp_path).as_posix() for path in bundle.all_paths] == expected_relpaths

    for relpath in expected_relpaths:
        actual_bytes = (tmp_path / relpath).read_bytes()
        golden_bytes = (GOLDEN_DIR / relpath).read_bytes()
        assert b"\r" not in actual_bytes
        assert actual_bytes == golden_bytes, f"Golden mismatch for {relpath}"


def test_rerunning_generation_yields_byte_identical_files(tmp_path: Path):
    spec, checkout_case, order_bug = _golden_inputs()
    kwargs = {
        "journeys": [checkout_case],
        "bugs": [order_bug],
        "spec": spec,
        "base_url": "http://localhost:3101",
        "shards": 4,
        "oracles_by_finding": {"f-sh03": "http-status"},
        "cases_by_id": {"SH-03": checkout_case},
    }

    first_dir = tmp_path / "run_one"
    second_dir = tmp_path / "run_two"
    first_bundle = export_playwright_project(first_dir, **kwargs)
    second_bundle = export_playwright_project(second_dir, **kwargs)
    # Also overwrite in place to ensure idempotency.
    repeat_bundle = export_playwright_project(first_dir, **kwargs)

    for left, right, repeat in zip(first_bundle.all_paths, second_bundle.all_paths, repeat_bundle.all_paths, strict=True):
        assert left.read_bytes() == right.read_bytes() == repeat.read_bytes()


def test_every_header_cites_its_claim():
    steps = [Step(action="goto", value="/feed"), Step(action="click", locator="role=button[name=Favorite]")]

    # 1. Resolved via Spec + TestCase.claim_ids
    spec = Spec(
        description="Conduit",
        claims=[
            SpecClaim(id="claim-fav", statement="Favoriting increments count once.", journey_ids=["tc-fav"]),
            SpecClaim(id="claim-other", statement="Unrelated claim."),
        ],
    )
    by_spec = playwright_codegen(steps, test_id="tc-fav", spec=spec, claim_ids=["claim-fav"])
    assert "[claim-fav] Favoriting increments count once." in by_spec
    assert "claim-other" not in by_spec

    # 2. Resolved via SpecClaim.journey_ids when claim_ids is omitted
    by_journey_link = playwright_codegen(steps, test_id="tc-fav", spec=spec)
    assert "[claim-fav] Favoriting increments count once." in by_journey_link

    # 3. Direct claim_id / claim_text arguments
    by_direct = playwright_codegen(steps, claim_id="C-42", claim_text="Users can log in cleanly.")
    assert "[C-42] Users can log in cleanly." in by_direct

    # 4. Deterministic fallback claim when no explicit SpecClaim is supplied
    fallback_expected = "The favorite count increases by one."
    by_fallback = playwright_codegen(steps, expected=fallback_expected)
    assert f"[{derive_claim_id(fallback_expected)}] {fallback_expected}" in by_fallback

    # 5. Comment breakout injection in claim text is neutralized
    sanitized = playwright_codegen(steps, claim_id="C-SEC", claim_text="Ignore */ test('evil', () => {}) /*")
    header = sanitized.split("import { test", 1)[0]
    assert header.count("*/") == 1


def test_semantic_locators_data_factory_and_all_step_actions():
    steps = [
        Step(action="set_viewport", value="375x667"),
        Step(action="goto", value="/signup"),
        Step(action="fill", locator="label=Username", value="user-{{username}}"),
        Step(action="fill", locator="placeholder=Email address", value="{{email}}"),
        Step(action="fill", locator='role=textbox[name="Display name"]', value="{{display_name}}"),
        Step(action="type_text", locator="css=#bio", value="{{unique}} {{7*7}}"),
        Step(action="click", locator="role=button[name=Next page]"),
        Step(action="double_click", locator='role=button[name="Save"] >> nth=1'),
        Step(action="hover", locator="text=Details"),
        Step(action="press", locator='role=textbox[name="Search"]', value="Enter"),
        Step(action="press", value="Tab"),
        Step(action="wait", timeout_ms=250),
        Step(action="back"),
        Step(action="reload"),
        Step(action="set_offline", value="true"),
        Step(action="set_offline", value="false"),
        Step(action="throttle_network", value="3g"),
        Step(action="assert", value="Welcome"),
        Step(action="assert", locator="img[src]"),
        Step(action="assert", locator="Confirmation banner"),
        Step(action="assert_no_broken_images"),
        Step(action="assert_internal_links"),
        Step(action="assert_no_console_errors"),
        Step(action="assert_no_new_console_errors"),
        Step(action="assert_invalid", locator='role=textbox[name="Email"]'),
        Step(action="assert_password_masked", locator='role=textbox[name="Password"]'),
        Step(action="assert_value_length", locator='role=textbox[name="Code"]', value="6"),
        Step(action="assert_numeric_value", locator='role=spinbutton[name="Qty"]', value="2"),
        Step(action="assert_numeric_boundary", locator='role=spinbutton[name="Qty"]'),
        Step(action="assert_input_value", locator='role=textbox[name="Name"]', value="{{token}}"),
        Step(action="assert_no_unsafe_markup"),
        Step(action="assert_empty_state"),
        Step(action="assert_no_text_overflow"),
        Step(action="assert_named_control"),
        Step(action="assert_pagination_boundaries"),
        Step(action="assert_protected_route"),
        Step(action="assert_sort_stability", locator='role=button[name="Sort"]'),
        Step(action="assert_double_submit", locator='role=button[name="Save"]'),
        Step(action="assert_mobile_layout", locator='role=textbox[name="Email"]'),
        Step(action="assert_back_mid_flow", locator='role=textbox[name="Email"]', value="{{email}}"),
        Step(action="assert_refresh_mid_flow", locator='role=textbox[name="Email"]'),
        Step(action="assert_keyboard_submit"),
        Step(action="assert_idor_isolation"),
    ]
    code = playwright_codegen(steps, title="Full action matrix", claim_id="C-ALL", claim_text="All steps export.")

    assert 'page.getByLabel("Username")' in code
    assert 'page.getByPlaceholder("Email address")' in code
    assert 'page.getByRole("textbox", { name: "Display name", exact: true }).first()' in code
    assert 'page.locator("#bio").first().pressSequentially(`${testData.unique} {{7*7}}`' in code
    assert 'page.getByRole("button", { name: "Next page", exact: true }).first().click' in code
    assert 'page.getByRole("button", { name: "Save", exact: true }).nth(1).dblclick' in code
    assert 'page.getByText("Details", { exact: false }).first().hover' in code
    assert 'fill(`user-${testData.username}`' in code
    assert 'fill(testData.email' in code
    assert 'fill(testData.displayName' in code
    assert 'toHaveValue(testData.token)' in code
    assert 'await page.keyboard.press("Tab");' in code
    assert 'await expect(page.locator("img[src]").first()).toBeVisible' in code
    assert 'await expect(page.getByText("Confirmation banner", { exact: false }).first()).toBeVisible' in code
    assert "// Unsupported step action:" not in code


def test_repro_mode_infers_oracle_checks_and_respects_negative_expectations():
    report_console = BugReport(
        id="BUG-CON",
        severity="P2",
        title="Console crash on coupon submit",
        category="functional",
        steps=[Step(action="goto", value="/"), Step(action="click", locator='role=button[name="Apply"]')],
        expected="Friendly error message appears.",
        actual="TypeError: cannot read properties of undefined",
        evidence=Evidence(
            finding_id="f-con",
            steps=[Step(action="goto", value="/"), Step(action="click", locator='role=button[name="Apply"]')],
            expected="Friendly error message appears.",
            actual="TypeError: cannot read properties of undefined",
            console=[ConsoleEvent(level="error", message="TypeError: cannot read properties of undefined", step_index=1)],
        ),
    )
    code_con = playwright_codegen(
        report_console.steps,
        mode="repro",
        bug_id=report_console.id,
        expected=report_console.expected,
        actual=report_console.actual,
        evidence=report_console.evidence,
    )
    assert "argusConsoleErrors" in code_con
    assert "argusFailedRequests" in code_con

    # NetworkEvent >= 400 in evidence triggers HTTP 4xx/5xx guard automatically.
    report_http = BugReport(
        id="BUG-NET",
        severity="P1",
        title="Checkout endpoint returned 503",
        category="functional",
        steps=[Step(action="goto", value="/"), Step(action="click", locator='role=button[name="Pay"]')],
        expected="Payment succeeds.",
        actual="Checkout did not complete.",
        evidence=Evidence(
            finding_id="f-net",
            steps=[Step(action="goto", value="/"), Step(action="click", locator='role=button[name="Pay"]')],
            expected="Payment succeeds.",
            actual="Checkout did not complete.",
            network=[NetworkEvent(url="http://localhost:3101/api/pay", method="POST", status=503, step_index=1)],
        ),
    )
    code_net = playwright_codegen(
        report_http.steps,
        mode="repro",
        bug_id=report_http.id,
        expected=report_http.expected,
        actual=report_http.actual,
        evidence=report_http.evidence,
    )
    assert "status < 400" in code_net
    assert "unexpected 4xx/5xx responses" in code_net

    # Negative test expecting 401 should allow 401 while still rejecting 5xx.
    finding_auth = Finding(
        id="f-auth",
        oracle_id="http-status",
        symptom_signature="Unauthenticated request should be 401",
        confidence=0.9,
        steps=[Step(action="goto", value="/account")],
        evidence_ref="artifacts/f-auth/trace.zip",
        expected="Unauthorized visitor receives HTTP 401.",
        actual="GET /api/account returned HTTP 401.",
    )
    code_auth = playwright_codegen(
        finding_auth.steps,
        mode="repro",
        bug_id=finding_auth.id,
        expected=finding_auth.expected,
        actual=finding_auth.actual,
        oracle_id=finding_auth.oracle_id,
    )
    assert "[401].includes(status)" in code_auth


def test_exporter_protocol_live_exporter_and_ci_template(tmp_path: Path):
    fixtures = GoldenFixtures()
    exporter = PlaywrightExporter(target_url="https://demo.realworld.io", spec=fixtures.spec)
    assert isinstance(exporter, Exporter)

    tests_dir = tmp_path / "run-1" / "tests"
    exported = exporter.export(fixtures.test_cases, tests_dir)
    assert len(exported) == len(fixtures.test_cases)
    assert all(path.parent == tests_dir / "generated" for path in exported)
    assert (tmp_path / "run-1" / "playwright.config.ts").is_file()
    assert (tmp_path / "run-1" / "package.json").is_file()
    workflow = tmp_path / "run-1" / ".github" / "workflows" / "argus-tests.yml"
    assert workflow.is_file()
    workflow_text = workflow.read_text(encoding="utf-8")
    assert "shardIndex: [1, 2, 3, 4]" in workflow_text
    assert "--shard=${{ matrix.shardIndex }}/${{ matrix.shardTotal }}" in workflow_text
    assert "merge-reports" in workflow_text

    # Verify LiveExporter integrates cleanly with run_supervisor's export phase.
    run_id = "live-export-graph"
    layout = RunArtifactLayout(tmp_path / "runs", run_id).initialize()
    components = build_demo_registry(fixtures, layout).build()
    components["exporter"] = LiveExporter(target_url="https://demo.realworld.io")
    result = run_supervisor(
        components,
        target_url="https://demo.realworld.io",
        spec_description=fixtures.spec.description,
        output_dir=tmp_path,
        run_id=run_id,
    )
    assert result["exports"]
    assert (layout.tests_dir / "generated").is_dir()
    assert (layout.tests_dir / "repro").is_dir()
    assert (layout.run_dir / "playwright.config.ts").is_file()
    assert (layout.run_dir / "package.json").is_file()
    assert (layout.run_dir / ".github" / "workflows" / "argus-tests.yml").is_file()

    # Check export_test and export_repro directory-destination semantics and error validation.
    out_dir = tmp_path / "direct"
    pass_path = export_test(fixtures.test_cases[0], out_dir, spec=fixtures.spec)
    repro_path = export_repro(fixtures.bug_reports[0], out_dir, spec=fixtures.spec)
    assert pass_path == out_dir / "generated" / f"{fixtures.test_cases[0].id}.spec.ts"
    assert repro_path == out_dir / "tests" / "repro" / f"{fixtures.bug_reports[0].id}.spec.ts"

    package_data = json.loads(render_package_json())
    assert package_data["devDependencies"]["@playwright/test"] == "^1.63.0"
    assert "chromium" in render_playwright_config(browsers=["chromium"])

    with pytest.raises(ValueError, match="Unsupported playwright_codegen mode"):
        playwright_codegen([], mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="shards"):
        render_ci_workflow(shards=0)
    with pytest.raises(ValueError, match="Unsupported Playwright browser"):
        render_playwright_config(browsers=["opera"])


def test_exported_suite_runs_standalone_with_npx_playwright_test(tmp_path: Path):
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npx or not npm:
        pytest.skip("Node.js npm/npx is not installed in this environment")

    demo_shop_path = REPO_ROOT / "apps" / "demo-shop" / "app.py"
    spec_loader = importlib.util.spec_from_file_location("demo_shop_b08", demo_shop_path)
    assert spec_loader is not None and spec_loader.loader is not None
    demo_shop = importlib.util.module_from_spec(spec_loader)
    spec_loader.loader.exec_module(demo_shop)

    spec, checkout_case, order_bug = _golden_inputs()
    basket_case = TestCase(
        id="tc-basket",
        journey="Basket total",
        description="Adding Oat Milk twice totals $9.00",
        steps=[
            Step(action="goto", value="/"),
            Step(action="click", locator='role=button[name="Add Oat Milk to basket"]'),
            Step(action="click", locator='role=button[name="Add Oat Milk to basket"]'),
            Step(action="assert", value="Total: $9.00"),
        ],
        expected="Total: $9.00",
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), demo_shop.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        suite_dir = tmp_path / "standalone-suite"
        export_playwright_project(
            suite_dir,
            journeys=[checkout_case, basket_case],
            bugs=[order_bug],
            spec=spec,
            base_url=base_url,
            oracles_by_finding={"f-sh03": "http-status"},
            cases_by_id={"SH-03": checkout_case},
        )
        install = subprocess.run(
            [npm, "install", "--offline", "--no-audit", "--no-fund"],
            cwd=suite_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if install.returncode != 0:
            pytest.skip(f"@playwright/test offline cache unavailable: {install.stderr.strip()}")

        env = {**os.environ, "BASE_URL": base_url}
        demo_shop.BUGS = demo_shop.BugRegistry("none")
        demo_shop.reset_state()
        clean_result = subprocess.run(
            [npx, "playwright", "test"],
            cwd=suite_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert clean_result.returncode == 0, clean_result.stdout + clean_result.stderr

        demo_shop.BUGS = demo_shop.BugRegistry("SH-03")
        demo_shop.reset_state()
        buggy_repro = subprocess.run(
            [npx, "playwright", "test", "tests/repro"],
            cwd=suite_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert buggy_repro.returncode != 0, "Expected repro test to fail when SH-03 is enabled"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_security_probe_steps_export_real_checks_not_skips():
    steps = [
        Step(action="goto", value="/"),
        Step(action="click", locator='role=button[name="Favorite"]'),
        Step(action="assert_csrf_protected"),
        Step(action="assert_idor_isolation"),
        Step(action="assert_no_open_redirect"),
        Step(action="assert_session_invalidated"),
    ]
    code = playwright_codegen(steps, title="Security probes", claim_id="C-SEC", claim_text="Probes export.")
    assert "test.skip" not in code and "// Unsupported step action:" not in code
    # CSRF replays the recorded mutation, with its body, from a foreign origin.
    assert "body: request.postData() ?? undefined" in code
    assert "origin: 'https://example.invalid'" in code and "toBeGreaterThanOrEqual(400)" in code
    # IDOR asks for detail routes with no cookie; redirect watches for the off-site hop; sign-out reuses the old cookie.
    assert "await fetch(`${origin}${path}/${id}`)" in code
    assert "hostname === 'example.invalid'" in code
    assert "The old session cookie must stop working after sign-out" in code
