import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const SAMPLE_GRAPH = {
  nodes: [
    { id: "7675/8093BA230", bank: 7675, acct: "8093BA230", role: "anchor", x: 0, y: 0, step: 0 },
    { id: "100/AAA111", bank: 100, acct: "AAA111", role: "alert", x: 56, y: 0, step: 0 },
    { id: "200/BBB222", bank: 200, acct: "BBB222", role: "found", x: -56, y: 42, step: 2 },
  ],
  edges: [
    {
      id: "7675/8093BA230->100/AAA111",
      source: "7675/8093BA230",
      target: "100/AAA111",
      count: 1,
      txn_ids: [1001],
      step: 0,
      transfers: [
        { txn_id: 1001, ts: "2022-09-06T17:24:00", amount: "4500.00", currency: "USD" },
      ],
    },
    {
      id: "100/AAA111->200/BBB222",
      source: "100/AAA111",
      target: "200/BBB222",
      count: 1,
      txn_ids: [1002],
      step: 2,
      transfers: [
        { txn_id: 1002, ts: "2022-09-07T09:15:00", amount: "4400.00", currency: "USD" },
      ],
    },
  ],
  hidden_accounts: 0,
};

function sseFrame(event: string, data: Record<string, unknown>): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function buildMockSseBody(): string {
  return [
    sseFrame("started", {
      type: "started",
      alert_id: "AL-0679023ed0bc",
      maker_profile: "openrouter-deepseek-demo",
      reviewer_profile: "openrouter-nemotron-demo",
    }),
    sseFrame("dossier_loaded", {
      type: "dossier_loaded",
      alert: {
        alert_id: "AL-0679023ed0bc",
        detector: "fan-out",
        summary: "Account 7675/8093BA230 sent to 8 different accounts in 8 transfers.",
        anchor: "7675/8093BA230",
        txn_count: 8,
        account_count: 9,
        window_start: "2022-09-06T17:24:00",
        window_end: "2022-09-08T19:48:00",
      },
      graph: SAMPLE_GRAPH,
      seen_txn_count: 12,
    }),
    sseFrame("step", {
      type: "step",
      index: 1,
      phase: "maker",
      kind: "tool_call",
      title: "Checked counterparty links for 7675/8093BA230",
      explanation: "Looked up downstream accounts connected to the anchor account.",
      tool: "get_counterparties",
      ok: true,
      duration_ms: 48,
      txn_ids: [1001, 1002],
      graph: SAMPLE_GRAPH,
    }),
    sseFrame("verifiers", {
      type: "verifiers",
      phase: "maker",
      passed: true,
      checks: [
        { name: "grounded_citations", passed: true, errors: [] },
        { name: "arithmetic_figures", passed: true, errors: [] },
      ],
    }),
    sseFrame("checker_started", {
      type: "checker_started",
      profile: "openrouter-nemotron-demo",
      prompt_version: "reviewer_demo_v1",
    }),
    sseFrame("checker_done", {
      type: "checker_done",
      verdict: "approve",
      failure_reason: null,
      reasons: ["Disbursements match recurring payroll history across 8 distinct payees."],
      concerns: [],
      confidence: 0.86,
      fallback_used: false,
      wall_ms: 1420,
    }),
    sseFrame("complete", {
      type: "complete",
      case_id: "AL-0679023ed0bc",
      status: "completed",
      reason: null,
      recommendation: "close",
      confidence: 0.84,
      typology: "NONE",
      narrative:
        "Transfers match regular scheduled disbursements with no rapid return flow or layering.",
      claims: [
        {
          statement: "Anchor account 7675/8093BA230 paid regular counterparties with no return loop.",
          txn_ids: [1001, 1002],
        },
      ],
      figures: [
        {
          kind: "sum",
          value: "8900.00",
          currency: "USD",
          side: "sent",
          txn_ids: [1001, 1002],
        },
      ],
      verifiers: [
        { name: "grounded_citations", passed: true, errors: [] },
        { name: "arithmetic_figures", passed: true, errors: [] },
      ],
      review: {
        verdict: "approve",
        failure_reason: null,
        reasons: ["Disbursements match recurring payroll history across 8 distinct payees."],
        concerns: [],
        confidence: 0.86,
        fallback_used: false,
        profile: "openrouter-nemotron-demo",
        prompt_version: "reviewer_demo_v1",
        wall_ms: 1420,
        verifiers: [],
      },
      graph: SAMPLE_GRAPH,
      tool_steps: 2,
      wall_ms: 4820,
      cost_usd: "0.0031",
      input_tokens: 4120,
      output_tokens: 680,
      maker_profile: "openrouter-deepseek-demo",
      reviewer_profile: "openrouter-nemotron-demo",
    }),
  ].join("");
}

