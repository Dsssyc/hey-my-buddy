import { useEffect, useRef, useState } from "react";
import { z } from "zod";
import { meshInviteReply, meshInviteRevokeReply, type NodesLive, type PairingDirection } from "./types";
import type { NodeActions } from "./use-node-actions";

const savedLinks = z.array(meshInviteReply);
type SavedLink = z.infer<typeof meshInviteReply>;
type CopyFeedback = "copied" | "copyFailed";

function readLinks(key: string): SavedLink[] {
  try {
    return savedLinks.safeParse(JSON.parse(sessionStorage.getItem(key) ?? "[]")).data ?? [];
  } catch {
    return [];
  }
}

function saveLinks(key: string, links: SavedLink[]) {
  if (links.length) sessionStorage.setItem(key, JSON.stringify(links));
  else sessionStorage.removeItem(key);
}

export function formatPairingCountdown(seconds: number) {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(Math.floor(seconds / 60))}:${pad(seconds % 60)}`;
}

export function useMeshSharing({ run, refreshLive }: NodeActions, live: NodesLive | null) {
  const key = live && `hmb:mesh-links:${live.boardId}`;
  const activeInvites = live?.activeInvites;
  const [cache, setCache] = useState<{ key: string; links: SavedLink[] }>();
  const [feedback, setFeedback] = useState<{ link: string; status: CopyFeedback }>();
  const [now, setNow] = useState(Date.now);
  const notified = useRef<{ key: string; ids: Set<string> }>(undefined);

  useEffect(() => {
    if (!key || !activeInvites) return;
    const activeIds = new Set(activeInvites.map(item => item.inviteId));
    if (notified.current?.key !== key) notified.current = { key, ids: new Set() };
    const { ids } = notified.current;
    for (const id of ids) if (!activeIds.has(id)) ids.delete(id);

    const prune = (time: number) => {
      const saved = readLinks(key);
      const links = saved.filter(item => activeIds.has(item.inviteId) && item.expiresAt * 1000 > time);
      if (saved.length !== links.length) saveLinks(key, links);
      setCache({ key, links });
    };
    prune(Date.now());

    const tick = () => {
      const time = Date.now();
      setNow(time);
      const expired = activeInvites.filter(item => item.expiresAt * 1000 <= time && !ids.has(item.inviteId));
      if (expired.length) {
        for (const item of expired) ids.add(item.inviteId);
        prune(time);
        void refreshLive();
      }
      if (activeInvites.every(item => ids.has(item.inviteId))) window.clearInterval(timer);
    };
    if (!activeInvites.length) return;
    const timer = window.setInterval(tick, 1000);
    tick();
    return () => window.clearInterval(timer);
  }, [activeInvites, key, refreshLive]);

  async function copy(link: string) {
    try {
      await navigator.clipboard.writeText(link);
      setFeedback({ link, status: "copied" });
    } catch {
      setFeedback({ link, status: "copyFailed" });
    }
  }

  async function generate(bridgeId: string, direction: PairingDirection) {
    if (!key || !live) return;
    setFeedback(undefined);
    const result = await run("mesh_invite", { ...(live.bridges.length > 1 ? { bridgeId } : {}), direction }, {
      schema: meshInviteReply,
      onReply: value => {
        const links = [...readLinks(key).filter(item => item.bridgeId !== value.bridgeId), value];
        saveLinks(key, links);
        setCache({ key, links });
      },
    });
    if (result) await copy(result.value.link);
  }

  async function revoke(inviteId: string) {
    if (!key) return;
    await run("mesh_invite_revoke", { inviteId }, {
      schema: meshInviteRevokeReply,
      onReply: () => {
        const links = readLinks(key).filter(item => item.inviteId !== inviteId);
        saveLinks(key, links);
        setCache({ key, links });
      },
    });
  }

  function activeFor(bridgeId: string | undefined) {
    const active = activeInvites?.find(item => item.bridgeId === bridgeId);
    if (!active) return null;
    const seconds = Math.ceil((active.expiresAt * 1000 - now) / 1000);
    if (seconds <= 0) return null;
    const link = cache?.key === key ? cache?.links.find(item => item.inviteId === active.inviteId)?.link : undefined;
    return { ...active, seconds, link, feedback: feedback && feedback.link === link ? feedback.status : null };
  }

  return { activeFor, copy, generate, revoke };
}

export type MeshSharing = ReturnType<typeof useMeshSharing>;
