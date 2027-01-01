import type { TimelineRow } from "../macro-task-types";

/** A recorded cancellation preserves a failed execution after the micro task becomes terminal cancelled. */
export function isFailedRow(row: Pick<TimelineRow, "state" | "status" | "conclusionStatus">): boolean {
  return row.conclusionStatus === "failed" || row.state === "failed" || row.status === "failed";
}
