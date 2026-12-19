import { useState } from "react";
import { meshInviteReply } from "./types";
import type { NodeActions } from "./use-node-actions";

export function useMeshSharing({ run }: NodeActions) {
  const [ticket, setTicket] = useState<{ link: string; expiresAt: number } | null>(null);
  const [feedback, setFeedback] = useState<"copied" | "copyFailed" | null>(null);

  async function copy(value: string) {
    try { await navigator.clipboard.writeText(value); setFeedback("copied"); }
    catch { setFeedback("copyFailed"); }
  }

  async function makeTicket(bridgeId?: string) {
    setFeedback(null);
    const result = await run("mesh_invite", bridgeId ? { bridgeId } : {}, { schema: meshInviteReply });
    if (result) {
      setTicket(result.value);
      await copy(result.value.link);
    }
  }

  function clear() {
    setTicket(null); setFeedback(null);
  }

  return { ticket, feedback, copy, makeTicket, clear };
}

export type MeshSharing = ReturnType<typeof useMeshSharing>;
