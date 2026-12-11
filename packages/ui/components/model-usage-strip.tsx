import { useEffect, useMemo, useState } from "react";
import { apiFetch } from "@/lib/api";
import type { RunEvent } from "@/lib/generated/contracts";
import "./model-usage-strip.css";

export interface LiveModelUsage {
  id: string;
  model: string;
  provider: string;
  tier: string;
  calls: number;
  tokensUsed: number;
  rpmUsed: number;
  rpmLimit: number;
  rpmRemainingPct: number;
  estimatedCostUsd: number;
}

function rawModelKey(provider: string, model: string): string {
  return `${provider.trim().toLowerCase() || "model"}::${model.trim()}`;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function normalizeModelSpec(raw: unknown): LiveModelUsage | null {
  if (!raw || typeof raw !== "object") return null;
  const row = raw as Record<string, unknown>;
  const model = asString(row.model) ?? asString(row.id);
  if (!model) return null;
  const provider = asString(row.provider) ?? "model";
  const tier = asString(row.tier) ?? "model";
  const rpmLimit = Math.max(1, asNumber(row.rpm_limit) ?? 60);
  const rpmUsed = Math.max(0, asNumber(row.rpm_used) ?? 0);
  const rpmRemainingPct =
    asNumber(row.rpm_remaining_pct) ??
    Math.max(0, Math.min(100, Number((((rpmLimit - rpmUsed) / rpmLimit) * 100).toFixed(1))));
  return {
    id: rawModelKey(provider, model),
    model,
    provider,
    tier,
    calls: Math.max(0, asNumber(row.calls) ?? 0),
    tokensUsed: Math.max(0, asNumber(row.tokens_used) ?? 0),
    rpmUsed,
    rpmLimit,
    rpmRemainingPct,
    estimatedCostUsd: Math.max(0, asNumber(row.estimated_cost_usd) ?? 0),
  };
}

/** The configured models from `/v1/models`, before this run has used any of them. */
export function modelsFromApi(body: unknown): LiveModelUsage[] {
  const rows = (body as { data?: unknown } | null)?.data;
  if (!Array.isArray(rows)) return [];
  return rows.map(normalizeModelSpec).filter((item): item is LiveModelUsage => item !== null)
    .map((item) => ({ ...item, calls: 0, tokensUsed: 0, rpmUsed: 0, rpmRemainingPct: 100, estimatedCostUsd: 0 }));
}

/**
 * Derive per-model live tokens used and 60s sliding RPM utilization from `/v1/models`
 * seed entries plus `run_started`, `budget_update`, and `llm_call` SSE events.
 * Models start at `0 tokens` and `100%` RPM left (`rpmUsed: 0`).
 */
export function deriveLiveModelUsage(
  initialModels: LiveModelUsage[],
  events: RunEvent[],
  nowMs: number,
): LiveModelUsage[] {
  const byId = new Map<string, LiveModelUsage>();
  const callTimestamps = new Map<string, number[]>();
  const budgetSnapshotTs = new Map<string, number>();

  for (const model of initialModels) {
    byId.set(model.id, {
      ...model,
      tokensUsed: 0,
      calls: 0,
      rpmUsed: 0,
      rpmRemainingPct: 100,
      estimatedCostUsd: 0,
    });
  }

  let latestBudgetIndex = -1;
  events.forEach((event, index) => {
    if (event.type === "budget_update") {
      latestBudgetIndex = index;
    }
  });

  events.forEach((event, index) => {
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    if (event.type === "run_started" && Array.isArray(payload.models)) {
      for (const item of payload.models) {
        const spec = normalizeModelSpec(item);
        if (spec && !byId.has(spec.id)) {
          byId.set(spec.id, {
            ...spec,
            tokensUsed: 0,
            calls: 0,
            rpmUsed: 0,
            rpmRemainingPct: 100,
            estimatedCostUsd: 0,
          });
        }
      }
      return;
    }

    if (event.type === "budget_update" && Array.isArray(payload.models)) {
      const eventTs = event.ts ? Date.parse(event.ts) : nowMs;
      for (const item of payload.models) {
        const spec = normalizeModelSpec(item);
        if (!spec) continue;
        const existing = byId.get(spec.id);
        byId.set(spec.id, {
          ...spec,
          tier: existing?.tier || spec.tier,
        });
        if (Number.isFinite(eventTs)) {
          budgetSnapshotTs.set(spec.id, eventTs);
        }
      }
      return;
    }

    if (event.type === "llm_call") {
      const model = asString(payload.model);
      if (!model) return;
      const provider = asString(payload.provider) ?? "model";
      const tier = asString(payload.tier) ?? "model";
      const id = rawModelKey(provider, model);
      const parsedTs = event.ts ? Date.parse(event.ts) : Number.NaN;
      const callTs = Number.isFinite(parsedTs) ? parsedTs : nowMs;
      const stamps = callTimestamps.get(id) ?? [];
      stamps.push(callTs);
      callTimestamps.set(id, stamps);

      const current = byId.get(id) ?? {
        id,
        model,
        provider,
        tier,
        calls: 0,
        tokensUsed: 0,
        rpmUsed: 0,
        rpmLimit: Math.max(1, asNumber(payload.rpm_limit) ?? 60),
        rpmRemainingPct: 100,
        estimatedCostUsd: 0,
      };
      if (index > latestBudgetIndex) {
        current.tokensUsed += Math.max(0, asNumber(payload.tokens_used) ?? 0);
        current.calls += 1;
        current.estimatedCostUsd += Math.max(0, asNumber(payload.estimated_cost_usd) ?? 0);
      }
      byId.set(id, current);
    }
  });

  const cutoff = nowMs - 60_000;
  return [...byId.values()].map((item) => {
    const stamps = (callTimestamps.get(item.id) ?? []).filter((ts) => ts > cutoff);
    let rpmUsed = item.rpmUsed;
    if (stamps.length > 0 || callTimestamps.has(item.id)) {
      rpmUsed = stamps.length;
    } else {
      const snapTs = budgetSnapshotTs.get(item.id);
      if (snapTs !== undefined && nowMs - snapTs >= 60_000) {
        rpmUsed = 0;
      }
    }
    const rpmRemaining = Math.max(0, item.rpmLimit - rpmUsed);
    const rpmRemainingPct =
      item.rpmLimit > 0 ? Math.round((rpmRemaining / item.rpmLimit) * 1000) / 10 : 0;
    return {
      ...item,
      rpmUsed,
      rpmRemainingPct,
    };
  });
}

function useModelUsage(events: RunEvent[], now: number): LiveModelUsage[] {
  const [configured, setConfigured] = useState<LiveModelUsage[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    apiFetch("/v1/models", { signal: controller.signal })
      .then(async (response) => { if (response.ok) setConfigured(modelsFromApi(await response.json())); })
      .catch(() => { /* usage events name the models too */ });
    return () => controller.abort();
  }, []);
  return useMemo(() => deriveLiveModelUsage(configured, events, now), [configured, events, now]);
}

