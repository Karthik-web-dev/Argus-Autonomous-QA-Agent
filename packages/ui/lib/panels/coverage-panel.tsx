import { useEffect, useState } from "react";
import { CoverageGraph } from "@/components/coverage-graph";
import { argusApiUrl } from "@/lib/api";
import type { AppGraph, Finding, TestCase } from "@/lib/generated/contracts";
import { useRunStore } from "@/lib/run-store";
import { useRunEvents } from "@/lib/use-run-events";
import fixtureAppGraphJson from "../../../../fixtures/app_graph.json";
import fixtureFindingsJson from "../../../../fixtures/findings.json";
import fixtureTestCasesJson from "../../../../fixtures/test_cases.json";
import { registerPanel, type PanelProps } from "./registry";

const fixtureAppGraph = fixtureAppGraphJson as unknown as AppGraph;
const fixtureFindings = fixtureFindingsJson as unknown as Finding[];
const fixtureTestCases = fixtureTestCasesJson as unknown as TestCase[];

interface LiveRunContext {
  appGraph: AppGraph | null;
  testCases: TestCase[];
  findings: Finding[];
}

function apiHeaders(): Headers {
  const headers = new Headers();
  const token = import.meta.env.VITE_ARGUS_API_TOKEN;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  return headers;
}

function LiveCoveragePanel({ runId }: { runId: string }) {
  const stream = useRunEvents(runId);
  const [context, setContext] = useState<LiveRunContext>({
    appGraph: null,
    testCases: [],
    findings: [],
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
          summary?: {
            app_graph?: AppGraph;
            test_cases?: TestCase[];
            findings?: Finding[];
          } | null;
        };
        if (detail.summary) {
          setContext({
            appGraph: detail.summary.app_graph ?? null,
            testCases: detail.summary.test_cases ?? [],
            findings: detail.summary.findings ?? [],
          });
        }
      })
      .catch(() => {
        // Live SSE events still populate the graph even before final state.json exists.
      });
    return () => controller.abort();
  }, [runId, stream.status]);

  return (
    <CoverageGraph
      runId={runId}
      appGraph={context.appGraph}
      events={stream.events}
      testCases={context.testCases}
      findings={context.findings}
    />
  );
}

export function CoveragePanel({ runId, live = false }: PanelProps) {
  const events = useRunStore((state) => state.events);
  const currentIndex = useRunStore((state) => state.currentIndex);

  if (live) {
    return <LiveCoveragePanel runId={runId} />;
  }

  return (
    <CoverageGraph
      runId={runId}
      appGraph={fixtureAppGraph}
      events={events}
      currentIndex={currentIndex}
      testCases={fixtureTestCases}
      findings={fixtureFindings}
    />
  );
}

registerPanel({ id: "coverage", title: "Coverage graph", component: CoveragePanel });
