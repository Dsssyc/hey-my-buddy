import { expect, it, vi } from "vitest";
import { createApi } from "../api";

it("sends storage filters and reads unmeasured candidates and receipts without paths", async () => {
  const params = { macroTaskId: "macro-fixture", nodeId: "node-fixture" };
  const identity = { ...params, id: "ws-fixture", workspaceId: "ws-fixture", missingAtPath: true };
  const candidate = { ...identity, path: null, bytes: null, eligible: false, category: "remote-workspaces",
    reasons: ["retained-macro-workspace"], nodeAlias: "Fixture", nodeLedgerId: "ledger-fixture", macroTitle: "Simulation",
    state: "active", fingerprint: null, measuredAt: null, remoteState: "unknown", warning: "Synthetic warning", neverDispatched: false };
  const plan = { planId: "stg-fixture", createdAt: "2026-12-29T01:00:00Z", expiresAt: "2026-12-29T01:15:00Z",
    categories: [], candidates: [candidate], orphanProcesses: [] };
  const receipt = { planId: plan.planId, removedBytes: 0, complete: true, removed: [{ ...identity, bytes: 0 }],
    skipped: [] };
  const fetcher = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ ok: true, result: plan }))
    .mockResolvedValueOnce(Response.json({ ok: true, result: receipt }));
  const api = createApi("/console", fetcher);
  await expect(api.storagePlan("csrf", params)).resolves.toEqual(plan);
  expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual({ operation: "storage_plan", params });
  await expect(api.storageApply(plan.planId, "same-command", "csrf")).resolves.toEqual(receipt);
  expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body))).toMatchObject({ params: { planId: plan.planId, commandId: "same-command", confirm: true } });
});
