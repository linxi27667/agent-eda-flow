/**
 * Honest 3-state verdict rollup & 4D token usage formatters.
 * Never promotes UNMEASURED or FAIL to PASS.
 */

export function normalizeVerdict(v) {
  const s = String(v || "UNMEASURED").toUpperCase();
  if (s === "PASS" || s === "FAIL" || s === "UNMEASURED") return s;
  return "UNMEASURED";
}

export function combineVerdicts(...verdicts) {
  const flat = verdicts.flat().filter((x) => x != null && x !== "").map(normalizeVerdict);
  if (flat.length === 0) return "UNMEASURED";
  if (flat.includes("FAIL")) return "FAIL";
  if (flat.includes("UNMEASURED")) return "UNMEASURED";
  return "PASS";
}

export function verdictLabel(v) {
  const n = normalizeVerdict(v);
  if (n === "PASS") return "通过";
  if (n === "FAIL") return "未通过";
  return "未测";
}

export function formatTokens(count) {
  const n = Number(count || 0);
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

export function formatCostCny(amount) {
  const n = Number(amount || 0);
  if (!Number.isFinite(n) || n <= 0) return "¥0.00";
  if (n < 0.01) return `¥${n.toFixed(4)}`;
  return `¥${n.toFixed(2)}`;
}

export function formatUsageSummary(usage) {
  const u = usage || {};
  const total = Number(u.total_tokens || 0);
  const cacheRead = Number(u.cache_read_tokens || 0);
  const cost = formatCostCny(u.estimated_cost_cny);
  const limit = Number(u.budget_limit_cny || 0);
  return {
    totalText: formatTokens(total),
    inputText: formatTokens(u.input_tokens),
    cacheReadText: formatTokens(cacheRead),
    cacheWriteText: formatTokens(u.cache_write_tokens),
    outputText: formatTokens(u.output_tokens),
    costText: cost,
    budgetText: limit > 0 ? `${cost} / ${formatCostCny(limit)}` : cost,
    budgetStatus: u.budget_status || "ok",
  };
}
