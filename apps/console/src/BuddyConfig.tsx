import { useEffect, useMemo, useState } from "react";
import type { ConsoleApi } from "./api";
import type { Editor } from "./use-editor";
import type { Snapshot } from "./types";
import { buddyAttention } from "./buddies/attention";
import { BuddyHeader } from "./buddies/BuddyHeader";
import { CatalogView } from "./buddies/CatalogView";
import { EvaluationView } from "./buddies/EvaluationView";
import { HarnessView } from "./buddies/HarnessView";
import { RouterView } from "./buddies/RouterView";
import { ConcurrencyCoolingView } from "./buddies/ConcurrencyCoolingView";
import { useCooling } from "./buddies/cooling";
import { buddyHash, buddyLocation } from "./buddies/navigation";
import type { BuddyLocation } from "./buddies/navigation";
import { useHarnessActions } from "./buddies/use-harness-actions";

/**
 * The Buddy page: directory, Router and evaluation.
 * Visited evaluation content stays mounted so selections and profile notifications
 * survive a change of section.
 */
export function BuddyConfig({ snapshot, editor, api, refresh, active = true, mutationsAvailable = true, offlineNodes }: {
  snapshot: Snapshot; editor: Editor; api: ConsoleApi; refresh: () => Promise<Snapshot | null>;
  active?: boolean; mutationsAvailable?: boolean; offlineNodes?: ReadonlySet<string>;
}) {
  const hasConfiguredBuddies = snapshot.buddies.some(b => b.enabled) || editor.view.buddies.some(b => b.enabled) || editor.dirty;
  const defaultView = hasConfiguredBuddies ? "models" : "harness";
  const [location, setLocation] = useState<BuddyLocation>(() => buddyLocation(window.location.hash, defaultView) ?? { view: defaultView });
  const [evaluationVisited, setEvaluationVisited] = useState(location.view === "evaluation");
  const [selectedNode, setSelectedNode] = useState<string | undefined>(location.nodeId);
  const nodes = snapshot.executionNodes;
  const selectedNodeId = nodes.length > 1
    ? (nodes.find(node => node.nodeId === selectedNode) ?? nodes.find(node => node.isLocal))?.nodeId : undefined;
  const enabledCountByNode = useMemo(() => {
    const counts = new Map<string, number>();
    for (const node of nodes) counts.set(node.nodeId, 0);
    for (const buddy of editor.view.buddies) {
      if (buddy.enabled) counts.set(buddy.nodeId, (counts.get(buddy.nodeId) ?? 0) + 1);
    }
    return counts;
  }, [editor.view.buddies, nodes]);
  const attention = buddyAttention(editor.view, snapshot);
  const coolingCount = useCooling(snapshot.coolingGroups).length + useCooling(snapshot.standaloneCooling).length;
  const harnessActions = useHarnessActions({ snapshot, api, refresh, mutationsAvailable, sessionWritable: editor.sessionWritable });
  useEffect(() => {
    const changed = () => {
      const next = buddyLocation(window.location.hash, defaultView);
      if (next) {
        setLocation(next);
        if (next.nodeId) setSelectedNode(next.nodeId);
        if (next.view === "evaluation") setEvaluationVisited(true);
      }
    };
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, [defaultView]);
  function navigate(next: BuddyLocation) {
    if (next.view === "evaluation") setEvaluationVisited(true);
    setLocation(next);
    window.location.hash = buddyHash(next);
  }
  useEffect(() => {
    if (editor.aliasRefusal) navigate({ view: "models", targetKind: "buddy", target: editor.aliasRefusal.buddyId });
  }, [editor.aliasRefusal]);
  const shared = { snapshot, location, onNavigate: navigate };
  return <div className="flex h-full min-h-0 flex-col">
    <BuddyHeader location={location} attention={attention} onNavigate={navigate}
      coolingCount={coolingCount}
      harnessCount={new Set([...(snapshot.harnesses ?? []).map(row => row.harness), ...editor.view.buddies.map(buddy => buddy.harness)]).size}
      enabled={editor.view.buddies.filter(buddy => buddy.enabled).length} total={editor.view.buddies.length} />
    <HarnessView {...shared} nodes={nodes} nodeId={selectedNodeId} onNodeChange={setSelectedNode}
      enabledCountByNode={enabledCountByNode}
      actions={harnessActions} active={active && location.view === "harness"} hidden={location.view !== "harness"} />
    <CatalogView {...shared} editor={editor} api={api} refresh={refresh} mutationsAvailable={mutationsAvailable} actions={harnessActions}
      nodeId={selectedNodeId} enabledCountByNode={enabledCountByNode} offlineNodes={offlineNodes}
      onNodeChange={next => { setSelectedNode(next); if (location.nodeId) navigate({ view: "models", nodeId: next }); }}
      active={active && location.view === "models"} hidden={location.view !== "models"} />
    {location.view === "limits" && <ConcurrencyCoolingView {...shared} api={api} refresh={refresh}
      canWrite={mutationsAvailable && editor.sessionWritable} active={active} />}
    <RouterView {...shared} attention={attention} editor={editor} api={api} refresh={refresh} mutationsAvailable={mutationsAvailable} active={active && location.view === "router"} hidden={location.view !== "router"} />
    {evaluationVisited && <EvaluationView {...shared} editor={editor} api={api} refresh={refresh} mutationsAvailable={mutationsAvailable} hidden={location.view !== "evaluation"} />}
  </div>;
}
