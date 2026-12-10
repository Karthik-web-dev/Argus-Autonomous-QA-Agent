import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import type { AppGraph, Finding, RunEvent, TestCase } from "@/lib/generated/contracts";
import { visibleRunEvents } from "@/lib/run-event-summary";
import "./coverage-graph.css";

export type NodeCoverageStatus = "untested" | "discovered" | "tested" | "failed" | "finding";
export type CoverageFilterStatus = "all" | NodeCoverageStatus;

export interface CoverageGraphNodeData {
  id: string;
  route: string;
  label: string;
  status: NodeCoverageStatus;
  discovered: boolean;
  elementCount: number | null;
  passCount: number;
  failCount: number;
  inconclusiveCount: number;
  findings: Array<{ id: string; oracle: string; confidence: number | null }>;
  recent: boolean;
}

export interface CoverageGraphEdgeData {
  id: string;
  source: string;
  target: string;
  action: string;
  active: boolean;
}

export interface CoverageMetricBreakdown {
  covered: number;
  total: number;
  ratio: number;
  source?: string;
}

export interface CoverageSummaryData {
  covered: number | null;
  total: number | null;
  ratio: number | null;
  phase: string | null;
  metrics: Record<string, CoverageMetricBreakdown>;
}

export interface CoverageGraphState {
  nodes: CoverageGraphNodeData[];
  edges: CoverageGraphEdgeData[];
  summary: CoverageSummaryData;
  lastEventType: RunEvent["type"] | null;
}

export interface PositionedGraphNode extends CoverageGraphNodeData {
  layer: number;
  col: number;
  row: number;
  x: number;
  y: number;
}

export interface PositionedGraphEdge extends CoverageGraphEdgeData {
  path: string;
  isBackEdge: boolean;
}

export interface CoverageGraphLayout {
  nodes: PositionedGraphNode[];
  edges: PositionedGraphEdge[];
  width: number;
  height: number;
}

export interface CoverageGraphProps {
  appGraph?: AppGraph | null;
  events?: RunEvent[];
  currentIndex?: number;
  testCases?: TestCase[];
  findings?: Finding[];
  runId?: string;
  /** Optional legacy bar values fallback for standalone bar-only usage. */
  values?: number[];
  className?: string;
}

export const NODE_WIDTH = 176;
export const NODE_HEIGHT = 56;
const COL_GAP = 76;
const ROW_GAP = 20;
const PADDING_X = 28;
const PADDING_Y = 24;

const statusLabel: Record<NodeCoverageStatus, string> = {
  untested: "Untested",
  discovered: "Discovered",
  tested: "Tested",
  failed: "Test failed",
  finding: "Finding reported",
};

const statusIcon: Record<NodeCoverageStatus, string> = {
  untested: "○",
  discovered: "◔",
  tested: "✓",
  failed: "!",
  finding: "⚑",
};

const statusPriority: Record<NodeCoverageStatus, number> = {
  untested: 0,
  discovered: 1,
  tested: 2,
  failed: 3,
  finding: 4,
};

const stateFillRatio: Record<NodeCoverageStatus, number> = {
  untested: 0.08,
  discovered: 0.45,
  tested: 1,
  failed: 1,
  finding: 1,
};

