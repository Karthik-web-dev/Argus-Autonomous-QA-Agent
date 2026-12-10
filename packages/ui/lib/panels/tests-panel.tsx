import { useEffect, useState } from "react";
import { TestsPanel, type ExplainedResult, type RunArtifactRef } from "@/components/tests-panel";
import { apiHeaders, argusApiUrl } from "@/lib/api";
import type { BugReport, TestCase, TestResult } from "@/lib/generated/contracts";
import { useRunStore } from "@/lib/run-store";
import { useSharedRunEvents } from "@/lib/use-run-events";
import fixtureBugReportsJson from "../../../../fixtures/bug_reports.json";
import fixtureTestCasesJson from "../../../../fixtures/test_cases.json";
import fixtureTestResultsJson from "../../../../fixtures/test_results.json";
import { registerPanel, type PanelProps } from "./registry";

const fixtureTestCases = fixtureTestCasesJson as unknown as TestCase[];
const fixtureTestResults = fixtureTestResultsJson as unknown as TestResult[];
const fixtureBugReports = fixtureBugReportsJson as unknown as BugReport[];

interface LiveTestsContext {
  testCases: TestCase[];
  testResults: ExplainedResult[];
  bugs: BugReport[];
  artifacts: RunArtifactRef[];
}

function LiveTestsPanel({ runId }: { runId: string }) {
  const stream = useSharedRunEvents(runId);
  const [context, setContext] = useState<LiveTestsContext>({
    testCases: [],
    testResults: [],
    bugs: [],
    artifacts: [],
  });

  useEffect(() => {
    const controller = new AbortController();
    fetch(`${argusApiUrl}/runs/${encodeURIComponent(runId)}`, {
      headers: apiHeaders(),
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) return;
        const detail = (await response.json()) as {
          artifacts?: RunArtifactRef[];
          summary?: {
            test_cases?: TestCase[];
            test_results?: ExplainedResult[];
            bugs_found?: BugReport[];
          } | null;
        };
        setContext({
          testCases: detail.summary?.test_cases ?? [],
          testResults: detail.summary?.test_results ?? [],
          bugs: detail.summary?.bugs_found ?? [],
          artifacts: detail.artifacts ?? [],
        });
      })
      .catch(() => {
        // Live SSE `test_result` events populate rows before final run summary lands.
      });
    return () => controller.abort();
  }, [runId, stream.status]);

  return (
    <TestsPanel
      runId={runId}
      live
      testCases={context.testCases}
      testResults={context.testResults}
      bugs={context.bugs}
      artifacts={context.artifacts}
      events={stream.events}
    />
  );
}

export function TestsPanelContainer({ runId, live = false }: PanelProps) {
  const events = useRunStore((state) => state.events);
  const currentIndex = useRunStore((state) => state.currentIndex);

  if (live) {
    return <LiveTestsPanel runId={runId} />;
  }

  return (
    <TestsPanel
      runId={runId}
      testCases={fixtureTestCases}
      testResults={fixtureTestResults}
      bugs={fixtureBugReports}
      events={events}
      currentIndex={currentIndex}
    />
  );
}

registerPanel({ id: "tests", title: "Tests", component: TestsPanelContainer });
