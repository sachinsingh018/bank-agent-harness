import type { Metadata } from "next";

import type { FlowGraph } from "../../lib/api";
import { getShowcase } from "../../lib/data";
import { STATIC_LIVE_CASES, type LiveCaseCardView } from "../../lib/live-types";
import { pageMeta } from "../../lib/meta";
import { Contact } from "../_ui/contact";
import { LiveWorkbench } from "./live-workbench";
import styles from "./live.module.css";

export const metadata: Metadata = pageMeta(
  "Live demo: run the AML investigation agent on a synthetic bank alert",
  "Pick one of 8 vetted synthetic alerts and watch DeepSeek investigate read-only bank transfers, code verifiers check every citation, and NVIDIA Nemotron review close recommendations in real time.",
);

function alertOnlyGraph(graph: FlowGraph): FlowGraph {
  const nodes = graph.nodes.filter((n) => n.step === 0);
  const nodeIds = new Set(nodes.map((n) => n.id));
  const edges = graph.edges.filter(
    (e) => e.step === 0 && nodeIds.has(e.source) && nodeIds.has(e.target),
  );
  return { nodes, edges, hidden_accounts: 0 };
}

async function buildStaticCaseCards(): Promise<LiveCaseCardView[]> {
  const graphsByAlert = new Map<string, { graph: FlowGraph | null; runId: string }>();
  try {
    const showcase = await getShowcase(60);
    for (const item of showcase.items) {
      const alertId = item.alert.alert_id || item.case_id;
      if (!graphsByAlert.has(alertId)) {
        const initial = item.graph ? alertOnlyGraph(item.graph) : null;
        graphsByAlert.set(alertId, {
          graph: initial && initial.nodes.length > 0 ? initial : null,
          runId: item.run_id,
        });
      }
    }
  } catch {
    // Fall back gracefully to card metadata without static preview graphs.
  }

  return STATIC_LIVE_CASES.map((card) => {
    const match = graphsByAlert.get(card.alert_id);
    return {
      ...card,
      preview_graph: match?.graph ?? null,
      recorded_run_id: match?.runId ?? null,
    };
  });
}

export default async function LivePage() {
  const cases = await buildStaticCaseCards();

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <p className="eyebrow">Live agent sandbox</p>
        <h1>Run a live AML investigation</h1>
        <p className={styles.headerLede}>
          Pick a synthetic bank alert below to run the real investigation harness live. DeepSeek
          inspects read-only accounts and transfers, plain Python verifies every cited figure, and
          NVIDIA Nemotron checks close recommendations before any human sees the verdict.
        </p>
      </header>

      <LiveWorkbench cases={cases} />

      <Contact />
    </div>
  );
}
