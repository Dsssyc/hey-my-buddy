import { z } from "zod";
import { bridgeViewSchema, dateString, livePeerSchema, nonblankString, safeCount } from "../types";

const identity = z.strictObject({
  nodeId: nonblankString, nodeName: nonblankString, boardId: nonblankString,
  platform: nonblankString, arch: nonblankString, contractVersion: nonblankString, relayRoute: nonblankString,
});

export const pairingDirection = z.enum(["bidirectional", "one-way"]);
const expiry = z.int().positive().max(8_640_000_000_000);
const activeInvite = z.strictObject({
  inviteId: nonblankString, bridgeId: nonblankString, direction: pairingDirection, expiresAt: expiry,
});

const inboundPeer = z.strictObject({
  boardId: nonblankString, peerNodeId: nonblankString.nullable(), peerNodeName: nonblankString.nullable(),
  pairedAt: dateString.nullable(), state: z.enum(["active", "draining-revoked"]), activeCount: safeCount,
  bridgeId: nonblankString.nullable(),
});
const inboundBinding = z.strictObject({
  boardId: nonblankString, nodeId: nonblankString, taskId: nonblankString, attemptId: nonblankString,
  generation: z.int().positive(), ledgerId: nonblankString,
});
const inboundExecution = inboundBinding.extend({
  sourceNodeName: nonblankString.nullable(),
  status: z.enum(["accepted", "running", "sealing", "archived", "tombstoned", "cleaning", "cleaned"]),
  stopped: z.boolean(), cancelRequested: z.boolean(), stopInitiator: nonblankString.nullable(),
  terminationReason: z.literal("node-owner-stop").nullable(),
  acceptedAt: dateString.nullable(), startedAt: dateString.nullable(), finishedAt: dateString.nullable(),
  displayHarness: nonblankString.nullable(), displayModel: nonblankString.nullable(),
});

const c4Status = z.strictObject({
  available: z.boolean(), version: nonblankString.nullable(), pinnedVersion: nonblankString,
  minimumVersion: nonblankString, source: z.enum(["configured", "private", "path"]).nullable(),
});
export type C4Status = z.infer<typeof c4Status>;

export const workspaceRootSchema = z.strictObject({
  workspaceRoot: z.string().nullable(), defaultRoot: nonblankString, defaultCacheRoot: nonblankString,
  windowsUtf16Units: safeCount, windowsRemainingUnits: z.int(), warnings: z.array(z.string()),
});
export type WorkspaceRoot = z.infer<typeof workspaceRootSchema>;

export const nodesLiveSchema = z.strictObject({
  boardId: nonblankString,
  bridges: z.array(bridgeViewSchema),
  c4: c4Status,
  inboundPeers: z.array(inboundPeer), inboundExecutions: z.array(inboundExecution),
  activeExecutionsByNode: z.record(nonblankString, safeCount),
  activeInvites: z.array(activeInvite),
  authRevokedNodeIds: z.array(nonblankString),
  workspaceRoot: workspaceRootSchema.nullable(),
});

export type NodesLive = z.infer<typeof nodesLiveSchema>;
export type InboundPeer = z.infer<typeof inboundPeer>;
export type PairingDirection = z.infer<typeof pairingDirection>;
export type InboundExecution = z.infer<typeof inboundExecution>;

export function stopBinding({ boardId, nodeId, taskId, attemptId, generation, ledgerId }: InboundExecution) {
  return { boardId, nodeId, taskId, attemptId, generation, ledgerId };
}

export const meshInviteReply = activeInvite.extend({ link: z.string().regex(/^hmb-pair:\/\/[\w-]+$/) });
export const meshInviteRevokeReply = z.strictObject({ revoked: z.boolean(), inviteId: nonblankString });
export const pairReply = z.strictObject({
  requestId: nonblankString, status: z.literal("complete"), peer: identity,
});
export const accountScopePreview = z.strictObject({
  nodeId: nonblankString, accountScope: z.literal("separate"), currentAccountScope: z.enum(["shared", "separate"]),
  preview: z.literal(true), splitExisting: z.boolean(),
  affectedMembers: z.array(z.strictObject({
    harness: nonblankString, provider: nonblankString, model: nonblankString,
    currentGroupId: nonblankString, currentGroupName: nonblankString, currentLimit: z.int().positive().nullable(),
    enabledEffortCount: safeCount,
  })),
});
