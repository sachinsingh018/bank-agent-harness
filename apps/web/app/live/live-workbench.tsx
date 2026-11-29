"use client";

// Interactive live AML investigation workbench.
// Streams real-time Server-Sent Events from POST /api/live/investigate, updates the money-flow
// graph as tools return data, displays deterministic code checks and the NVIDIA Nemotron
// second-opinion review, and handles daily quotas, VIP recruiter invite codes, and Turnstile.

import Link from "next/link";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type FormEvent,
} from "react";

import type { CheckOut, FlowEdge, FlowGraph } from "../../lib/api";
import {
  checkDefinition,
  checkLabel,
  confidenceSummary,
  formatSeconds,
  formatTime,
  formatUsd,
  reasonExplanation,
  reasonLabel,
  saysDescription,
  saysKind,
  saysLabel,
} from "../../lib/format";
import {
  fetchLiveQuota,
  streamLiveInvestigation,
  turnstileSiteKey,
} from "../../lib/live-client";
import {
  LiveApiError,
  type LiveCaseCardView,
  type LiveCheckerDoneEvent,
  type LiveCheckerStartedEvent,
  type LiveCompleteEvent,
  type LiveDossierLoadedEvent,
  type LiveEvent,
  type LiveFigureOut,
  type LiveStepEvent,
  type LiveVerifiersEvent,
  type QuotaStatus,
} from "../../lib/live-types";
import {
  PATTERN_DEFINITIONS,
  amountText,
  buildAccountAliases,
  buildTransferInfo,
  patternLabel,
  reviewFailureText,
  toolLabel,
  type TransferDisplayInfo,
} from "../../lib/replay";
import { FlowDiagram, edgeAmountsText } from "../_ui/flow";
import { CheckResult, Meter, ReviewerWord } from "../_ui/marks";
import { ModelMark } from "../_ui/model-badge";
import { InfoRef, Term } from "../_ui/term";
import styles from "./live.module.css";
import { TurnstileWidget } from "./turnstile-widget";

const LIVE_GLOSSARY = {
  fourEyes:
    "Dual-control banking rule: no automated system may close or escalate an alert alone; a human analyst must review and approve every decision.",
  auditLog:
    "Each event is inserted as an immutable row whose SHA-256 hash chains to the previous row, making tampering detectable.",
  groundTruth:
    "The answer-key table (transaction_labels) is blocked by a runtime SQL AST guard and static tests, so the agent can never peek at labels.",
};

const EMAIL_HREF = "mailto:sachinsingh018@gmail.com?subject=AML%20Alert%20Desk%20live%20demo";
const LINKEDIN_HREF = "https://www.linkedin.com/in/sac108";
const MAX_CHIPS = 10;
const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

