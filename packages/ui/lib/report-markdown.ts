import type { BugReport, Evidence, Step } from "@/lib/generated/contracts";

/**
 * Copy-as-Markdown for a bug report.
 *
 * This deliberately mirrors `format_markdown`, `_format_step` and `_evidence_summary` in
 * `packages/agent/src/argus/agents/reporter.py`, the source of truth for the report format.
 * Keep the two in sync: the copied text for a report must equal the agent's own Markdown.
 */

/** Python's `repr()` for a string: single quotes unless the text holds only single quotes. */
function pyRepr(value: string): string {
  const quote = value.includes("'") && !value.includes('"') ? '"' : "'";
  let out = "";
  for (const char of value) {
    const code = char.codePointAt(0) ?? 0;
    if (char === "\\") out += "\\\\";
    else if (char === quote) out += `\\${char}`;
    else if (char === "\n") out += "\\n";
    else if (char === "\r") out += "\\r";
    else if (char === "\t") out += "\\t";
    else if (code < 0x20 || code === 0x7f) out += `\\x${code.toString(16).padStart(2, "0")}`;
    else out += char;
  }
  return `${quote}${out}${quote}`;
}

function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
}

/** Human wording for one reproduction step (same text as the Python reporter). */
export function formatStep(step: Step): string {
  const locator = step.locator ?? "";
  const value = step.value ?? "";
  switch (step.action) {
    case "goto":
      return `Navigate to ${value || locator}.`;
    case "click":
      return `Click ${locator || "the target control"}.`;
    case "fill":
      return `Enter ${pyRepr(value)} in ${locator || "the target field"}.`;
    case "hover":
      return `Move the pointer over ${locator || "the target control"}.`;
    case "assert":
      return `Verify that ${value || locator}.`;
    case "wait":
      return `Wait ${value || "for the page to settle"}.`;
    default:
      return `${`${capitalize(step.action)} ${locator} ${value}`.trim()}.`;
  }
}

export function evidenceSummary(evidence: Evidence): string {
  const items: string[] = [];
  if (evidence.trace_path) items.push(`trace: \`${evidence.trace_path}\``);
  const network = evidence.network ?? [];
  if (network.length) {
    const statuses = network
      .map((event) => `${event.method ?? "GET"} ${event.url} → ${event.status || "no response"}`)
      .join(", ");
    items.push(`network: ${statuses}`);
  }
  for (const event of evidence.console ?? []) items.push(`console: \`${event.message}\``);
  for (const path of evidence.screenshots ?? []) items.push(`screenshot: \`${path}\``);
  if (evidence.video_path) items.push(`video: \`${evidence.video_path}\``);
  if (evidence.dom_snapshot_after) items.push("DOM snapshot");
  return items.length ? items.join(", ") : "attached evidence bundle";
}

export function reportToMarkdown(report: BugReport): string {
  const lines = [`## [${report.severity}] ${report.title}`, "", "**Steps to reproduce:**"];
  const steps = report.steps ?? [];
  if (steps.length) steps.forEach((step, index) => lines.push(`${index + 1}. ${formatStep(step)}`));
  else lines.push("No reproduction steps captured.");
  const reproduction = report.evidence.reproduction;
  lines.push(
    "",
    `**Expected:** ${report.expected}`,
    `**Actual:** ${report.actual}`,
    `**Reproduction:** ${reproduction?.successes ?? 0}/${reproduction?.attempts ?? 0} in fresh browser contexts`,
    `**Evidence:** ${evidenceSummary(report.evidence)}`,
  );
  if (report.playwright_repro_path) lines.push(`**Playwright repro:** ${report.playwright_repro_path}`);
  return `${lines.join("\n")}\n`;
}