export function normalizeRoutePath(rawUrlOrPath: string): string {
  const trimmed = rawUrlOrPath.trim();
  if (!trimmed) return "/";
  const withoutState = trimmed.replace(/#state-[0-9a-fA-F]+$/, "");
  if (withoutState.startsWith("#/")) {
    const cleanHash = withoutState.slice(1).split("?")[0] || "/";
    return cleanHash === "/" ? "/" : `/${cleanHash.replace(/^\/+|\/+$/g, "")}`;
  }
  try {
    const parsed = new URL(withoutState, "http://argus.local");
    const path = parsed.pathname || "/";
    if ((path === "/" || path === "") && parsed.hash.startsWith("#/")) {
      const hashPath = parsed.hash.slice(1).split("?")[0] || "/";
      return hashPath === "/" ? "/" : `/${hashPath.replace(/^\/+|\/+$/g, "")}`;
    }
    return path === "/" ? "/" : `/${path.replace(/^\/+|\/+$/g, "")}`;
  } catch {
    const clean = withoutState.split("?")[0].split("#")[0] || "/";
    return clean === "/" ? "/" : `/${clean.replace(/^\/+|\/+$/g, "")}`;
  }
}

function routeDisplayLabel(route: string): string {
  if (route === "/") return "/ (Home)";
  return route;
}

function payloadStr(event: RunEvent, key: string): string | null {
  const val = event.payload?.[key];
  return typeof val === "string" && val.trim() ? val.trim() : null;
}

function payloadNum(event: RunEvent, key: string): number | null {
  const val = event.payload?.[key];
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function payloadStrArray(event: RunEvent, key: string): string[] {
  const val = event.payload?.[key];
  if (!Array.isArray(val)) return [];
  return val.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

function routesFromSteps(steps: Array<{ action?: string; value?: string | null; locator?: string }> | undefined): string[] {
  if (!Array.isArray(steps)) return [];
  const routes: string[] = [];
  for (const step of steps) {
    if (step?.action === "goto") {
      const raw = typeof step.value === "string" && step.value.trim() ? step.value : step.locator;
      if (typeof raw === "string" && raw.trim() && !raw.trim().startsWith("?")) {
        routes.push(normalizeRoutePath(raw));
      }
    }
  }
  return routes;
}

function upgradeStatus(node: CoverageGraphNodeData, nextStatus: NodeCoverageStatus): void {
  if (statusPriority[nextStatus] > statusPriority[node.status]) {
    node.status = nextStatus;
  }
}

export function reduceCoverageGraphState({
  appGraph,
  events = [],
  currentIndex,
  testCases = [],
  findings = [],
}: {
  appGraph?: AppGraph | null;
  events?: RunEvent[];
  currentIndex?: number;
  testCases?: TestCase[];
  findings?: Finding[];
}): CoverageGraphState {
  const nodeMap = new Map<string, CoverageGraphNodeData>();
  const edgeMap = new Map<string, CoverageGraphEdgeData>();

  const ensureNode = (rawRoute: string): CoverageGraphNodeData => {
    const route = normalizeRoutePath(rawRoute);
    const existing = nodeMap.get(route);
    if (existing) return existing;
    const created: CoverageGraphNodeData = {
      id: route,
      route,
      label: routeDisplayLabel(route),
      status: "untested",
      discovered: false,
      elementCount: null,
      passCount: 0,
      failCount: 0,
      inconclusiveCount: 0,
      findings: [],
      recent: false,
    };
    nodeMap.set(route, created);
    return created;
  };

  const ensureEdge = (sourceRoute: string, targetRoute: string, action = "link"): void => {
    const source = normalizeRoutePath(sourceRoute);
    const target = normalizeRoutePath(targetRoute);
    if (source === target) return;
    const id = `${source}->${target}`;
    if (!edgeMap.has(id)) {
      edgeMap.set(id, { id, source, target, action, active: false });
    }
  };

  if (appGraph) {
    const idToRoute = new Map<string, string>();
    for (const node of appGraph.nodes ?? []) {
      const route = normalizeRoutePath(node.url);
      idToRoute.set(node.id, route);
      const entry = ensureNode(route);
      if (Array.isArray(node.elements) && node.elements.length > 0) {
        entry.elementCount = Math.max(entry.elementCount ?? 0, node.elements.length);
      }
      if (node.captured) {
        entry.discovered = true;
        upgradeStatus(entry, "discovered");
      }
    }
    for (const [source, targets] of Object.entries(appGraph.adjacency ?? {})) {
      ensureNode(source);
      for (const target of targets) {
        ensureNode(target);
        ensureEdge(source, target, "link");
      }
    }
    for (const edge of appGraph.edges ?? []) {
      const src = idToRoute.get(edge.source) ?? edge.source;
      const dst = idToRoute.get(edge.target) ?? edge.target;
      ensureNode(src);
      ensureNode(dst);
      ensureEdge(src, dst, edge.action);
    }
  }

  // Pages the explorer actually visited. A finding's affected path is often an API
  // endpoint ("/api/tickets") called from one of these pages; it is not a page itself.
  const pageRoutes = new Set(nodeMap.keys());
  const onPages = (paths: string[]): string[] =>
    pageRoutes.size ? paths.filter((path) => pageRoutes.has(normalizeRoutePath(path))) : paths;

  const routesByTestId = new Map<string, string[]>();
  for (const testCase of testCases) {
    routesByTestId.set(testCase.id, routesFromSteps(testCase.steps));
  }
  const findingsById = new Map<string, Finding>();
  for (const finding of findings) {
    findingsById.set(finding.id, finding);
  }

  const visibleEvents =
    typeof currentIndex === "number" ? visibleRunEvents(events, currentIndex) : events;
  let lastDiscoveredRoute: string | null = nodeMap.has("/") ? "/" : (nodeMap.keys().next().value ?? null);
  let lastEventType: RunEvent["type"] | null = null;
  const recentRoutes = new Set<string>();

  const summary: CoverageSummaryData = {
    covered: null,
    total: null,
    ratio: null,
    phase: null,
    metrics: {},
  };

  visibleEvents.forEach((event, index) => {
    const isLatest = index === visibleEvents.length - 1;
    lastEventType = event.type;
    if (isLatest) recentRoutes.clear();

    if (event.type === "page_discovered") {
      const rawUrl = payloadStr(event, "url");
      if (!rawUrl) return;
      const node = ensureNode(rawUrl);
      node.discovered = true;
      const count = payloadNum(event, "element_count");
      if (count !== null) node.elementCount = count;
      upgradeStatus(node, "discovered");
      if (lastDiscoveredRoute && lastDiscoveredRoute !== node.route) {
        ensureEdge(lastDiscoveredRoute, node.route, "link");
      }
      lastDiscoveredRoute = node.route;
      if (isLatest) recentRoutes.add(node.route);
      return;
    }

    if (event.type === "test_result") {
      const testId = payloadStr(event, "test_id");
      const verdict = payloadStr(event, "verdict")?.toUpperCase() ?? "PASS";
      const explicitUrl = payloadStr(event, "url");
      const openedRoutes = explicitUrl
        ? [normalizeRoutePath(explicitUrl)]
        : (testId ? (routesByTestId.get(testId) ?? []) : []);
      // Security checks open guessed URLs such as /account; those are not pages of the app.
      const targetRoutes = onPages(openedRoutes);
      if (openedRoutes.length && !targetRoutes.length) return;
      const resolvedRoutes = targetRoutes.length ? targetRoutes : (lastDiscoveredRoute ? [lastDiscoveredRoute] : ["/"]);

      for (const route of resolvedRoutes) {
        const node = ensureNode(route);
        if (verdict === "PASS") {
          node.passCount += 1;
          node.discovered = true;
          upgradeStatus(node, "tested");
        } else if (verdict === "FAIL") {
          node.failCount += 1;
          node.discovered = true;
          upgradeStatus(node, "failed");
        } else {
          node.inconclusiveCount += 1;
        }
        if (isLatest) recentRoutes.add(node.route);
      }
      return;
    }

    if (event.type === "finding_created") {
      const findingId = payloadStr(event, "finding_id") ?? payloadStr(event, "id") ?? event.id;
      const oracle = payloadStr(event, "oracle_id") ?? "finding";
      const confidence = payloadNum(event, "confidence");
      const payloadPaths = payloadStrArray(event, "affected_paths");
      const payloadSteps = Array.isArray(event.payload?.steps)
        ? (event.payload?.steps as Array<{ action?: string; value?: string | null; locator?: string }>)
        : undefined;
      const storedFinding = findingsById.get(findingId);

      const namedPages = onPages(payloadPaths.length ? payloadPaths : (storedFinding?.affected_paths ?? []));
      const affectedRaw = namedPages.length
        ? namedPages
        : onPages(routesFromSteps(payloadSteps ?? storedFinding?.steps));
      const targets = affectedRaw.length ? affectedRaw : (lastDiscoveredRoute ? [lastDiscoveredRoute] : ["/"]);

      for (const target of targets) {
        const node = ensureNode(target);
        node.discovered = true;
        if (!node.findings.some((item) => item.id === findingId)) {
          node.findings.push({ id: findingId, oracle, confidence });
        }
        upgradeStatus(node, "finding");
        if (isLatest) recentRoutes.add(node.route);
      }
      return;
    }

    if (event.type === "coverage_update") {
      const covered = payloadNum(event, "covered");
      const total = payloadNum(event, "total");
      const ratio = payloadNum(event, "ratio");
      const phase = payloadStr(event, "phase");
      if (covered !== null) summary.covered = covered;
      if (total !== null) summary.total = total;
      if (ratio !== null) {
        summary.ratio = ratio;
      } else if (covered !== null && total !== null && total > 0) {
        summary.ratio = covered / total;
      }
      if (phase !== null) summary.phase = phase;

      const rawMetrics = event.payload?.metrics;
      if (rawMetrics && typeof rawMetrics === "object" && !Array.isArray(rawMetrics)) {
        const nextMetrics: Record<string, CoverageMetricBreakdown> = {};
        for (const [key, value] of Object.entries(rawMetrics as Record<string, unknown>)) {
          if (value && typeof value === "object" && !Array.isArray(value)) {
            const row = value as Record<string, unknown>;
            if (typeof row.covered === "number" && typeof row.total === "number" && typeof row.ratio === "number") {
              nextMetrics[key] = {
                covered: row.covered,
                total: row.total,
                ratio: row.ratio,
                source: typeof row.source === "string" ? row.source : undefined,
              };
            }
          }
        }
        summary.metrics = nextMetrics;
      }
    }
  });

  const nodes = [...nodeMap.values()].map((node) => ({
    ...node,
    recent: recentRoutes.has(node.route),
  }));
  const edges = [...edgeMap.values()].map((edge) => {
    const srcNode = nodeMap.get(edge.source);
    const dstNode = nodeMap.get(edge.target);
    return {
      ...edge,
      active: Boolean(
        srcNode && dstNode && srcNode.status !== "untested" && dstNode.status !== "untested",
      ),
    };
  });

  return { nodes, edges, summary, lastEventType };
}

export function buildCoverageGraphLayout(
  nodes: CoverageGraphNodeData[],
  edges: CoverageGraphEdgeData[],
): CoverageGraphLayout {
  if (nodes.length === 0) {
    return { nodes: [], edges: [], width: 420, height: 220 };
  }

  const outAdj = new Map<string, string[]>();
  const inAdj = new Map<string, string[]>();
  const indegree = new Map<string, number>();

  for (const node of nodes) {
    outAdj.set(node.id, []);
    inAdj.set(node.id, []);
    indegree.set(node.id, 0);
  }
  for (const edge of edges) {
    if (!outAdj.has(edge.source) || !outAdj.has(edge.target)) continue;
    outAdj.get(edge.source)?.push(edge.target);
    inAdj.get(edge.target)?.push(edge.source);
    indegree.set(edge.target, (indegree.get(edge.target) ?? 0) + 1);
  }

  const orderedSeeds = [...nodes]
    .sort((a, b) => {
      if (a.route === "/") return -1;
      if (b.route === "/") return 1;
      const degDiff = (indegree.get(a.id) ?? 0) - (indegree.get(b.id) ?? 0);
      return degDiff !== 0 ? degDiff : a.route.localeCompare(b.route);
    })
    .map((node) => node.id);

  const layerById = new Map<string, number>();
  const queue: string[] = [];

  for (const seedId of orderedSeeds) {
    if (layerById.has(seedId)) continue;
    const baseLayer = layerById.size === 0 ? 0 : Math.max(...layerById.values()) + 1;
    layerById.set(seedId, baseLayer);
    queue.push(seedId);
    while (queue.length > 0) {
      const current = queue.shift() as string;
      const curLayer = layerById.get(current) ?? 0;
      for (const nextId of outAdj.get(current) ?? []) {
        if (!layerById.has(nextId)) {
          layerById.set(nextId, curLayer + 1);
          queue.push(nextId);
        }
      }
    }
  }

  // Group into balanced columns so large graphs (30+ nodes) stay scannable without overly tall single columns.
  const columns = new Map<number, CoverageGraphNodeData[]>();
  for (const node of nodes) {
    const layer = layerById.get(node.id) ?? 0;
    const bucket = columns.get(layer) ?? [];
    bucket.push(node);
    columns.set(layer, bucket);
  }

  const maxLayer = Math.max(...columns.keys());
  const rowIndexById = new Map<string, number>();

  for (let layer = 0; layer <= maxLayer; layer++) {
    const bucket = columns.get(layer) ?? [];
    bucket.sort((a, b) => a.route.localeCompare(b.route));
    bucket.forEach((node, idx) => rowIndexById.set(node.id, idx));
  }

  // Two barycenter sweeps reduce crossing edges while preserving stable deterministic row ordering.
  for (let pass = 0; pass < 2; pass++) {
    for (let layer = 1; layer <= maxLayer; layer++) {
      const bucket = columns.get(layer) ?? [];
      bucket.sort((a, b) => {
        const aParents = (inAdj.get(a.id) ?? []).filter((id) => (layerById.get(id) ?? 0) < layer);
        const bParents = (inAdj.get(b.id) ?? []).filter((id) => (layerById.get(id) ?? 0) < layer);
        const aScore = aParents.length
          ? aParents.reduce((sum, id) => sum + (rowIndexById.get(id) ?? 0), 0) / aParents.length
          : (rowIndexById.get(a.id) ?? 0);
        const bScore = bParents.length
          ? bParents.reduce((sum, id) => sum + (rowIndexById.get(id) ?? 0), 0) / bParents.length
          : (rowIndexById.get(b.id) ?? 0);
        if (aScore !== bScore) return aScore - bScore;
        return a.route.localeCompare(b.route);
      });
      bucket.forEach((node, idx) => rowIndexById.set(node.id, idx));
    }
  }

  const MAX_ROWS_PER_COL = 8;
  const visualCols: CoverageGraphNodeData[][] = [];
  for (let layer = 0; layer <= maxLayer; layer++) {
    const bucket = columns.get(layer) ?? [];
    for (let offset = 0; offset < bucket.length; offset += MAX_ROWS_PER_COL) {
      visualCols.push(bucket.slice(offset, offset + MAX_ROWS_PER_COL));
    }
  }

  const maxRows = Math.max(...visualCols.map((bucket) => bucket.length));
  const totalHeight = Math.max(240, PADDING_Y * 2 + maxRows * NODE_HEIGHT + Math.max(0, maxRows - 1) * ROW_GAP);
  const totalWidth = Math.max(
    480,
    PADDING_X * 2 + visualCols.length * NODE_WIDTH + Math.max(0, visualCols.length - 1) * COL_GAP,
  );

  const posById = new Map<string, PositionedGraphNode>();
  const positionedNodes: PositionedGraphNode[] = [];

  visualCols.forEach((bucket, colIndex) => {
    const colHeight = bucket.length * NODE_HEIGHT + Math.max(0, bucket.length - 1) * ROW_GAP;
    const startY = PADDING_Y + Math.max(0, (totalHeight - PADDING_Y * 2 - colHeight) / 2);
    const x = PADDING_X + colIndex * (NODE_WIDTH + COL_GAP);

    bucket.forEach((node, row) => {
      const y = startY + row * (NODE_HEIGHT + ROW_GAP);
      const placed: PositionedGraphNode = {
        ...node,
        layer: layerById.get(node.id) ?? colIndex,
        col: colIndex,
        row,
        x,
        y,
      };
      posById.set(node.id, placed);
      positionedNodes.push(placed);
    });
  });

  const positionedEdges: PositionedGraphEdge[] = [];
  for (const edge of edges) {
    const src = posById.get(edge.source);
    const dst = posById.get(edge.target);
    if (!src || !dst) continue;

    const isBackEdge = dst.col <= src.col;
    let path: string;
    if (!isBackEdge) {
      const x1 = src.x + NODE_WIDTH;
      const y1 = src.y + NODE_HEIGHT / 2;
      const x2 = dst.x;
      const y2 = dst.y + NODE_HEIGHT / 2;
      const dx = Math.max(28, (x2 - x1) * 0.48);
      path = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
    } else {
      // Arc backward/same-column transitions below node centers so they stay legible across 30 nodes.
      const x1 = src.x + NODE_WIDTH * 0.5;
      const y1 = src.y + NODE_HEIGHT;
      const x2 = dst.x + NODE_WIDTH * 0.5;
      const y2 = dst.y + NODE_HEIGHT;
      const arcDepth = 34 + Math.abs(src.col - dst.col) * 14 + Math.abs(src.row - dst.row) * 4;
      const ctrlY = Math.max(y1, y2) + arcDepth;
      path = `M ${x1} ${y1} C ${x1} ${ctrlY}, ${x2} ${ctrlY}, ${x2} ${y2}`;
    }

    positionedEdges.push({ ...edge, path, isBackEdge });
  }

  const bottomEdgeAllowance = positionedEdges.some((edge) => edge.isBackEdge) ? 54 : 0;
  return {
    nodes: positionedNodes,
    edges: positionedEdges,
    width: totalWidth,
    height: totalHeight + bottomEdgeAllowance,
  };
}

/** Failing a check or raising a finding also means the route was tested. */
function isTested(node: CoverageGraphNodeData): boolean {
  return node.status === "tested" || node.status === "failed" || node.status === "finding";
}

export function CoverageGraph({
  appGraph,
  events = [],
  currentIndex,
  testCases = [],
  findings = [],
  runId,
  values,
  className = "",
}: CoverageGraphProps) {
  const headingId = useId();
  const filterLabelId = useId();
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const panOrigin = useRef<{ x: number; y: number; scrollLeft: number; scrollTop: number } | null>(null);

  const [filterStatus, setFilterStatus] = useState<CoverageFilterStatus>("all");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<"graph" | "table">("table");
  const [zoom, setZoom] = useState(1);
  const [isPanning, setIsPanning] = useState(false);

  const state = useMemo(
    () => reduceCoverageGraphState({ appGraph, events, currentIndex, testCases, findings }),
    [appGraph, events, currentIndex, testCases, findings],
  );

  const layout = useMemo(
    () => buildCoverageGraphLayout(state.nodes, state.edges),
    [state.nodes, state.edges],
  );

  const fitToViewport = useCallback(() => {
    const viewport = viewportRef.current;
    if (!viewport || layout.width <= 0 || layout.height <= 0) return;
    const widthRatio = (viewport.clientWidth - 16) / layout.width;
    const heightRatio = (viewport.clientHeight - 16) / layout.height;
    const nextZoom = Math.max(0.45, Math.min(1.05, Number(Math.min(widthRatio, heightRatio).toFixed(2))));
    setZoom(nextZoom);
  }, [layout.width, layout.height]);

  useEffect(() => {
    if (layout.nodes.length >= 12) {
      fitToViewport();
    }
  }, [layout.nodes.length, fitToViewport]);

  // Legacy bar fallback when explicitly passed `values` without graph or events.
  if (values && !appGraph && events.length === 0) {
    return (
      <div aria-label="Coverage by run" style={{ display: "flex", alignItems: "end", gap: 6, height: 100 }}>
        {values.map((value, index) => (
          <div
            key={index}
            title={`${value}%`}
            style={{
              height: `${Math.max(2, Math.min(100, value))}%`,
              flex: 1,
              background: "#83e3c2",
              borderRadius: 4,
            }}
          />
        ))}
      </div>
    );
  }

  const normalizedQuery = query.trim().toLowerCase();
  const visibleNodeIds = new Set(
    layout.nodes
      .filter((node) => {
        if (filterStatus === "tested" ? !isTested(node) : filterStatus !== "all" && node.status !== filterStatus) return false;
        if (normalizedQuery && !node.route.toLowerCase().includes(normalizedQuery)) return false;
        return true;
      })
      .map((node) => node.id),
  );

  const activeNode =
    layout.nodes.find((node) => node.id === selectedId) ??
    layout.nodes.find((node) => node.recent) ??
    layout.nodes[0] ??
    null;

  const connectedEdges = new Set(
    activeNode
      ? layout.edges
        .filter((edge) => edge.source === activeNode.id || edge.target === activeNode.id)
        .map((edge) => edge.id)
      : [],
  );

  const discoveredCount = state.nodes.filter((n) => n.discovered).length;
  const testedCount = state.nodes.filter(isTested).length;
  const findingNodeCount = state.nodes.filter((n) => n.status === "finding").length;
  const routePercent = state.nodes.length ? Math.round((testedCount / state.nodes.length) * 100) : 0;
  const reportedPercent = state.summary.ratio !== null ? Math.round(state.summary.ratio * 100) : routePercent;
  const metricEntries = Object.entries(state.summary.metrics);

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if ((event.target as HTMLElement).closest("button")) return;
    const viewport = viewportRef.current;
    if (!viewport) return;
    panOrigin.current = {
      x: event.clientX,
      y: event.clientY,
      scrollLeft: viewport.scrollLeft,
      scrollTop: viewport.scrollTop,
    };
    setIsPanning(true);
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!panOrigin.current || !viewportRef.current) return;
    viewportRef.current.scrollLeft = panOrigin.current.scrollLeft - (event.clientX - panOrigin.current.x);
    viewportRef.current.scrollTop = panOrigin.current.scrollTop - (event.clientY - panOrigin.current.y);
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!panOrigin.current) return;
    panOrigin.current = null;
    setIsPanning(false);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  return (
    <section className={`cov-graph-panel ${className}`.trim()} aria-labelledby={headingId}>
      <header className="cov-graph-head">
        <div className="cov-graph-title">
          <p className="eyebrow">DISCOVERED APP GRAPH</p>
          <h2 id={headingId}>Coverage map</h2>
          <small>
            {runId ? `${runId} · ` : ""}
            {state.nodes.length} route(s) · {discoveredCount} discovered · {testedCount} tested
            {findingNodeCount ? ` · ${findingNodeCount} with findings` : ""}
          </small>
        </div>

        <div className="cov-graph-summary">
          <div className="cov-graph-meter">
            <div className="cov-graph-meter-row">
              <span>
                {state.summary.covered !== null && state.summary.total !== null
                  ? `Reported ${state.summary.covered}/${state.summary.total}`
                  : `Routes tested ${testedCount}/${state.nodes.length}`}
              </span>
              <strong>{reportedPercent}%</strong>
            </div>
            <div className="cov-graph-bar" aria-hidden="true">
              <span style={{ width: `${Math.min(100, Math.max(0, reportedPercent))}%` }} />
            </div>
          </div>

          {metricEntries.length > 0 && (
            <div className="cov-graph-metrics">
              {metricEntries.map(([name, metric]) => (
                <span key={name} className="cov-metric-pill">
                  {name.replaceAll("_", " ")}: <strong>{metric.covered}/{metric.total}</strong>
                </span>
              ))}
            </div>
          )}
        </div>
      </header>

      <div className="cov-graph-toolbar">
        <div className="cov-filter-group" role="group" aria-label="Filter graph nodes">
          {(
            [
              ["all", `All (${state.nodes.length})`],
              ["tested", `Tested (${testedCount})`],
              ["discovered", `Discovered (${state.nodes.filter((n) => n.status === "discovered").length})`],
              ["finding", `Findings (${findingNodeCount})`],
              ["untested", `Untested (${state.nodes.filter((n) => n.status === "untested").length})`],
            ] as const
          ).map(([statusKey, label]) => (
            <button
              key={statusKey}
              type="button"
              className="cov-toolbar-btn"
              aria-pressed={filterStatus === statusKey}
              onClick={() => setFilterStatus(statusKey)}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="cov-view-group" role="group" aria-label="Display mode">
          <button
            type="button"
            className="cov-toolbar-btn"
            aria-pressed={viewMode === "graph"}
            onClick={() => setViewMode("graph")}
          >
            Graph
          </button>
          <button
            type="button"
            className="cov-toolbar-btn"
            aria-pressed={viewMode === "table"}
            onClick={() => setViewMode("table")}
          >
            Routes table
          </button>
        </div>

        {viewMode === "graph" && (
          <div className="cov-zoom-group" role="group" aria-label="Graph zoom controls">
            <button
              type="button"
              className="cov-toolbar-btn"
              onClick={() => setZoom((z) => Math.max(0.45, Number((z - 0.15).toFixed(2))))}
              aria-label="Zoom out graph"
            >
              −
            </button>
            <button
              type="button"
              className="cov-toolbar-btn"
              onClick={fitToViewport}
            >
              Fit
            </button>
            <button
              type="button"
              className="cov-toolbar-btn"
              onClick={() => setZoom(1)}
              aria-label={`Zoom is ${Math.round(zoom * 100)}%, reset to 100%`}
            >
              {Math.round(zoom * 100)}%
            </button>
            <button
              type="button"
              className="cov-toolbar-btn"
              onClick={() => setZoom((z) => Math.min(1.75, Number((z + 0.15).toFixed(2))))}
              aria-label="Zoom in graph"
            >
              +
            </button>
          </div>
        )}

        <div className="cov-search-wrap">
          <label htmlFor={filterLabelId} className="cov-visually-hidden">
            Search routes
          </label>
          <input
            id={filterLabelId}
            type="search"
            className="cov-search-input"
            placeholder="Search routes..."
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </div>
      </div>

      <p className="cov-visually-hidden" aria-live="polite">
        {testedCount} of {state.nodes.length} discovered routes tested, coverage {reportedPercent}%.
      </p>

      {layout.nodes.length === 0 ? (
        <p className="d04-empty">Waiting for discovered routes from the Explorer.</p>
      ) : viewMode === "graph" ? (
        <div
          ref={viewportRef}
          className={`cov-graph-viewport ${isPanning ? "is-panning" : ""}`}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerUp}
        >
          <div
            style={{
              width: Math.ceil(layout.width * zoom),
              height: Math.ceil(layout.height * zoom),
              position: "relative",
            }}
          >
            <div
              className="cov-graph-stage"
              style={{
                width: layout.width,
                height: layout.height,
                transform: `scale(${zoom})`,
              }}
            >
              <svg
                className="cov-graph-edges"
                viewBox={`0 0 ${layout.width} ${layout.height}`}
                aria-hidden="true"
              >
                <defs>
                  <marker
                    id={`${headingId}-arrow`}
                    viewBox="0 0 8 8"
                    refX="7"
                    refY="4"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 7 4 L 0 7 z" fill="#5e7665" />
                  </marker>
                </defs>
                {layout.edges.map((edge) => {
                  const isHighlighted = connectedEdges.has(edge.id);
                  const hasFilterDim =
                    !visibleNodeIds.has(edge.source) || !visibleNodeIds.has(edge.target);
                  const cls = [
                    "cov-edge-path",
                    edge.active ? "is-active" : "",
                    isHighlighted ? "is-highlighted" : "",
                    hasFilterDim && !isHighlighted ? "is-dimmed" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");
                  return (
                    <path
                      key={edge.id}
                      className={cls}
                      d={edge.path}
                      markerEnd={`url(#${headingId}-arrow)`}
                    />
                  );
                })}
              </svg>

              {layout.nodes.map((node) => {
                const isSelected = activeNode?.id === node.id;
                const isDimmed = !visibleNodeIds.has(node.id);
                const fillPct = Math.round(stateFillRatio[node.status] * 100);
                const cls = [
                  "cov-graph-node",
                  `status-${node.status}`,
                  isSelected ? "is-selected" : "",
                  isDimmed ? "is-dimmed" : "",
                  node.recent ? "is-recent" : "",
                ]
                  .filter(Boolean)
                  .join(" ");

                return (
                  <button
                    key={node.id}
                    type="button"
                    className={cls}
                    data-route={node.route}
                    data-status={node.status}
                    aria-pressed={isSelected}
                    aria-label={`${node.route}, ${statusLabel[node.status]}`}
                    style={{
                      left: node.x,
                      top: node.y,
                      width: NODE_WIDTH,
                      height: NODE_HEIGHT,
                    }}
                    onClick={() => setSelectedId(node.id)}
                  >
                    <span className="cov-node-top">
                      <span className="cov-node-icon" aria-hidden="true">
                        {statusIcon[node.status]}
                      </span>
                      <span className="cov-node-route">{node.route}</span>
                    </span>
                    <span className="cov-node-bottom">
                      <span>{statusLabel[node.status]}</span>
                      <span>
                        {node.findings.length > 0
                          ? `${node.findings.length} bug${node.findings.length === 1 ? "" : "s"}`
                          : node.elementCount !== null
                            ? `${node.elementCount} el`
                            : `${node.passCount + node.failCount} test`}
                      </span>
                    </span>
                    <span className="cov-node-fill" aria-hidden="true">
                      <i style={{ width: `${fillPct}%` }} />
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      ) : (
        <div className="cov-table-wrap">
          <table className="cov-routes-table">
            <caption>Discovered application routes and live verification status</caption>
            <thead>
              <tr>
                <th scope="col">Route</th>
                <th scope="col">Status</th>
                <th scope="col">Elements</th>
                <th scope="col">Tests (Pass / Fail)</th>
                <th scope="col">Findings</th>
              </tr>
            </thead>
            <tbody>
              {layout.nodes
                .filter((node) => visibleNodeIds.has(node.id))
                .map((node) => (
                  <tr key={node.id}>
                    <td><code>{node.route}</code></td>
                    <td>
                      <span className={`cov-status-badge status-${node.status}`}>
                        {statusLabel[node.status]}
                      </span>
                    </td>
                    <td>{node.elementCount ?? "—"}</td>
                    <td>{node.passCount} / {node.failCount}</td>
                    <td>{node.findings.length}</td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
      )}

      {activeNode && (
        <footer className="cov-graph-inspector">
          <div className="cov-inspector-main">
            <span className={`cov-status-badge status-${activeNode.status}`}>
              {statusLabel[activeNode.status]}
            </span>
            <code className="cov-inspector-route">{activeNode.route}</code>
          </div>
          <div className="cov-inspector-stats">
            <span>Controls found: {activeNode.elementCount ?? "—"}</span>
            <span>Passed: {activeNode.passCount}</span>
            <span>Failed: {activeNode.failCount}</span>
            <span>Findings: {activeNode.findings.length}</span>
          </div>
        </footer>
      )}

      <div className="cov-graph-legend">
        <span><i className="cov-legend-swatch" /> Untested</span>
        <span><i className="cov-legend-swatch discovered" /> Discovered</span>
        <span><i className="cov-legend-swatch tested" /> Tested</span>
        <span><i className="cov-legend-swatch finding" /> Failed / Finding</span>
      </div>
    </section>
  );
}
