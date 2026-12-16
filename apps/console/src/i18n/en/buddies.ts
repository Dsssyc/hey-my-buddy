import routerErrors from "./router-errors";
import routerWork from "./router-work";
import domainTree from "./domain-tree";
import routerProfiles from "./router-profiles";
import modelProfile from "./model-profile";
import type zh from "../zh/buddies";
import harness from "./buddies-harness";
import roles from "./buddies-roles";
import evaluation from "./evaluation";
import quota from "./buddies-quota";
import maintenance from "./maintenance";

export default {
  routerWork, domainTree, routerProfiles, routerErrors,
  maintenance, quota,
  nodeScope: { label: "Execution node scope", all: "All nodes", revoked: "Trust for this execution node was revoked." },
  modelProfile,
  profile: {
    choose: "Choose buddy",
    search: "Search buddies",
    none: "Not set",
    noCandidates: "No enabled, available buddy has an enforced web only level",
    dataFlow: "Building a profile sends model names and correspondence candidates to the profile buddy's model provider; the buddy can search public web sources.",
  },
  sections: {
    quota: "Quota groups",
    harness: "Harnesses",
    models: "Models",
    evaluation: "Evaluation",
    label: "Sections of the Buddies page",
    router: "Router",
    summary: "{{n}} harnesses · Enabled {{enabled}} / {{total}}",
  },
  attention: {
    upgrade: "Router settings need an upgrade",
    unset: "No Router set",
    unusable: "Router unavailable",
  },
  removal: {
    buddy: "Remove",
    model: "Remove model",
    confirmBuddy: "Remove the {{effort}} effort of {{name}}?",
    confirmModel: "Remove all {{n}} efforts of {{name}}?",
    settings: "The aliases and preference settings for these efforts will also be removed.",
    history: "Past evaluation samples, summaries, and micro task records will be kept. The model can be discovered again if the native catalog lists it.",
    cancel: "Cancel",
    busy: "The catalog or its settings are being updated.",
    refused: "Buddy removal is unavailable with the current connection or authorization.",
    successBuddy: "Removed one effort.",
    successModel: "Removed {{n}} efforts.",
    failed: "Removal failed.",
    invalidReply: "The removal response is incomplete.",
  },
  preference: {
    unset: "None",
    prefer: "Prefer",
    pin: "Pin",
    exclude: "Exclude",
  },
  unsaved: "Unsaved",
  loginExpired: "Browser authorization has expired and nothing was submitted; authorize this browser again.",
  models: {
    viewHarness: "View harness",
    search: "Search buddies",
    enabledOnly: "Enabled only",
    showUnavailable: "Show unavailable",
    enabled: "Enabled",
    discover: "Discover models",
    discoverBusy: "Discovering",
    columns: {
      buddy: "Buddy",
      effort: "Reasoning effort",
    },
    fold: "Fold {{name}}",
    unfold: "Unfold {{name}}",
    modelCount: "Models: {{n}}",
    harnessState: {
      missing: "Not found",
      "login-required": "Not logged in",
      unhealthy: "Check failed",
      unknown: "Not checked",
      unavailable: "Unavailable",
    },
    unavailable: "Unavailable",
    pending: "Pending",
    pendingHintNoTime: "Missing from the latest read; it remains usable as before. It is read again one hour after first going missing and marked unavailable only if still absent. No action is needed.",
    pendingHint: "Missing from the latest read since {{time}}; it remains usable as before. It is read again one hour after first going missing and marked unavailable only if still absent. No action is needed.",
    noProfile: "Enabled; no model profile yet.",
    fresh: "New",
    reading: "Reading unavailable buddies",
    retry: "Retry",
    limit: "Only the first {{n}} unavailable buddies are shown; search for earlier ones.",
    discovered: "New buddies: {{n}}, not enabled by default",
    discoveredNone: "No new buddies",
    refused: "The connection is lost or this session cannot write, so models cannot be discovered now; the draft is kept.",
    empty: {
      none: "No models yet",
      noneHint: "Use “Discover models” to find the models this machine’s harnesses offer.",
      filtered: "No matching models",
      filteredHint: "Try another search, or remove a filter.",
    },
  },
  pane: {
    alias: "Alias",
    preference: "Preference",
    noteNone: "Choose a preference to add a reason",
    enable: "Enable {{effort}}",
    buddyPreference: "Preference of {{effort}}",
    buddyNote: "Reason for the preference of {{effort}}",
    model: "Model service",
    status: "Status",
    firstMissing: "First missing",
    samples: "Counted in evaluation",
    sampleCount: "{{n}}",
    available: "Available",
    unavailable: "Unavailable",
    pending: "Pending",
    note: "Reason",
    locked: {
      session: "Browser authorization has expired; authorize this browser again to change this",
      saving: "A save is in progress or awaits checking; changes are paused",
      retired: "No longer available, so it cannot be enabled",
      pinBuddy: "This buddy is unavailable or not enabled, so it cannot be pinned",
    },
  },
  harness,
  roles,
  evaluation,
} satisfies typeof zh;