test("live page renders 8 curated alerts and streams a mocked SSE investigation", async ({
  page,
}) => {
  let quotaCalls = 0;
  await page.route("**/api/live/quota", async (route) => {
    quotaCalls += 1;
    const remaining = quotaCalls === 1 ? 1 : 0;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        remaining_today: remaining,
        daily_limit: 1,
        global_remaining: 24,
        global_limit: 25,
        reset_at: "2026-11-29T00:00:00Z",
        is_vip: false,
        turnstile_required: false,
        durable_store: true,
      }),
    });
  });

  await page.route("**/api/live/investigate", async (route) => {
    const payload = route.request().postDataJSON() as Record<string, unknown>;
    expect(payload.alert_id).toBe("AL-0679023ed0bc");
    expect(payload.include_reviewer).toBe(true);
    await route.fulfill({
      status: 200,
      headers: {
        "Content-Type": "text/event-stream",
        "X-Demo-Quota-Remaining": "0",
        "X-Demo-Quota-Reset": "2026-11-29T00:00:00Z",
      },
      body: buildMockSseBody(),
    });
  });

  await page.goto("/live");
  await expect(
    page.getByRole("heading", { level: 1, name: "Run a live AML investigation" }),
  ).toBeVisible();
  await expect(page.locator("[data-alert-id]")).toHaveCount(8);
  await expect(page.getByTestId("quota-pill")).toContainText("1 of 1 live run available today");

  await page.getByRole("button", { name: "Run live investigation" }).click();

  await expect(page.getByTestId("live-steps")).toContainText("Case dossier prefetched");
  await expect(page.getByTestId("live-steps")).toContainText(
    "Checked counterparty links for 7675/8093BA230",
  );
  await expect(page.getByTestId("live-steps")).toContainText(
    "List direct upstream and downstream counterparties",
  );
  await expect(page.getByTestId("live-steps")).toContainText("Transfer 1 (4,500.00 USD)");
  await expect(page.getByTestId("live-verifiers")).toContainText("Citation grounding");
  await expect(page.getByTestId("live-checker")).toContainText("approved");
  await expect(page.getByTestId("live-findings")).toContainText(
    "NONE (no money laundering pattern detected)",
  );
  await expect(page.getByTestId("live-findings")).toContainText(
    "Transfers match regular scheduled disbursements",
  );
  await expect(page.getByTestId("live-findings")).toContainText("Sum (sent)");
  await expect(page.getByTestId("live-findings")).toContainText("8,900.00 USD");
  await expect(page.getByTestId("live-verdict")).toContainText("Close");
  await expect(page.getByTestId("live-verdict")).toContainText("0.84");
  await expect(page.getByTestId("live-verdict")).toContainText("0.5 decision line");
});

test("live page shows quota exhausted callout with replay and contact links on 429", async ({
  page,
}) => {
  await page.route("**/api/live/quota", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        remaining_today: 1,
        daily_limit: 1,
        global_remaining: 10,
        global_limit: 25,
        reset_at: "2026-11-29T00:00:00Z",
        is_vip: false,
        turnstile_required: false,
        durable_store: true,
      }),
    });
  });

  await page.route("**/api/live/investigate", async (route) => {
    await route.fulfill({
      status: 429,
      contentType: "application/json",
      headers: { "Retry-After": "3600" },
      body: JSON.stringify({
        detail: {
          code: "ip_limit",
          message: "You have used today's live demo run.",
          reset_at: "2026-11-29T00:00:00Z",
        },
      }),
    });
  });

  await page.goto("/live");
  await page.getByRole("button", { name: "Run live investigation" }).click();

  const callout = page.getByTestId("live-callout");
  await expect(callout).toBeVisible();
  await expect(callout).toContainText("Daily live run limit reached");
  await expect(callout.getByRole("link", { name: "Browse recorded replays" })).toHaveAttribute(
    "href",
    "/watch",
  );
  await expect(callout.getByRole("link", { name: "Email Sachin for VIP code" })).toBeVisible();
});

test("live page reads ?invite= query parameter and sends X-Demo-Invite header", async ({
  page,
}) => {
  let seenHeader: string | undefined;
  await page.route("**/api/live/quota", async (route) => {
    seenHeader = route.request().headers()["x-demo-invite"];
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        remaining_today: 10,
        daily_limit: 10,
        global_remaining: 25,
        global_limit: 25,
        reset_at: "2026-11-29T00:00:00Z",
        is_vip: seenHeader === "VIP-TEST",
        turnstile_required: false,
        durable_store: true,
      }),
    });
  });

  await page.goto("/live?invite=VIP-TEST");
  await expect(page.getByTestId("quota-pill")).toContainText("VIP pass: 10 of 10 live runs");
  expect(seenHeader).toBe("VIP-TEST");
});

test("live page has no WCAG A or AA violations", async ({ page }) => {
  await page.route("**/api/live/quota", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        remaining_today: 1,
        daily_limit: 1,
        global_remaining: 25,
        global_limit: 25,
        reset_at: "2026-11-29T00:00:00Z",
        is_vip: false,
        turnstile_required: false,
        durable_store: true,
      }),
    });
  });
  await page.goto("/live");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
  expect(results.violations).toEqual([]);
});

test("live page fits a 390 px screen with accessible tap targets", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/live/quota", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        remaining_today: 1,
        daily_limit: 1,
        global_remaining: 25,
        global_limit: 25,
        reset_at: "2026-11-29T00:00:00Z",
        is_vip: false,
        turnstile_required: false,
        durable_store: true,
      }),
    });
  });
  await page.goto("/live");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  const results = await new AxeBuilder({ page }).withRules(["target-size"]).analyze();
  expect(results.violations).toEqual([]);
});
