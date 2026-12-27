export const STUDIO_ATTRIBUTION: Readonly<{
  name: string;
  version: string;
  author: string;
  github: string;
  githubHandle: string;
  githubUrl: string;
  repoUrl: string;
  license: string;
  competitionTag: string;
}>;

export const STAGES: readonly string[];
export const STAGE_LABELS: Record<string, string>;
export const DEFECT_CATEGORIES: readonly string[];
export const DEFECT_CATEGORY_LABELS: Record<string, string>;
export const PLUGIN_ACTIONS: ReadonlyArray<{ id: string; label: string }>;
export const PLUGIN_RPC_METHODS: ReadonlyArray<{ id: string; label: string }>;

export function normalizeVerdict(v: unknown): "PASS" | "FAIL" | "UNMEASURED";
export function combineVerdicts(...verdicts: Array<unknown>): "PASS" | "FAIL" | "UNMEASURED";
export function verdictLabel(v: unknown): string;
export function formatTokens(count: number): string;
export function formatCostCny(amount: number): string;
export function formatUsageSummary(usage: Record<string, any> | null | undefined): {
  totalText: string;
  inputText: string;
  cacheReadText: string;
  cacheWriteText: string;
  outputText: string;
  costText: string;
  budgetText: string;
  budgetStatus: string;
};

export function createInitialSessionState(): Record<string, any>;
export function hydrateFromSnapshot(state: Record<string, any>, snap: Record<string, any>): Record<string, any>;
export function applyStudioEvent(state: Record<string, any>, ev: Record<string, any>): Record<string, any>;

export class SseReconnectController {
  lastEventId: number;
  constructor(opts: {
    buildUrl: (lastId: number) => string;
    onEvent: (ev: Record<string, any>) => void;
    onStatus?: (status: string, info?: Record<string, any>) => void;
    maxDelayMs?: number;
    createSource?: ((url: string) => any) | null;
  });
  start(initialLastEventId?: number): void;
  stop(): void;
}