const total = (models: LiveModelUsage[]) => models.reduce((sum, item) => sum + item.tokensUsed, 0).toLocaleString();

/** During a run: one thin line above the browsers that opens into each model's figures. */
export function ModelUsageBar({ events, now, recorded }: { events: RunEvent[]; now: number; recorded: boolean }) {
  const models = useModelUsage(events, now);
  const used = models.filter((item) => item.tokensUsed > 0).sort((a, b) => b.tokensUsed - a.tokensUsed);
  return (
    <details className="live-models-bar" data-crew-unit>
      <summary data-crew-skip>
        <strong>{total(models)} {recorded ? "recorded tokens" : "tokens"}</strong>
        <span>{used.map((item) => <em key={item.id}>{item.model.split("/").pop()} <b>{item.tokensUsed.toLocaleString()}</b></em>)}</span>
        <small>Models</small>
      </summary>
      <div className="live-models-details" data-crew-skip><ModelGrid models={models} live /></div>
    </details>
  );
}

/** After a run: what each model it called used. */
export function ModelUsagePanel({ events, recorded }: { events: RunEvent[]; recorded: boolean }) {
  const models = useModelUsage(events, 0).filter((item) => item.tokensUsed > 0);
  if (!models.length) return null;
  return (
    <section className="live-models-strip" aria-label="Model usage" data-crew-unit>
      <div className="live-models-head"><strong>Model usage</strong><span>{total(models)} {recorded ? "recorded tokens, none used now" : "tokens"}</span></div>
      <ModelGrid models={models} live={false} />
    </section>
  );
}

function ModelGrid({ models, live }: { models: LiveModelUsage[]; live: boolean }) {
  if (!models.length) return <p className="live-models-empty">No model has been called yet.</p>;
  return (
    <ul className="live-models-grid">
      {models.map((item) => {
        const left = `${Number(item.rpmRemainingPct.toFixed(1))}%`;
        const tone = item.rpmRemainingPct <= 20 ? "is-critical" : item.rpmRemainingPct <= 50 ? "is-low" : "";
        return (
          <li key={item.id} className="live-model-card">
            <div className="live-model-top">
              <span className="live-model-name" title={`${item.provider}: ${item.model}`}>{item.model}</span>
              <span className="live-model-meta">{item.provider} · {item.tier}</span>
            </div>
            <div className="live-model-stats">
              <span className="live-model-tokens">{item.tokensUsed.toLocaleString()} tokens</span>
              {live && <span className={`live-model-rpm ${tone}`}>{item.rpmUsed}/{item.rpmLimit} RPM · {left} left</span>}
            </div>
            {live && <progress className={`live-model-progress ${tone}`} value={item.rpmRemainingPct} max={100} aria-label={`${item.model}: ${left} of its requests per minute left`} />}
          </li>
        );
      })}
    </ul>
  );
}
