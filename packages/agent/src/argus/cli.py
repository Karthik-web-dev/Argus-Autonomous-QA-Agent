from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import typer
from argus_contracts.artifacts import RunArtifactLayout
from rich import print

from argus.config import settings
from argus.state.test_case import TestCase

app = typer.Typer(
    help="Explore web applications and collect reproducible QA evidence.",
    no_args_is_help=True,
)


replay_app = typer.Typer(help="Full runs with recorded model answers: no API keys or internet needed.",
                         no_args_is_help=True)
app.add_typer(replay_app, name="replay")


def _run(url: str | None, spec: str | None, output: Path,
         journeys: Path | None, stubs: bool, real: str | None, *, orchestrated: bool = False) -> None:
    if stubs:
        if orchestrated:
            from argus.graph.build import run_supervisor
            from argus.stubs import GoldenFixtures, build_demo_registry

            fixtures = GoldenFixtures()
            run_id = uuid4().hex
            layout = RunArtifactLayout(output / "runs", run_id).initialize()
            registry = build_demo_registry(fixtures, layout)
            real_roles = tuple(role.strip() for role in (real or "").split(",") if role.strip())
            try:
                roles = registry.build(real_roles=real_roles)
                result = run_supervisor(
                    roles,
                    target_url="https://demo.realworld.io",
                    spec_description=fixtures.spec.description,
                    output_dir=output,
                    run_id=run_id,
                )
            except (TypeError, ValueError) as exc:
                raise typer.BadParameter(str(exc), param_hint="--real") from exc
            state = result["state"]
            event_count = len(layout.events_path.read_text(encoding="utf-8").splitlines())
            mode = "mixed graph run" if real_roles else "fixture graph run"
            print(f"[green]Walking skeleton complete[/green] ({mode}): "
                  f"{len(state.findings)} findings, {len(state.bugs_found)} report(s), "
                  f"{event_count} events (60-event golden trace fixture)")
            if real_roles:
                print(f"Components swapped in: {', '.join(real_roles)}")
            print(f"Artifacts: {result['artifact_dir']}")
            return

        from argus.stubs import run_stub_demo

        real_roles = tuple(role.strip() for role in (real or "").split(",") if role.strip())
        try:
            result = run_stub_demo(output, real_roles=real_roles)
        except (TypeError, ValueError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--real") from exc
        mode = "mixed run" if real_roles else "stub run"
        print(f"[green]Walking skeleton complete[/green] ({mode}): {len(result['state'].findings)} findings, "
              f"{len(result['state'].bugs_found)} verified report(s), {result['event_count']} events")
        if real_roles:
            print(f"Components swapped in: {', '.join(real_roles)}")
        if result["reports"]:
            from argus.agents.reporter import format_markdown

            print(format_markdown(result["reports"][0]))
        print(f"Artifacts: {result['artifact_dir']}")
        return
    if real:
        raise typer.BadParameter("--real can only be used together with --stubs", param_hint="--real")
    if not url:
        raise typer.BadParameter("--url is required unless --stubs is selected", param_hint="--url")
    if not spec:
        raise typer.BadParameter("--spec is required unless --stubs is selected", param_hint="--spec")
    spec_path = Path(spec)
    if spec_path.is_file():
        spec = spec_path.read_text(encoding="utf-8")
    cases = None
    if journeys:
        raw = json.loads(journeys.read_text(encoding="utf-8"))
        cases = [TestCase.model_validate(item) for item in raw]
    from argus.graph.build import run_supervisor
    from argus.supervisor.live_components import build_live_components

    run_id = uuid4().hex
    layout = RunArtifactLayout(output / "runs", run_id).initialize()
    components = build_live_components(run_id=run_id, target_url=url, layout=layout)
    result = run_supervisor(
        components,
        target_url=url,
        spec_description=spec,
        output_dir=output,
        run_id=run_id,
        journeys=cases,
    )
    state = result["state"]
    print(f"[green]Run complete[/green]: {len(state.test_results)} tests, "
          f"{len(state.findings)} findings, {len(state.bugs_found)} reports")
    print(f"Run ID: {run_id}")
    print(f"Evidence: {result['artifact_dir']}")


@app.callback(invoke_without_command=True)
def default_run(
    ctx: typer.Context,
    url: str | None = typer.Option(None, help="Target web application URL"),
    spec: str | None = typer.Option(None, help="Expected behavior description or path to a Markdown spec file"),
    output: Path = typer.Option(settings.artifact_dir, help="Directory for run evidence"),  # noqa: B008
    journeys: Path | None = typer.Option(None, help="JSON file containing explicit TestCase objects"),  # noqa: B008
    stubs: bool = typer.Option(False, "--stubs", help="Run all role interfaces against golden fixtures; no browser or network required"),
    real: str | None = typer.Option(
        None, "--real", help="Comma-separated roles to replace (for example: explorer,tester)"
    ),
) -> None:
    """Keep the original top-level run syntax as a backwards-compatible shortcut."""
    if ctx.invoked_subcommand is None:
        _run(url, spec, output, journeys, stubs, real)


@app.command()
def run(
    target_url: str | None = typer.Argument(None, help="Target web application URL"),
    url: str | None = typer.Option(None, help="Target web application URL"),
    spec: str | None = typer.Option(None, help="Expected behavior description or path to a Markdown spec file"),
    output: Path = typer.Option(settings.artifact_dir, help="Directory for run evidence"),  # noqa: B008
    journeys: Path | None = typer.Option(None, help="JSON file containing explicit TestCase objects"),  # noqa: B008
    stubs: bool = typer.Option(False, "--stubs", help="Run all role interfaces against golden fixtures; no browser or network required"),
    real: str | None = typer.Option(
        None, "--real", help="Comma-separated roles to replace (for example: explorer,tester)"
    ),
) -> None:
    """Run the fixture skeleton or inspect a target and execute supplied journeys."""
    _run(url or target_url, spec, output, journeys, stubs, real, orchestrated=True)


@app.command()
def resume(
    run_id: str = typer.Argument(..., help="Run ID to resume from its latest SQLite checkpoint"),
    output: Path = typer.Option(settings.artifact_dir, help="Directory containing the run artifacts"),  # noqa: B008
) -> None:
    """Resume an interrupted LangGraph run from its per-run SQLite checkpoint."""
    from argus.graph.build import run_supervisor
    from argus.supervisor.live_components import build_live_components

    layout = RunArtifactLayout(output / "runs", run_id)
    try:
        metadata = json.loads((layout.run_dir / "run.json").read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"No resumable run metadata found for {run_id}") from exc
    components = build_live_components(
        run_id=run_id, target_url=metadata["target_url"], layout=layout.initialize(),
    )
    result = run_supervisor(
        components,
        target_url=metadata["target_url"],
        spec_description=metadata["spec_description"],
        output_dir=output,
        run_id=run_id,
        resume=True,
    )
    print(f"[green]Run resumed[/green]: {run_id}")
    print(f"Evidence: {result['artifact_dir']}")


def _default_snapshot_path(url: str) -> Path:
    parsed = urlsplit(url)
    host = re.sub(r"[^A-Za-z0-9._-]+", "_", parsed.netloc).strip("._-") or "page"
    path = re.sub(r"[^A-Za-z0-9._-]+", "_", parsed.path.strip("/"))
    stem = f"{host}_{path}" if path else f"{host}_index"
    return settings.artifact_dir / "snapshots" / f"{stem[:150]}.json"


@app.command()
def snapshot(
    url: str = typer.Argument(..., help="HTTP(S) page URL to snapshot"),
    output: Path | None = typer.Option(None, "--output", help="JSON output file (default: artifacts/snapshots/<page>.json)"),  # noqa: B008
    max_tokens: int = typer.Option(1500, "--max-tokens", min=1, max=1500,
                                   help="Maximum estimated tokens in the compact prompt rendering"),
) -> None:
    """Write a page ARIA snapshot and semantic element catalog as JSON."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise typer.BadParameter("URL must use http:// or https://", param_hint="url")

    from argus.browser.session import BrowserSessionFactory
    from argus.perception.a11y import inspect_page

    destination = output or _default_snapshot_path(url)

    async def capture() -> dict:
        async with BrowserSessionFactory(artifact_dir=destination.parent / "browser") as factory:
            session, _ = await factory.new_context(settings.browser)
            try:
                await session.page.goto(url, wait_until="domcontentloaded", timeout=30000)
                return await inspect_page(session.page, max_tokens=max_tokens)
            finally:
                await session.close()

    result = asyncio.run(capture())
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    visible_total = sum(1 for item in result["elements"] if item["visible"])
    print(f"[green]Snapshot saved[/green]: {destination}")
    print(f"Page: {result['title'] or '(untitled)'} — {result['url']}")
    print(f"Controls: {len(result['elements'])} total, {visible_total} visible")
    print(f"Strict-mode locators: {result['visible_strict_mode_resolved']}/{visible_total} visible controls "
          f"({result['visible_strict_mode_resolution_rate']:.1%})")
    print(f"Compact rendering: {result['compact_token_estimate']}/{max_tokens} estimated tokens")


@app.command()
def crawl(
    url: str = typer.Argument(..., help="Starting HTTP(S) URL for same-origin crawling"),
    output: Path = typer.Option(  # noqa: B008
        Path("artifacts/app_graph.json"), "--output", help="Validated AppGraph JSON output"
    ),
    max_pages: int = typer.Option(50, "--max-pages", min=1, help="Maximum pages to visit"),
    max_steps: int = typer.Option(500, "--max-steps", min=1, help="Maximum navigation/click steps"),
) -> None:
    """Crawl an application deterministically and write its app graph."""
    from argus.agents.explorer_crawler import crawl_app

    graph = asyncio.run(
        crawl_app(url, output, max_pages=max_pages, max_steps=max_steps)
    )
    print(f"[green]Crawl complete[/green]: {len(graph.nodes)} states, {len(graph.edges)} transitions")
    print(f"App graph: {output}")


def _console_safe(text: str) -> str:
    """Make text printable on consoles whose encoding cannot show box-drawing characters."""
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


@app.command()
def verify(
    bug_id: str = typer.Argument(..., help="Bug ID whose Playwright repro should be re-run"),
    url: str = typer.Option(..., "--url", help="Target application URL to test against"),
    run_id: str | None = typer.Option(
        None, "--run-id", help="Run that holds the repro (default: search all runs)"
    ),
    output: Path = typer.Option(settings.artifact_dir, help="Directory containing the run artifacts"),  # noqa: B008
    project_dir: Path | None = typer.Option(  # noqa: B008
        None, "--dir", help="Exported Playwright project that contains tests/repro"
    ),
    timeout: int = typer.Option(120, "--timeout", min=1, help="Seconds to allow the repro to run"),
    install: bool = typer.Option(
        False, "--install", help="Run npm install first when @playwright/test is missing"
    ),
) -> None:
    """Re-run a bug's repro test against a target URL.

    Exit code 0 = PASS (bug not reproducible), 1 = FAIL (bug still present),
    2 = ERROR (the check could not run).
    """
    from argus.reporter.repro import VerifyStatus, verify_repro

    run_dir = None
    if run_id is not None:
        try:
            run_dir = RunArtifactLayout(output / "runs", run_id).run_dir
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--run-id") from exc

    result = verify_repro(
        bug_id,
        url,
        run_dir=run_dir,
        project_dir=project_dir,
        runs_root=output / "runs",
        timeout_s=timeout,
        install_deps=install,
    )
    if result.repro_path is not None:
        typer.echo(_console_safe(f"Repro: {result.repro_path}"))
    if result.status is VerifyStatus.PASS:
        typer.echo(typer.style(f"PASS: {bug_id} no longer reproduces on {url}", fg="green"))
        raise typer.Exit(0)
    if result.status is VerifyStatus.FAIL:
        typer.echo(typer.style(f"FAIL: {bug_id} still reproduces on {url}", fg="red"))
        typer.echo(_console_safe(result.output_tail))
        raise typer.Exit(1)
    typer.echo(typer.style(f"ERROR: {result.error}", fg="yellow"), err=True)
    if result.output_tail:
        typer.echo(_console_safe(result.output_tail), err=True)
    raise typer.Exit(2)


@app.command()
def explore(
    url: str = typer.Argument(..., help="Starting HTTP(S) URL for spec-guided exploration"),
    spec: str = typer.Option("", "--spec", help="Product spec description or path to Markdown spec file"),
    output: Path = typer.Option(  # noqa: B008
        Path("artifacts/app_graph.json"), "--output", help="Validated AppGraph JSON output"
    ),
    max_pages: int = typer.Option(50, "--max-pages", min=1, help="Maximum pages to visit"),
    max_steps: int = typer.Option(100, "--max-steps", min=1, max=100, help="Maximum exploration actions"),
) -> None:
    """Explore an application with the spec-guided LLM policy and crawler fallback."""
    from argus.agents.explorer import explore_app
    from argus.models import ModelConfigurationError, ModelGateway

    spec_text: str | None = None
    if spec:
        spec_path = Path(spec)
        spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else spec

    gateway: ModelGateway | None
    try:
        gateway = ModelGateway()
    except ModelConfigurationError:
        gateway = None

    graph = asyncio.run(
        explore_app(
            url,
            output,
            gateway=gateway,
            spec=spec_text,
            max_pages=max_pages,
            max_steps=max_steps,
        )
    )
    print(f"[green]Explore complete[/green]: {len(graph.nodes)} states, {len(graph.edges)} transitions")
    print(f"App graph: {output}")


@app.command(name="hover-probe")
def hover_probe(
    url: str = typer.Argument(..., help="HTTP(S) URL to inspect for hover-only and keyboard issues"),
    output: Path = typer.Option(  # noqa: B008
        Path("artifacts/hover_probe.json"), "--output", help="JSON report output path"
    ),
    max_targets: int = typer.Option(25, "--max-targets", min=1, help="Maximum hover targets to probe"),
    max_tabs: int = typer.Option(60, "--max-tabs", min=1, help="Maximum keyboard Tab stops before hover"),
) -> None:
    """Detect hover-revealed controls, focusable opacity:0 items, and sticky menus."""
    from argus.perception.hover_probe import run_hover_probe

    result = asyncio.run(
        run_hover_probe(
            url,
            artifact_dir=output.parent / "browser",
            max_targets=max_targets,
            max_tabs=max_tabs,
        )
    )
    payload = {
        "url": result.url,
        "targets_probed": result.targets_probed,
        "keyboard_stops": len(result.keyboard_stops),
        "findings": [item.model_dump(mode="json") for item in result.findings],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[green]Hover probe complete[/green]: {result.targets_probed} target(s), {len(result.findings)} finding(s)")
    print(f"Report: {output}")


@app.command()
def coverage(
    run_dir: Path = typer.Argument(..., help="Run directory (e.g. artifacts/runs/<run_id>)"),  # noqa: B008
    benchmark: str | None = typer.Option(
        None, "--benchmark", help="Named benchmark denominators from docs/benchmark.md (e.g. conduit, sample-realworld)"
    ),
    output: Path | None = typer.Option(  # noqa: B008
        None, "--output", help="Optional JSON output path for computed CoverageReport"
    ),
    emit: bool = typer.Option(
        False, "--emit", help="Append a validated coverage_update event to run_dir/events.ndjson"
    ),
) -> None:
    """Compute route, form, spec-journey, and element-interaction coverage for a run."""
    from argus.coverage import (
        compute_coverage_for_run,
        emit_coverage_update,
        load_benchmark_denominators,
    )

    if not run_dir.is_dir():
        raise typer.BadParameter(f"Run directory does not exist: {run_dir}", param_hint="run_dir")
    try:
        denominators = load_benchmark_denominators(benchmark) if benchmark else None
    except KeyError as exc:
        raise typer.BadParameter(str(exc), param_hint="--benchmark") from exc

    report = compute_coverage_for_run(run_dir, denominators=denominators)
    if emit:
        layout = RunArtifactLayout(run_dir.parent, run_dir.name)
        emit_coverage_update(report, run_id=run_dir.name, layout=layout, agent="supervisor", phase="summary")
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    for metric in report.metrics():
        print(
            f"[bold]{metric.name}[/bold]: {metric.covered}/{metric.total} "
            f"({metric.ratio:.1%}, {metric.denominator_source})"
        )

def _say(text: str) -> None:
    typer.echo(_console_safe(text))


@contextmanager
def _clear_errors() -> Iterator[None]:
    from argus.recorded.runs import RecordedRunError

    try:
        yield
    except RecordedRunError as exc:
        typer.echo(_console_safe(str(exc)), err=True)
        raise typer.Exit(2) from exc


@replay_app.command("serve")
def replay_serve(name: str = typer.Argument(..., help="App to start, for example demo-shop")) -> None:
    """Start an app the way its recording needs it. Stop it with Ctrl+C."""
    from argus.recorded.runs import get_app, serve_app

    with _clear_errors():
        target = get_app(name)
        with serve_app(target) as process:
            _say(f"{target.title} is running at {target.url}. Press Ctrl+C to stop it.")
            if process is not None:
                with suppress(KeyboardInterrupt):
                    process.wait()


@replay_app.command("record")
def replay_record(
    name: str = typer.Argument(..., help="App to record, for example demo-shop"),
    missing: bool = typer.Option(False, "--missing", help="Ask the model only for answers the recording lacks"),
    output: Path = typer.Option(settings.artifact_dir, help="Directory for run evidence"),  # noqa: B008
) -> None:
    """Do one real run and save the model's answers. This uses your API keys and tokens."""
    from argus.recorded.runs import record

    with _clear_errors():
        path, tape = record(name, output, missing_only=missing)
    tokens = sum(call["total_tokens"] for call in tape.calls)
    _say(f"Saved {path}: {len(tape.calls)} model calls, {tokens:,} tokens, "
         f"{len(tape.header['bugs_reported'])} bugs reported.")
    if tape.failures():
        _say(f"{tape.failures()} answers are missing because the model call failed. "
             f"Ask for them again with: argus replay record {name} --missing")


@replay_app.command("play")
def replay_play(
    name: str = typer.Argument(..., help="Recorded app to run, for example demo-shop"),
    speed: float = typer.Option(1.0, "--speed", min=0, help="1 = wait as long as the model did, 0 = do not wait"),
    output: Path = typer.Option(settings.artifact_dir, help="Directory for run evidence"),  # noqa: B008
) -> None:
    """Start the app, do a full run from its recording, and stop the app."""
    from argus.recorded.runs import check

    with _clear_errors():
        result = check(name, speed=speed, output=output)
    _say(f"Run finished in {result.seconds:.0f} s. {len(result.missing)} answers were missing.")


@replay_app.command("check")
def replay_check(
    names: list[str] | None = typer.Argument(None, help="Apps to check (default: every recording)"),  # noqa: B008
) -> None:
    """Play recordings without waiting and list what is out of date. Exit code 1 = answers are missing."""
    from argus.recorded.runs import check, load_apps, tape_path

    chosen = names or [name for name, target in load_apps().items() if target.script and tape_path(name).is_file()]
    if not chosen:
        _say("There are no recordings to check yet. Make one with: argus replay record demo-shop")
        return
    failed = False
    for name in chosen:
        with _clear_errors():
            result = check(name)
        failed = failed or bool(result.missing)
        _say(f"{name}: {'OUT OF DATE' if result.missing else 'OK'}, {result.seconds:.0f} s, "
             f"{len(result.missing)} missing, {len(result.unused)} unused, {result.near_matches} matched loosely")
        for title, items in (("No answer for", result.missing), ("Never asked", result.unused),
                             ("Changed since recording", result.changed), ("Bug no longer reported", result.lost_bugs),
                             ("New bug reported", result.new_bugs)):
            for item in items:
                _say(f"  {title}: {item}")
        if result.missing:
            _say(f"  Fix it with: argus replay record {name} --missing")
    raise typer.Exit(1 if failed else 0)
