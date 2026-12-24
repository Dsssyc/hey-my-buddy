import { z } from "zod";
import { nonblankString } from "../types";
import { pairingDirection } from "./types";

const identifier = z.string().regex(/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/);
const secret = z.string().regex(/^[0-9a-f]{64}$/);
const seed = z.string().regex(/^iroh:\/\/[0-9a-f]{32,128}$/);
const pairingLink = z.strictObject({
  v: z.literal(1), nodeId: identifier, boardId: identifier, nodeName: nonblankString,
  pairRoute: nonblankString, seedUrl: seed, inviteId: identifier, inviteSecret: secret, direction: pairingDirection,
  mesh: z.strictObject({
    v: z.literal(1), bridge: nonblankString, bridgeToken: nonblankString, clusterSecret: secret, seeds: z.array(seed).min(1).max(9),
  }).optional(),
});

/** A local preview of the link's claims. The service validates the link when joining. */
export function parsePairingLinkPreview(raw: string) {
  const link = raw.trim();
  const payload = /^hmb-pair:\/\/([\w-]+)$/.exec(link)?.[1];
  if (!payload || link.length > 5500) return null;
  try {
    const bytes = atob(payload.replaceAll("-", "+").replaceAll("_", "/"));
    if (btoa(bytes).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "") !== payload) return null;
    const json = new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(bytes, char => char.charCodeAt(0)));
    const parsed = pairingLink.safeParse(JSON.parse(json));
    if (!parsed.success) return null;
    const { nodeName, direction, mesh, nodeId, pairRoute } = parsed.data;
    if (pairRoute !== `hmb-pair-${nodeId}`) return null;
    return { nodeName, direction, hasMesh: mesh !== undefined };
  } catch {
    return null;
  }
}
