import i18n from "i18next";
import { useRef, useState } from "react";
import type { z } from "zod";
import { ApiError, isSessionExpiredRefusal, type ConsoleApi } from "../api";

type Commands = {
  api: Pick<ConsoleApi, "command">;
  csrf: string;
  writable: boolean;
  refreshLive: () => Promise<void>;
  refreshSnapshot: () => Promise<unknown>;
  onExpired: () => void;
};

function readReply<T>(result: unknown, schema: z.ZodType<T>) {
  const parsed = schema.safeParse(result);
  if (!parsed.success) throw new ApiError("INVALID_RESPONSE", () => i18n.t("nodes:invalidReply"));
  return parsed.data;
}

type Options<T> = { schema?: z.ZodType<T>; onReply?: (value: T) => void; snapshot?: boolean; read?: boolean; signaling?: boolean };

/** Multi-bridge refusals whose meaning belongs beside the form that caused them. */
const MeshErrorCopy: Record<string, string> = {
  BRIDGE_IN_USE: "nodes:bridgeInUse",
  BRIDGE_TOKEN_MISMATCH: "nodes:bridgeTokenMismatch",
  BRIDGE_ALREADY_EXISTS: "nodes:bridgeAlreadyExists",
  PAIRING_CONFLICT: "nodes:pairingConflict",
  PAIRING_BUSY: "nodes:pairingBusy",
  PAIRING_INVITE_EXPIRED: "nodes:pairingLinkInactive",
  PAIRING_INVITE_CLAIMED: "nodes:pairingLinkInactive",
  PAIRING_INVITE_INVALID: "nodes:pairingLinkInvalid",
};
const JoinErrorCopy: Record<string, string> = {
  INVALID_ARGUMENT: "nodes:pairingLinkInvalid",
  NODE_IDENTITY_MISMATCH: "nodes:pairingIdentityMismatch",
};
const WorkspaceRootErrorCopy: Record<string, string> = {
  INVALID_ARGUMENT: "nodes:workspaceRoot.invalid",
  WORKSPACE_UNSAFE: "nodes:workspaceRoot.unsafe",
  WORKSPACE_UNAVAILABLE: "nodes:workspaceRoot.unavailable",
};

export function useNodeActions({ api, csrf, writable, refreshLive, refreshSnapshot, onExpired }: Commands) {
  const [busy, setBusy] = useState(false);
  const [signaling, setSignaling] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const running = useRef(false);

  async function run<T = unknown>(operation: string, params: object, options: Options<T> = {}): Promise<{ value: T } | null> {
    if (!writable || running.current) return null;
    running.current = true;
    setBusy(true);
    setSignaling(Boolean(options.signaling));
    setError(null);
    try {
      const result = await api.command(operation, params, csrf);
      const value = options.schema ? readReply(result, options.schema) : result as T;
      options.onReply?.(value);
      return { value };
    } catch (failure) {
      if (isSessionExpiredRefusal(failure)) onExpired();
      if (failure instanceof ApiError) {
        const joinKey = operation === "mesh_pair" ? JoinErrorCopy[failure.code] : undefined;
        const rootKey = operation === "node_workspace_root" ? WorkspaceRootErrorCopy[failure.code] : undefined;
        const key = joinKey ?? rootKey ?? MeshErrorCopy[failure.code];
        if (key) {
          setError(new ApiError(failure.code, () => i18n.t(key)));
          return null;
        }
      }
      setError(failure);
      return null;
    } finally {
      try {
        await Promise.all([
          !options.read && refreshLive(),
          options.snapshot && refreshSnapshot(),
        ]);
      } finally {
        running.current = false;
        setBusy(false);
        setSignaling(false);
      }
    }
  }

  return { run, refreshLive, busy, signaling, error, canWrite: writable && !busy };
}

export type NodeActions = ReturnType<typeof useNodeActions>;
