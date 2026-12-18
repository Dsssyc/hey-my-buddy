import { useState } from "react";
import { meshInviteReply, meshLinkReply } from "./types";
import type { NodeActions } from "./use-node-actions";

export function useMeshSharing({ run }: NodeActions) {
  const [link, setLink] = useState("");
  const [ticket, setTicket] = useState<{ link: string; expiresAt: number } | null>(null);
  const [includeMesh, setIncludeMesh] = useState(true);
  const [feedback, setFeedback] = useState<"copied" | "copyFailed" | null>(null);

  async function copy(value: string) {
    try { await navigator.clipboard.writeText(value); setFeedback("copied"); }
    catch { setFeedback("copyFailed"); }
  }

  async function copyLink() {
    setFeedback(null);
    const result = await run("mesh_link", {}, { schema: meshLinkReply, read: true });
    if (result) {
      setLink(result.value.link);
      await copy(result.value.link);
    }
  }

  async function makeTicket(bridged: boolean) {
    setFeedback(null);
    const result = await run("mesh_invite", { includeMesh: includeMesh && bridged }, { schema: meshInviteReply });
    if (result) {
      setTicket(result.value);
      await copy(result.value.link);
    }
  }

  function clear() {
    setLink(""); setTicket(null); setFeedback(null);
  }

  return { link, ticket, includeMesh, setIncludeMesh, feedback, copy, copyLink, makeTicket, clear };
}

export type MeshSharing = ReturnType<typeof useMeshSharing>;