function subscribeReducedMotion(onChange: () => void): () => void {
  const query = window.matchMedia(REDUCED_MOTION);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function useReducedMotion(): boolean {
  return useSyncExternalStore(
    subscribeReducedMotion,
    () => window.matchMedia(REDUCED_MOTION).matches,
    () => false,
  );
}

type RunPhase = "idle" | "running" | "complete" | "stopped" | "error";

interface RunErrorState {
  code: string;
  title: string;
  message: string;
  resetAt: string | null;
  isLimit: boolean;
}

interface LiveRunState {
  phase: RunPhase;
  alertId: string | null;
  makerProfile: string | null;
  reviewerProfile: string | null;
  includeReviewer: boolean;
  dossier: LiveDossierLoadedEvent | null;
  steps: LiveStepEvent[];
  makerVerifiers: LiveVerifiersEvent | null;
  reviewerVerifiers: LiveVerifiersEvent | null;
  checkerStarted: LiveCheckerStartedEvent | null;
  checkerDone: LiveCheckerDoneEvent | null;
  complete: LiveCompleteEvent | null;
  graph: FlowGraph | null;
  freshStep: number | undefined;
  error: RunErrorState | null;
}

function emptyRunState(): LiveRunState {
  return {
    phase: "idle",
    alertId: null,
    makerProfile: null,
    reviewerProfile: null,
    includeReviewer: true,
    dossier: null,
    steps: [],
    makerVerifiers: null,
    reviewerVerifiers: null,
    checkerStarted: null,
    checkerDone: null,
    complete: null,
    graph: null,
    freshStep: undefined,
    error: null,
  };
}

function formatMs(ms: number): string {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

function formatResetTime(iso: string | null): string {
  if (!iso) return "00:00 UTC";
  return formatTime(iso);
}

function describeError(err: unknown): RunErrorState {
  if (err instanceof LiveApiError) {
    if (err.code === "ip_limit") {
      return {
        code: err.code,
        title: "Daily live run limit reached",
        message: err.message,
        resetAt: err.resetAt,
        isLimit: true,
      };
    }
    if (err.code === "global_limit") {
      return {
        code: err.code,
        title: "Daily sandbox budget reached",
        message: err.message,
        resetAt: err.resetAt,
        isLimit: true,
      };
    }
    if (err.code === "busy") {
      return {
        code: err.code,
        title: "All live demo slots are busy",
        message: err.message,
        resetAt: null,
        isLimit: true,
      };
    }
    if (err.code === "turnstile_failed") {
      return {
        code: err.code,
        title: "Human verification required",
        message: err.message,
        resetAt: null,
        isLimit: false,
      };
    }
    if (err.status === 503 || err.status === 404 || err.status === 502) {
      return {
        code: err.code,
        title: "Live backend is currently offline",
        message:
          "The live streaming API is not reachable from this environment right now. You can still watch every recorded investigation step by step in the Case library.",
        resetAt: null,
        isLimit: false,
      };
    }
    return {
      code: err.code,
      title: "Live investigation could not start",
      message: err.message,
      resetAt: err.resetAt,
      isLimit: err.status === 429,
    };
  }
  return {
    code: "network_error",
    title: "Live backend is currently offline",
    message:
      "Could not reach /api/live/investigate. If you are previewing the static frontend locally without FastAPI running, browse the recorded cases in the Case library.",
    resetAt: null,
    isLimit: false,
  };
}

function txnsOf(graph: FlowGraph | null, edgeId: string | null): number[] {
  if (!graph || !edgeId) return [];
  return graph.edges.find((e: FlowEdge) => e.id === edgeId)?.txn_ids ?? [];
}

function maxGraphStep(graph: FlowGraph | null): number | undefined {
  if (!graph) return undefined;
  let max = 0;
  for (const n of graph.nodes) if (n.step > max) max = n.step;
  for (const e of graph.edges) if (e.step > max) max = e.step;
  return max > 0 ? max : undefined;
}

function formatFigureKind(fig: LiveFigureOut): string {
  if (fig.kind === "count") return "Transfer count";
  if (fig.kind === "sum") {
    return fig.side ? `Sum (${fig.side})` : "Sum";
  }
  return fig.kind;
}

function formatFigureValue(fig: LiveFigureOut): string {
  if (fig.currency) return amountText(fig.value, fig.currency);
  return fig.value;
}

function ChecksList({ checks }: { checks: CheckOut[] }) {
  return (
    <ul className="checks">
      {checks.map((c) => {
        const label = checkLabel(c.name);
        const def = checkDefinition(c.name);
        return (
          <li key={c.name}>
            <span>{def ? <Term definition={def}>{label}</Term> : label}</span>
            <CheckResult passed={c.passed} />
            {c.errors.length > 0 && (
              <span className="errors">
                <ul>
                  {c.errors.map((e, i) => (
                    <li key={i}>{e}</li>
                  ))}
                </ul>
              </span>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function LiveTxnChips({
  ids,
  label,
  transferInfo,
  fromBoard,
  pinnedTxn,
  onHover,
  onPin,
}: {
  ids: number[];
  label: string;
  transferInfo: ReadonlyMap<number, TransferDisplayInfo>;
  fromBoard: ReadonlySet<number>;
  pinnedTxn: number | null;
  onHover: (ids: number[] | null) => void;
  onPin: (id: number | null) => void;
}) {
  if (ids.length === 0) return null;
  const shown = ids.slice(0, MAX_CHIPS);
  return (
    <ul className={styles.chipRow} aria-label={label}>
      {shown.map((id, idx) => {
        const meta = transferInfo.get(id);
        const text = meta?.label ?? `Transfer ${idx + 1}`;
        const detail = meta?.detail ?? `Transfer ID ${id}`;
        return (
          <li key={id} className={styles.chipItem}>
            <button
              type="button"
              className={`${styles.txnChip}${fromBoard.has(id) ? ` ${styles.txnChipLit}` : ""}`}
              aria-pressed={pinnedTxn === id}
              onMouseEnter={() => onHover([id])}
              onMouseLeave={() => onHover(null)}
              onFocus={() => onHover([id])}
              onBlur={() => onHover(null)}
              onClick={() => onPin(pinnedTxn === id ? null : id)}
            >
              {text}
            </button>
            <InfoRef
              label={null}
              detail={detail}
              labelAria={`Show raw transfer ID for ${text}`}
            />
          </li>
        );
      })}
      {ids.length > shown.length && (
        <li className="meta">and {ids.length - shown.length} more</li>
      )}
    </ul>
  );
}

export function LiveWorkbench({ cases }: { cases: LiveCaseCardView[] }) {
  const reducedMotion = useReducedMotion();
  const [selectedId, setSelectedId] = useState<string>(cases[0]?.alert_id ?? "");
  const [includeReviewer, setIncludeReviewer] = useState<boolean>(true);
  const [inviteOpen, setInviteOpen] = useState<boolean>(false);
  const [inviteInput, setInviteInput] = useState<string>("");
  const [activeInvite, setActiveInvite] = useState<string>("");
  const [inviteNotice, setInviteNotice] = useState<string | null>(null);

  const [quota, setQuota] = useState<QuotaStatus | null>(null);
  const [quotaState, setQuotaState] = useState<"loading" | "ready" | "offline">("loading");
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
  const [turnstileResetKey, setTurnstileResetKey] = useState<number>(0);

  const [run, setRun] = useState<LiveRunState>(emptyRunState);
  const [elapsedMs, setElapsedMs] = useState<number>(0);
  const [selectedClaim, setSelectedClaim] = useState<number | null>(null);
  const [hoverTxns, setHoverTxns] = useState<number[] | null>(null);
  const [pinnedTxn, setPinnedTxn] = useState<number | null>(null);
  const [focusEdge, setFocusEdge] = useState<string | null>(null);
  const [pinnedEdge, setPinnedEdge] = useState<string | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const startedAtRef = useRef<number | null>(null);
  const canvasRef = useRef<HTMLElement | null>(null);

  const siteKey = turnstileSiteKey();

  const selectedCase = useMemo(
    () => cases.find((c) => c.alert_id === selectedId) ?? cases[0] ?? null,
    [cases, selectedId],
  );

  const refreshQuota = useCallback(async (inviteCode: string) => {
    setQuotaState("loading");
    try {
      const status = await fetchLiveQuota(inviteCode || null);
      setQuota(status);
      setQuotaState("ready");
      if (inviteCode.trim()) {
        setInviteNotice(
          status.is_vip
            ? `VIP recruiter access active (${status.remaining_today} of ${status.daily_limit} runs left today).`
            : "Code was not recognized as an active VIP pass. Standard daily quota applies.",
        );
      } else {
        setInviteNotice(null);
      }
    } catch {
      setQuota(null);
      setQuotaState("offline");
      if (inviteCode.trim()) {
        setInviteNotice("Could not verify code because the live backend is offline.");
      }
    }
  }, []);

  // Read optional ?invite=, ?code=, and ?alert= URL params once on mount, then load quota.
  useEffect(() => {
    let cancelled = false;
    const params =
      typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
    const fromUrl = (params?.get("invite") ?? params?.get("code") ?? "").trim();
    const alertParam = (params?.get("alert") ?? "").trim();
    const validAlert =
      alertParam && cases.some((c) => c.alert_id === alertParam) ? alertParam : null;

    void (async () => {
      try {
        const status = await fetchLiveQuota(fromUrl || null);
        if (cancelled) return;
        if (validAlert) setSelectedId(validAlert);
        if (fromUrl) {
          setInviteInput(fromUrl);
          setActiveInvite(fromUrl);
          setInviteOpen(true);
          setInviteNotice(
            status.is_vip
              ? `VIP recruiter access active (${status.remaining_today} of ${status.daily_limit} runs left today).`
              : "Code was not recognized as an active VIP pass. Standard daily quota applies.",
          );
        }
        setQuota(status);
        setQuotaState("ready");
      } catch {
        if (cancelled) return;
        if (validAlert) setSelectedId(validAlert);
        if (fromUrl) {
          setInviteInput(fromUrl);
          setActiveInvite(fromUrl);
          setInviteOpen(true);
          setInviteNotice("Could not verify code because the live backend is offline.");
        }
        setQuota(null);
        setQuotaState("offline");
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [cases]);

  // Live elapsed timer while streaming.
  useEffect(() => {
    if (run.phase !== "running") return;
    const id = window.setInterval(() => {
      if (startedAtRef.current !== null) {
        setElapsedMs(Date.now() - startedAtRef.current);
      }
    }, 100);
    return () => window.clearInterval(id);
  }, [run.phase]);

  // Abort any in-flight SSE stream if the user leaves the page.
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const handleApplyInvite = (event: FormEvent) => {
    event.preventDefault();
    const cleaned = inviteInput.trim();
    setActiveInvite(cleaned);
    void refreshQuota(cleaned);
  };

  const handleClearInvite = () => {
    setInviteInput("");
    setActiveInvite("");
    setInviteNotice(null);
    void refreshQuota("");
  };

  const handleEvent = useCallback((event: LiveEvent) => {
    setRun((prev) => {
      switch (event.type) {
        case "started":
          return {
            ...prev,
            makerProfile: event.maker_profile,
            reviewerProfile: event.reviewer_profile,
          };
        case "dossier_loaded":
          return {
            ...prev,
            dossier: event,
            graph: event.graph,
            freshStep: maxGraphStep(event.graph),
          };
        case "step":
          return {
            ...prev,
            steps: [...prev.steps, event],
            graph: event.graph,
            freshStep: maxGraphStep(event.graph),
          };
        case "verifiers":
          return event.phase === "maker"
            ? { ...prev, makerVerifiers: event }
            : { ...prev, reviewerVerifiers: event };
        case "checker_started":
          return { ...prev, checkerStarted: event };
        case "checker_done":
          return { ...prev, checkerDone: event };
        case "complete":
          return {
            ...prev,
            phase: "complete",
            complete: event,
            graph: event.graph,
            freshStep: undefined,
          };
        case "error":
          return {
            ...prev,
            phase: "error",
            error: {
              code: event.code,
              title: "Investigation stopped early",
              message: event.message,
              resetAt: null,
              isLimit: false,
            },
          };
      }
    });
  }, []);

  const handleStop = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setRun((prev) => (prev.phase === "running" ? { ...prev, phase: "stopped" } : prev));
  };

  const handleRun = async () => {
    if (!selectedCase || run.phase === "running") return;

    const needsTurnstile = Boolean(quota?.turnstile_required && siteKey);
    if (needsTurnstile && !turnstileToken) {
      setRun((prev) => ({
        ...prev,
        phase: "error",
        error: {
          code: "turnstile_missing",
          title: "Complete the verification check first",
          message: "Please complete the human verification check before starting a live run.",
          resetAt: null,
          isLimit: false,
        },
      }));
      return;
    }

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    startedAtRef.current = Date.now();
    setElapsedMs(0);
    setSelectedClaim(null);
    setHoverTxns(null);
    setPinnedTxn(null);
    setFocusEdge(null);
    setPinnedEdge(null);

    setRun({
      ...emptyRunState(),
      phase: "running",
      alertId: selectedCase.alert_id,
      includeReviewer,
      graph: selectedCase.preview_graph,
    });

    // Smoothly bring the live canvas into view on mobile or smaller viewports.
    window.requestAnimationFrame(() => {
      canvasRef.current?.scrollIntoView({
        behavior: reducedMotion ? "auto" : "smooth",
        block: "start",
      });
    });

    let sawTerminalEvent = false;

    try {
      await streamLiveInvestigation(
        {
          alertId: selectedCase.alert_id,
          includeReviewer,
          inviteCode: activeInvite || null,
          turnstileToken: needsTurnstile ? turnstileToken : null,
        },
        {
          onQuotaHeaders: ({ remainingToday, resetAt }) => {
            setQuota((prev) =>
              prev
                ? {
                    ...prev,
                    remaining_today: remainingToday ?? prev.remaining_today,
                    reset_at: resetAt ?? prev.reset_at,
                  }
                : prev,
            );
          },
          onEvent: (event) => {
            if (event.type === "complete" || event.type === "error") {
              sawTerminalEvent = true;
            }
            handleEvent(event);
          },
        },
        controller.signal,
      );

      if (!sawTerminalEvent && !controller.signal.aborted) {
        setRun((prev) =>
          prev.phase === "running"
            ? {
                ...prev,
                phase: "error",
                error: {
                  code: "stream_ended",
                  title: "Stream closed before completion",
                  message:
                    "The connection closed before the final recommendation arrived. Your quota slot is refunded automatically when no model output completes.",
                  resetAt: null,
                  isLimit: false,
                },
              }
            : prev,
        );
      }
    } catch (err) {
      if (controller.signal.aborted) {
        return;
      }
      const described = describeError(err);
      setRun((prev) => ({
        ...prev,
        phase: "error",
        error: described,
      }));
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      if (startedAtRef.current !== null) {
        setElapsedMs(Date.now() - startedAtRef.current);
      }
      if (needsTurnstile) {
        setTurnstileResetKey((n) => n + 1);
      }
      void refreshQuota(activeInvite);
    }
  };

  const isRunning = run.phase === "running";
  const quotaExhausted =
    quotaState === "ready" &&
    quota !== null &&
    (quota.remaining_today <= 0 || quota.global_remaining <= 0);
  const needsTurnstileWidget = Boolean(quota?.turnstile_required && siteKey);
  const runDisabled =
    isRunning ||
    !selectedCase ||
    quotaExhausted ||
    (needsTurnstileWidget && !turnstileToken);

  const activeGraph = run.graph ?? selectedCase?.preview_graph ?? null;
  const accountAliases = useMemo(
    () => (activeGraph ? buildAccountAliases(activeGraph.nodes) : new Map<string, string>()),
    [activeGraph],
  );
  const transferInfo = useMemo(
    () =>
      activeGraph
        ? buildTransferInfo(activeGraph, accountAliases)
        : new Map<number, TransferDisplayInfo>(),
    [activeGraph, accountAliases],
  );
  const activeCase =
    cases.find((c) => c.alert_id === (run.alertId ?? selectedId)) ?? selectedCase;
  const boardEdge = focusEdge ?? pinnedEdge;
  const fromBoard = useMemo(
    () => new Set(txnsOf(activeGraph, boardEdge)),
    [activeGraph, boardEdge],
  );
  const shownEdge = boardEdge ? activeGraph?.edges.find((e) => e.id === boardEdge) : undefined;

  const claims = run.complete?.claims ?? [];
  const lastStepTxns =
    run.steps.length > 0 ? run.steps[run.steps.length - 1]?.txn_ids ?? [] : [];
  const highlightTxns =
    hoverTxns ??
    (pinnedTxn !== null
      ? [pinnedTxn]
      : selectedClaim !== null && claims[selectedClaim]
        ? claims[selectedClaim].txn_ids
        : run.phase === "running"
          ? lastStepTxns
          : []);

  // Derive pipeline stage status.
  const stageDossier = run.dossier
    ? "done"
    : isRunning
      ? "active"
      : "idle";
  const stageMaker = run.makerVerifiers || run.complete
    ? "done"
    : run.dossier && isRunning
      ? "active"
      : "idle";
  const stageChecks = run.makerVerifiers
    ? run.makerVerifiers.passed
      ? "done"
      : "warn"
    : run.complete
      ? "done"
      : "idle";
  const stageChecker = !run.includeReviewer
    ? "idle"
    : run.checkerDone
      ? run.checkerDone.fallback_used || run.checkerDone.verdict === "reject"
        ? "warn"
        : "done"
      : run.checkerStarted
        ? "active"
        : "idle";

  const verdictKind = run.complete
    ? saysKind(run.complete.recommendation, run.complete.status)
    : null;

  const quotaPillClass =
    quotaState === "offline"
      ? styles.quotaPill
      : quotaExhausted
        ? `${styles.quotaPill} ${styles.quotaPillWarn}`
        : quota?.is_vip
          ? `${styles.quotaPill} ${styles.quotaPillVip}`
          : `${styles.quotaPill} ${styles.quotaPillReady}`;

  const quotaText =
    quotaState === "loading"
      ? "Checking live quota..."
      : quotaState === "offline"
        ? "Live API offline (browse recorded replays)"
        : quota?.global_remaining === 0
          ? `Global daily cap reached (resets ${formatResetTime(quota.reset_at)})`
          : quota?.remaining_today === 0
            ? `0 of ${quota.daily_limit} runs left today (resets ${formatResetTime(quota.reset_at)})`
            : quota?.is_vip
              ? `VIP pass: ${quota.remaining_today} of ${quota.daily_limit} live runs left today`
              : `${quota?.remaining_today ?? 1} of ${quota?.daily_limit ?? 1} live run${(quota?.daily_limit ?? 1) === 1 ? "" : "s"} available today`;

  return (
    <div className={styles.page}>
      <section className={styles.controlStrip} aria-label="Live sandbox controls">
        <div className={styles.controlTop}>
          <div className={styles.comboGroup}>
            <span className={styles.comboPill}>
              <ModelMark tag="deepseek" size={15} />
              <span>DeepSeek</span>
              <span className={styles.comboRole}>Investigator</span>
            </span>
            <span className={styles.comboPlus} aria-hidden="true">
              +
            </span>
            <span className={styles.comboPill}>
              <ModelMark tag="nemotron" size={15} />
              <span>NVIDIA Nemotron</span>
              <span className={styles.comboRole}>Second-opinion checker</span>
            </span>
          </div>

          <div className={quotaPillClass} role="status" aria-live="polite" data-testid="quota-pill">
            <span
              className={`${styles.quotaDot} ${
                quotaState === "offline"
                  ? styles.quotaDotMuted
                  : quotaExhausted
                    ? styles.quotaDotWarn
                    : ""
              }`}
              aria-hidden="true"
            />
            <span>{quotaText}</span>
          </div>
        </div>

        <div className={styles.controlBottom}>
          <label className={styles.toggleLabel}>
            <input
              type="checkbox"
              checked={includeReviewer}
              disabled={isRunning}
              onChange={(e) => setIncludeReviewer(e.target.checked)}
            />
            <span>
              Include NVIDIA Nemotron second-opinion review on close recommendations
            </span>
          </label>

          <button
            type="button"
            className={styles.inviteToggle}
            aria-expanded={inviteOpen}
            onClick={() => setInviteOpen((open) => !open)}
          >
            {activeInvite ? "Recruiter invite code active" : "Have a recruiter invite code?"}
          </button>
        </div>

        {inviteOpen && (
          <form className={styles.inviteForm} onSubmit={handleApplyInvite}>
            <label htmlFor="live-invite-code" className="sr-only">
              Recruiter invite code
            </label>
            <input
              id="live-invite-code"
              type="text"
              className={styles.inviteInput}
              placeholder="Enter VIP invite code"
              value={inviteInput}
              maxLength={64}
              autoComplete="off"
              spellCheck={false}
              disabled={isRunning}
              onChange={(e) => setInviteInput(e.target.value)}
            />
            <button type="submit" className={styles.inviteButton} disabled={isRunning}>
              Apply code
            </button>
            {activeInvite && (
              <button
                type="button"
                className={styles.inviteClear}
                disabled={isRunning}
                onClick={handleClearInvite}
              >
                Clear
              </button>
            )}
            {inviteNotice && (
              <p
                className={`${styles.inviteFeedback} ${
                  quota?.is_vip ? styles.inviteFeedbackOk : ""
                }`}
                role="status"
              >
                {inviteNotice}
              </p>
            )}
          </form>
        )}
      </section>

      <section className={styles.pickerSection} aria-labelledby="picker-title">
        <div className={styles.pickerHead}>
          <h2 id="picker-title">1. Pick a synthetic alert to investigate</h2>
          <span className="meta">
            {cases.length} curated alerts, read-only database tools,{" "}
            <Term definition={LIVE_GLOSSARY.groundTruth}>zero ground-truth leakage</Term>
          </span>
        </div>

        <ul className={styles.caseGrid} aria-label="Curated live demo alerts">
          {cases.map((card) => {
            const selected = card.alert_id === selectedId;
            return (
              <li key={card.alert_id}>
                <button
                  type="button"
                  className={`${styles.caseCard} ${selected ? styles.caseCardSelected : ""}`}
                  aria-pressed={selected}
                  disabled={isRunning}
                  data-alert-id={card.alert_id}
                  onClick={() => setSelectedId(card.alert_id)}
                >
                  <div className={styles.caseTop}>
                    <span className={styles.patternTag}>{patternLabel(card.detector)}</span>
                    {selected && <span className={styles.selectedTag}>Selected</span>}
                  </div>
                  <p className={styles.casePatternDesc}>{card.detector_label}</p>
                  <div className={styles.caseVisual} aria-hidden="true">
                    {card.preview_graph ? (
                      <FlowDiagram
                        graph={card.preview_graph}
                        variant="card"
                        label={`${patternLabel(card.detector)} money flow preview`}
                      />
                    ) : (
                      <span className="meta">{card.anchor}</span>
                    )}
                  </div>
                  <p className={styles.caseId}>{card.alert_id}</p>
                  <p className={styles.caseSummary}>{card.summary}</p>
                  <p className={styles.caseMeta}>
                    <span>{card.txn_count} transfers</span>
                    <span>{card.account_count} accounts</span>
                    <span>Flagged {card.anchor}</span>
                  </p>
                </button>
              </li>
            );
          })}
        </ul>
      </section>

      <section className={styles.launchBar} aria-label="Launch live investigation">
        <div className={styles.launchSummary}>
          <p className={styles.launchTitle}>
            {selectedCase ? (
              <>
                {PATTERN_DEFINITIONS[selectedCase.detector] ? (
                  <Term definition={PATTERN_DEFINITIONS[selectedCase.detector]}>
                    {patternLabel(selectedCase.detector)}
                  </Term>
                ) : (
                  patternLabel(selectedCase.detector)
                )}{" "}
                ({selectedCase.alert_id})
              </>
            ) : (
              "Select an alert above"
            )}
          </p>
          <p className={styles.launchSub}>
            {selectedCase
              ? `${selectedCase.detector_label}. ${selectedCase.txn_count} transfers across ${selectedCase.account_count} accounts. Runs read-only SQL tools, deterministic Python checks, and${
                  includeReviewer
                    ? " NVIDIA Nemotron review on close recommendations."
                    : " no second-opinion review."
                }`
              : "Choose any of the curated synthetic bank alerts."}
          </p>
        </div>

        <div className={styles.launchActions}>
          {(isRunning || elapsedMs > 0) && (
            <span className={styles.timerPill} aria-live="off">
              {isRunning && <span className={styles.pulseDot} aria-hidden="true" />}
              <span>{formatSeconds(run.complete?.wall_ms ?? elapsedMs)}</span>
            </span>
          )}

          {isRunning ? (
            <button type="button" className={styles.stopButton} onClick={handleStop}>
              Stop investigation
            </button>
          ) : (
            <button
              type="button"
              className={styles.runButton}
              disabled={runDisabled}
              onClick={() => void handleRun()}
            >
              Run live investigation
            </button>
          )}
        </div>

        {needsTurnstileWidget && siteKey && (
          <div className={styles.turnstileWrap}>
            <TurnstileWidget
              siteKey={siteKey}
              resetKey={turnstileResetKey}
              onToken={setTurnstileToken}
            />
          </div>
        )}
      </section>

      {(run.error || quotaExhausted) && (
        <section
          className={`${styles.callout} ${run.error && !run.error.isLimit ? styles.calloutError : ""}`}
          role="alert"
          data-testid="live-callout"
        >
          <p className={styles.calloutTitle}>
            {run.error
              ? run.error.title
              : quota?.global_remaining === 0
                ? "Today's shared sandbox budget has been reached"
                : "You have used today's live run"}
          </p>
          <p className={styles.calloutBody}>
            {run.error
              ? run.error.message
              : "To protect OpenRouter API spend, public visitors get one live run per day. Every recorded investigation is available immediately in the Case library, or reach out for a VIP recruiter invite code."}
            {(run.error?.resetAt || (quotaExhausted && quota?.reset_at)) && (
              <>
                {" "}
                Quota resets at{" "}
                <strong>
                  {formatResetTime(run.error?.resetAt ?? quota?.reset_at ?? null)}
                </strong>
                .
              </>
            )}
          </p>
          <div className={styles.calloutActions}>
            <Link href="/watch">Browse recorded replays</Link>
            {selectedCase?.recorded_run_id && (
              <Link href={`/watch/${encodeURIComponent(selectedCase.recorded_run_id)}`}>
                Watch recorded replay of {selectedCase.alert_id}
              </Link>
            )}
            <a href={EMAIL_HREF}>Email Sachin for VIP code</a>
            <a href={LINKEDIN_HREF} rel="noopener noreferrer">
              Message on LinkedIn
            </a>
          </div>
        </section>
      )}

      <section
        ref={canvasRef}
        aria-label="Live investigation stream"
        className={styles.canvasSection}
      >
        <ol className={styles.stages} aria-label="Pipeline stages">
          <li
            className={`${styles.stage} ${
              stageDossier === "done"
                ? styles.stageDone
                : stageDossier === "active"
                  ? styles.stageActive
                  : ""
            }`}
          >
            <span className={styles.stageNum}>1</span>
            <span className={styles.stageText}>
              <span>Prefetch case dossier</span>
              <span className={styles.stageSub}>
                {run.dossier
                  ? `${run.dossier.seen_txn_count} transfers loaded`
                  : "Alert, account & counterparties"}
              </span>
            </span>
          </li>

          <li
            className={`${styles.stage} ${
              stageMaker === "done"
                ? styles.stageDone
                : stageMaker === "active"
                  ? styles.stageActive
                  : ""
            }`}
          >
            <span className={styles.stageNum}>2</span>
            <span className={styles.stageText}>
              <span>DeepSeek investigates</span>
              <span className={styles.stageSub}>
                {run.steps.length > 0
                  ? `${run.steps.filter((s) => s.kind === "tool_call").length} read-only tool calls`
                  : "Queries ledger tools"}
              </span>
            </span>
          </li>

          <li
            className={`${styles.stage} ${
              stageChecks === "done"
                ? styles.stageDone
                : stageChecks === "warn"
                  ? styles.stageWarn
                  : ""
            }`}
          >
            <span className={styles.stageNum}>3</span>
            <span className={styles.stageText}>
              <span>Deterministic code checks</span>
              <span className={styles.stageSub}>
                {run.makerVerifiers
                  ? run.makerVerifiers.passed
                    ? `${run.makerVerifiers.checks.length} checks passed`
                    : "Issue flagged"
                  : "Citations, math & scope"}
              </span>
            </span>
          </li>

          <li
            className={`${styles.stage} ${
              stageChecker === "done"
                ? styles.stageDone
                : stageChecker === "active"
                  ? styles.stageActive
                  : stageChecker === "warn"
                    ? styles.stageWarn
                    : ""
            }`}
          >
            <span className={styles.stageNum}>4</span>
            <span className={styles.stageText}>
              <span>Nemotron second check</span>
              <span className={styles.stageSub}>
                {!run.includeReviewer
                  ? "Skipped by toggle"
                  : run.checkerDone
                    ? run.checkerDone.fallback_used
                      ? "Fallback preserved"
                      : run.checkerDone.verdict === "approve"
                        ? "Approved"
                        : run.checkerDone.verdict === "reject"
                          ? "Rejected"
                          : "Complete"
                    : run.checkerStarted
                      ? "Reviewing close..."
                      : "Checks close verdicts"}
              </span>
            </span>
          </li>
        </ol>

        <div className={styles.canvasGrid}>
          <div className={styles.streamCol}>
            <div className={styles.streamCard}>
              <h2>2. Live investigation trace</h2>
              <p className="meta">
                Every tool call, transfer lookup, and deterministic check streams as it happens.
                Step labels are rendered by code from tool records, never freeform model prose.
              </p>

              {run.phase === "idle" ? (
                <div className={styles.waitingRow} style={{ marginTop: "0.75rem" }}>
                  <span>
                    Choose an alert above and press <strong>Run live investigation</strong> to
                    watch DeepSeek query the synthetic bank ledger in real time.
                  </span>
                </div>
              ) : (
                <ol className={styles.stepList} aria-live="polite" data-testid="live-steps">
                  {run.dossier && (
                    <li className={`${styles.stepItem} ${styles.stepItemDossier}`}>
                      <div className={styles.stepHead}>
                        <span className={styles.stepTitle}>Case dossier prefetched</span>
                        <span className={styles.stepBadges}>
                          <span className={styles.stepToolLabel}>
                            {toolLabel("prefetch_case_dossier")}
                          </span>
                          <code className={styles.stepTool}>prefetch_case_dossier</code>
                          <span>{run.dossier.seen_txn_count} transfers</span>
                        </span>
                      </div>
                      <p className={styles.stepExplain}>
                        Loaded the triggering alert, monitoring rule thresholds, flagged account
                        summary, and direct counterparties in one read-only SQL pass before the
                        first model turn.
                      </p>
                    </li>
                  )}

                  {run.steps.map((step) => (
                    <li
                      key={`${step.index}-${step.kind}-${step.tool}`}
                      className={`${styles.stepItem} ${
                        step.phase === "reviewer"
                          ? styles.stepItemReviewer
                          : styles.stepItemMaker
                      }`}
                    >
                      <div className={styles.stepHead}>
                        <span className={styles.stepTitle}>{step.title}</span>
                        <span className={styles.stepBadges}>
                          <span>{step.phase === "reviewer" ? "Nemotron" : "DeepSeek"}</span>
                          <span className={styles.stepToolLabel}>{toolLabel(step.tool)}</span>
                          <code className={styles.stepTool}>{step.tool}</code>
                          {step.duration_ms !== null && (
                            <span>{formatMs(step.duration_ms)}</span>
                          )}
                        </span>
                      </div>
                      <p
                        className={`${styles.stepExplain}${
                          step.ok === false ? " word-failed" : ""
                        }`}
                      >
                        {step.explanation}
                      </p>
                      <LiveTxnChips
                        ids={step.txn_ids}
                        label="Transfers in this step"
                        transferInfo={transferInfo}
                        fromBoard={fromBoard}
                        pinnedTxn={pinnedTxn}
                        onHover={setHoverTxns}
                        onPin={setPinnedTxn}
                      />
                    </li>
                  ))}

                  {isRunning && (
                    <li className={styles.waitingRow}>
                      <span className={styles.pulseDot} aria-hidden="true" />
                      <span>
                        {run.checkerStarted
                          ? "NVIDIA Nemotron is reviewing the close recommendation..."
                          : run.dossier
                            ? "DeepSeek is analyzing the evidence and deciding its next step..."
                            : "Connecting and prefetching the read-only case dossier..."}
                      </span>
                    </li>
                  )}

                  {run.phase === "stopped" && (
                    <li className={styles.waitingRow}>
                      <span>Investigation stopped by visitor. No data was modified.</span>
                    </li>
                  )}
                </ol>
              )}
            </div>

            {(run.makerVerifiers || (run.complete && run.complete.verifiers.length > 0)) && (
              <div className={styles.streamCard} data-testid="live-verifiers">
                <h3>Deterministic code verifiers</h3>
                <p className="meta">
                  Plain Python verifies every cited transfer ID, amount, and sum against the
                  stored ledger before a human sees the answer.
                </p>
                <ChecksList
                  checks={run.makerVerifiers?.checks ?? run.complete?.verifiers ?? []}
                />
              </div>
            )}

            {(run.checkerStarted || run.checkerDone || run.complete?.review) && (
              <div className={styles.checkerCard} data-testid="live-checker">
                <div className={styles.checkerHead}>
                  <h3 className={styles.checkerTitle}>
                    <ModelMark tag="nemotron" size={16} />
                    <span>NVIDIA Nemotron second-opinion checker</span>
                  </h3>
                  {run.checkerDone ? (
                    <ReviewerWord
                      verdict={
                        run.checkerDone.verdict ??
                        (run.checkerDone.fallback_used ? "failed" : null)
                      }
                    />
                  ) : run.complete?.review ? (
                    <ReviewerWord
                      verdict={
                        run.complete.review.verdict ??
                        (run.complete.review.fallback_used ? "failed" : null)
                      }
                    />
                  ) : (
                    <span className="meta">Reviewing...</span>
                  )}
                </div>

                {(() => {
                  const review = run.checkerDone ?? run.complete?.review;
                  if (!review) {
                    return (
                      <p className="meta">
                        Independent second-opinion model checking DeepSeek&apos;s close
                        recommendation against the prefetched dossier to catch missed laundering
                        signals.
                      </p>
                    );
                  }
                  return (
                    <>
                      <p className="meta">
                        Independent second-opinion check run whenever DeepSeek recommends closing
                        an alert. If it rejects, the case routes straight to a human analyst.
                      </p>
                      {review.fallback_used && (
                        <p className="meta">
                          Second-opinion model hit a transient error (
                          {reviewFailureText(review.failure_reason)}). Because deterministic code
                          checks passed, DeepSeek&apos;s verified recommendation was preserved for
                          human review.
                        </p>
                      )}
                      {!review.fallback_used && review.failure_reason && !review.verdict && (
                        <p className="word-failed">
                          {reviewFailureText(review.failure_reason)}
                        </p>
                      )}
                      {review.reasons.length > 0 && (
                        <div>
                          <p className="meta">Reasons</p>
                          <ul className={styles.bulletList}>
                            {review.reasons.map((r, i) => (
                              <li key={i}>{r}</li>
                            ))}
                          </ul>
                        </div>
                      )}
                      {review.concerns.length > 0 && (
                        <div>
                          <p className="meta">Concerns raised</p>
                          <ul className={`${styles.bulletList} problems`}>
                            {review.concerns.map((c, i) => (
                              <li key={i}>{c}</li>
                            ))}
                          </ul>
                        </div>
                      )}
                      {review.wall_ms > 0 && (
                        <p className="meta">
                          Reviewer latency: {formatMs(review.wall_ms)}
                          {review.confidence !== null
                            ? `, confidence ${review.confidence.toFixed(2)}`
                            : ""}
                        </p>
                      )}
                    </>
                  );
                })()}
              </div>
            )}

            {run.complete && (
              <section
                className={styles.streamCard}
                aria-labelledby="live-findings-title"
                data-testid="live-findings"
              >
                <h2 id="live-findings-title">Findings and cited evidence</h2>
                {run.complete.typology && (
                  <p className="meta">
                    Classified typology:{" "}
                    <strong>
                      {run.complete.typology === "NONE" ? (
                        "NONE (no money laundering pattern detected)"
                      ) : PATTERN_DEFINITIONS[run.complete.typology] ? (
                        <Term definition={PATTERN_DEFINITIONS[run.complete.typology]}>
                          {run.complete.typology}
                        </Term>
                      ) : (
                        run.complete.typology
                      )}
                    </strong>
                  </p>
                )}
                {run.complete.narrative && (
                  <p className="prose">{run.complete.narrative}</p>
                )}

                {run.complete.claims.length > 0 && (
                  <>
                    <h3>Claims backed by cited transfers</h3>
                    <ol className="replay-claims">
                      {run.complete.claims.map((c, i) => (
                        <li key={i}>
                          <button
                            type="button"
                            className="claim-button"
                            aria-pressed={selectedClaim === i}
                            onClick={() => setSelectedClaim(selectedClaim === i ? null : i)}
                          >
                            <span className="statement">{c.statement}</span>
                            <span className="meta">
                              {selectedClaim === i
                                ? "Shown in the network"
                                : "Show in the network"}
                              : {c.txn_ids.length} transfer{c.txn_ids.length === 1 ? "" : "s"} cited
                            </span>
                          </button>
                          <LiveTxnChips
                            ids={c.txn_ids}
                            label={`Transfers cited by claim ${i + 1}`}
                            transferInfo={transferInfo}
                            fromBoard={fromBoard}
                            pinnedTxn={pinnedTxn}
                            onHover={setHoverTxns}
                            onPin={setPinnedTxn}
                          />
                        </li>
                      ))}
                    </ol>
                  </>
                )}

                {run.complete.figures.length > 0 && (
                  <>
                    <h3>Verified figures</h3>
                    <p className="meta">
                      Every sum and count below was recalculated in Python directly from the cited
                      transfers in Postgres.
                    </p>
                    <table className={styles.figureTable}>
                      <thead>
                        <tr>
                          <th>Metric</th>
                          <th>Verified value</th>
                          <th>Transfers</th>
                        </tr>
                      </thead>
                      <tbody>
                        {run.complete.figures.map((fig, i) => (
                          <tr key={i}>
                            <td>{formatFigureKind(fig)}</td>
                            <td>{formatFigureValue(fig)}</td>
                            <td>
                              {fig.txn_ids.length} transfer{fig.txn_ids.length === 1 ? "" : "s"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </>
                )}

                <dl className={styles.telemetryGrid} aria-label="Run telemetry">
                  <div className={styles.telemetryItem}>
                    <dt>Total time</dt>
                    <dd>{formatSeconds(run.complete.wall_ms)}</dd>
                  </div>
                  <div className={styles.telemetryItem}>
                    <dt>Tool calls</dt>
                    <dd>{run.complete.tool_steps}</dd>
                  </div>
                  <div className={styles.telemetryItem}>
                    <dt>Tokens</dt>
                    <dd
                      title={`${run.complete.input_tokens.toLocaleString("en-US")} input, ${run.complete.output_tokens.toLocaleString("en-US")} output`}
                    >
                      {(run.complete.input_tokens + run.complete.output_tokens).toLocaleString(
                        "en-US",
                      )}
                    </dd>
                  </div>
                  <div className={styles.telemetryItem}>
                    <dt>Model cost</dt>
                    <dd>{formatUsd(run.complete.cost_usd)}</dd>
                  </div>
                </dl>

                <p className={styles.humanNotice}>
                  <Term definition={LIVE_GLOSSARY.fourEyes}>Four-eyes safeguard</Term>: this live
                  sandbox runs strictly read-only. In production, every close or escalate
                  recommendation waits for a human analyst&apos;s approval in an{" "}
                  <Term definition={LIVE_GLOSSARY.auditLog}>
                    append-only, hash-chained audit log
                  </Term>
                  .
                </p>
              </section>
            )}
          </div>

          <aside className={styles.boardCol} aria-label="Transaction network and verdict">
            <div className={styles.boardPanel}>
              <div className={styles.boardHead}>
                <h2>Transaction network</h2>
                {activeGraph && (
                  <span className="meta">
                    {activeGraph.nodes.length} accounts,{" "}
                    {activeGraph.edges.reduce((sum, e) => sum + e.count, 0)} transfers
                  </span>
                )}
              </div>

              <div className={styles.boardSvgWrap}>
                {activeGraph ? (
                  <FlowDiagram
                    graph={activeGraph}
                    variant="board"
                    label={
                      activeCase
                        ? `Money-flow network for ${activeCase.alert_id}`
                        : "Money-flow network"
                    }
                    freshStep={run.freshStep}
                    highlight={highlightTxns}
                    motion={!reducedMotion && isRunning}
                    aliases={accountAliases}
                    interactive={{
                      idBase: "live-flow",
                      description:
                        "Interactive account and transfer network. Hover or click any transfer arrow to inspect amounts and highlight cited chips.",
                      focusEdge,
                      pinnedEdge,
                      onEdgeFocus: setFocusEdge,
                      onEdgePin: (edgeId) =>
                        setPinnedEdge((prev) => (prev === edgeId ? null : edgeId)),
                    }}
                  />
                ) : (
                  <div className={styles.emptyGraph}>
                    Run an alert to watch the transaction network build in real time.
                  </div>
                )}
              </div>

              <p className={styles.edgeReadout} aria-live="polite">
                {shownEdge
                  ? edgeAmountsText(shownEdge, accountAliases)
                  : "Hover or click a link in the network to inspect transfer amounts."}
              </p>

              <ul className="legend" aria-label="Network legend">
                <li>
                  <svg viewBox="-6 -6 12 12" aria-hidden="true">
                    <circle r="4.5" className="lg-anchor" />
                  </svg>
                  account the rule flagged
                </li>
                <li>
                  <svg viewBox="-6 -6 12 12" aria-hidden="true">
                    <circle r="3.5" className="lg-alert" />
                  </svg>
                  in the alert
                </li>
                <li>
                  <svg viewBox="-6 -6 12 12" aria-hidden="true">
                    <circle r="3.5" className="lg-found" />
                  </svg>
                  found by the agent
                </li>
                <li>
                  <svg viewBox="0 0 18 8" aria-hidden="true">
                    <path d="M1 4h16" className="lg-hot" />
                  </svg>
                  cited or focused
                </li>
              </ul>
            </div>

            <div className={styles.boardPanel} data-testid="live-verdict">
              {run.complete && verdictKind ? (
                <div className="board-verdict reveal">
                  <p className="meta">Agent recommendation</p>
                  <div className="line">
                    <p className={`word condensed word-${verdictKind}`}>
                      <span className={`mark ${verdictKind}`} aria-hidden="true" />
                      {saysLabel(verdictKind)}
                    </p>
                    {run.complete.confidence !== null && (
                      <span
                        className="number condensed"
                        aria-label={`confidence ${run.complete.confidence.toFixed(2)}`}
                      >
                        {run.complete.confidence.toFixed(2)}
                      </span>
                    )}
                  </div>
                  <p className="about">{saysDescription(verdictKind)}</p>
                  {run.complete.confidence !== null && (
                    <>
                      <Meter value={run.complete.confidence} kind={verdictKind} />
                      <div className="meter-scale" aria-hidden="true">
                        <span className="zero">0</span>
                        <span className="half">0.5 decision line</span>
                        <span className="one">1</span>
                      </div>
                      <p className="about">{confidenceSummary(run.complete.confidence)}</p>
                    </>
                  )}
                  {run.complete.status === "human_review" ? (
                    <>
                      <p className="board-route word-review">
                        <span className="mark review" aria-hidden="true" />
                        Routed to analyst review ({reasonLabel(run.complete.reason)})
                      </p>
                      <p className="about">{reasonExplanation(run.complete.reason)}</p>
                    </>
                  ) : (
                    <p className="board-route">
                      Human sign-off required: an analyst still approves or rejects this
                      recommendation.
                    </p>
                  )}
                </div>
              ) : isRunning ? (
                <div className="board-verdict pending">
                  <p className="meta">Verdict</p>
                  <p className="pending-word condensed">Investigating live</p>
                  <span className="meter" aria-hidden="true" />
                  <p className="meta">
                    Streaming tool calls and waiting for verified findings.
                  </p>
                </div>
              ) : (
                <div className="board-verdict pending">
                  <p className="meta">Verdict</p>
                  <p className="pending-word condensed">Ready to run</p>
                  <span className="meter" aria-hidden="true" />
                  <p className="meta">
                    Pick an alert and press Run live investigation.
                  </p>
                </div>
              )}
            </div>
          </aside>
        </div>
      </section>
    </div>
  );
}
