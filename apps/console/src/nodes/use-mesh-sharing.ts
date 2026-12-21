import { useEffect, useState } from "react";
import { meshInviteReply } from "./types";
import type { NodeActions } from "./use-node-actions";

export function useMeshSharing({ run }: NodeActions) {
  const [ticket, setTicket] = useState<{ link: string; expiresAt: number; bridgeId: string | null } | null>(null);
  const [feedback, setFeedback] = useState<"copied" | "copyFailed" | null>(null);
  const [expired, setExpired] = useState(false);

  useEffect(() => {
    if (!ticket) { setExpired(false); return; }
    const remaining = ticket.expiresAt * 1000 - Date.now();
    if (remaining <= 0) { setExpired(true); return; }
    setExpired(false);
    const timer = window.setTimeout(() => setExpired(true), remaining);
    return () => window.clearTimeout(timer);
  }, [ticket]);

  async function copy(value: string) {
    try { await navigator.clipboard.writeText(value); setFeedback("copied"); }
    catch { setFeedback("copyFailed"); }
  }

  async function makeTicket(bridgeId?: string, activeBridgeId?: string | null) {
    setFeedback(null);
    const result = await run("mesh_invite", bridgeId ? { bridgeId } : {}, { schema: meshInviteReply });
    if (result) {
      setTicket({ ...result.value, bridgeId: bridgeId ?? activeBridgeId ?? null });
      await copy(result.value.link);
    }
  }

  function clear() {
    setTicket(null); setFeedback(null); setExpired(false);
  }

  const signalingBridgeId = ticket && !expired ? ticket.bridgeId : null;
  return { ticket, feedback, signalingBridgeId, copy, makeTicket, clear };
}

export type MeshSharing = ReturnType<typeof useMeshSharing>;
