import { z } from "zod";
import { dateString, nodeNetworkSchema, nonblankString, safeCount } from "../types";

const identity = z.strictObject({
  nodeId: nonblankString, nodeName: nonblankString, boardId: nonblankString,
  platform: nonblankString, arch: nonblankString, contractVersion: nonblankString, relayRoute: nonblankString,
});

const discoveredPeer = identity.extend({ pairRoute: nonblankString });
const selectedPath = z.strictObject({
  kind: nonblankString.nullable(), rttMs: z.number().nonnegative().nullable(),
  sentBytes: z.number().nonnegative().nullable(), receivedBytes: z.number().nonnegative().nullable(),
});
const livePeer = z.strictObject({
  relayId: nonblankString.nullable(), nodeId: nonblankString.nullable(),
  status: nonblankString.nullable(), routeCount: safeCount, selectedPath: selectedPath.nullable(),
});

export const pairingDirection = z.enum(["bidirectional", "one-way"]);
const sas = z.string().regex(/^\d{6}$/);
const expiry = z.int().positive().max(8_640_000_000_000);
const waitingStatus = z.enum(["starting", "pending", "approved", "completing", "rejected", "expired"]);
const requestFields = { requestId: nonblankString, nodeId: nonblankString, nodeName: nonblankString, sas, expiresAt: expiry };
const pairingRequest = z.discriminatedUnion("side", [
  z.strictObject({ ...requestFields, side: z.literal("incoming"), boardId: nonblankString,
    direction: pairingDirection, status: z.literal("pending") }),
  z.strictObject({ ...requestFields, side: z.literal("outgoing"), status: waitingStatus }),
]);

const inboundPeer = z.strictObject({
  boardId: nonblankString, peerNodeId: nonblankString.nullable(), peerNodeName: nonblankString.nullable(),
  pairedAt: dateString.nullable(), state: z.enum(["active", "draining-revoked"]), activeCount: safeCount,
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

export const nodesLiveSchema = z.strictObject({
  network: nodeNetworkSchema.extend({ seedUrl: nonblankString.nullable(), peers: z.array(livePeer) }),
  discoveredPeers: z.array(discoveredPeer), pairingRequests: z.array(pairingRequest),
  inboundPeers: z.array(inboundPeer), inboundExecutions: z.array(inboundExecution),
  activeExecutionsByNode: z.record(nonblankString, safeCount),
});

export type NodesLive = z.infer<typeof nodesLiveSchema>;
export type LivePeer = z.infer<typeof livePeer>;
export type DiscoveredPeer = z.infer<typeof discoveredPeer>;
export type PairingRequest = z.infer<typeof pairingRequest>;
export type PairingDirection = z.infer<typeof pairingDirection>;
export type InboundExecution = z.infer<typeof inboundExecution>;

export function stopBinding({ boardId, nodeId, taskId, attemptId, generation, ledgerId }: InboundExecution) {
  return { boardId, nodeId, taskId, attemptId, generation, ledgerId };
}

export const meshLinkReply = z.strictObject({ link: z.string().regex(/^hmb-mesh:\/\/[\w-]+$/) });
export const meshInviteReply = z.strictObject({
  link: z.string().regex(/^hmb-pair:\/\/[\w-]+$/), inviteId: nonblankString, expiresAt: expiry,
});
export const pairReply = z.strictObject({
  requestId: nonblankString, status: z.enum([...waitingStatus.options, "complete"]), peer: identity,
  sas: sas.optional(), expiresAt: expiry.optional(),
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
