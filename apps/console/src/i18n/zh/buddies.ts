import routerErrors from "./router-errors";
import routerWork from "./router-work";
import domainTree from "./domain-tree";
import routerProfiles from "./router-profiles";
import modelProfile from "./model-profile";
import harness from "./buddies-harness";
import roles from "./buddies-roles";
import evaluation from "./evaluation";
import quota from "./buddies-quota";
import maintenance from "./maintenance";

/** The Buddy page: the catalogue of buddies and the roles they hold. */
export default {
  routerWork, domainTree, routerProfiles, routerErrors,
  maintenance, quota,
  nodeScope: {
    label: "执行节点范围",
    all: "所有节点",
    revoked: "此执行节点的信任已撤销。",
    search: "搜索节点",
    noMatches: "没有匹配的节点",
    originalName: "原名 {{name}}",
  },
  modelProfile,
  profile: {
    choose: "选择 buddy",
    search: "搜索 buddy",
    none: "未指定",
    noCandidates: "没有已启用、可用且具备强制只联网档位的 buddy",
    dataFlow: "构建画像时，模型名称与对应关系候选会发给画像 buddy 的模型提供方；画像 buddy 可以联网查找公开资料。",
  },
  sections: {
    quota: "额度组",
    harness: "Harness",
    models: "模型",
    evaluation: "评价",
    label: "Buddy 的分区",
    router: "Router",
    summary: "{{n}} 个 harness · 启用 {{enabled}} / {{total}}",
  },
  attention: {
    upgrade: "Router 设置需要升级",
    unset: "未指定 Router",
    unusable: "Router 不可用",
  },
  removal: {
    buddy: "移除",
    model: "移除全部档位",
    confirmBuddy: "移除 {{name}} 的 {{effort}} 档位？",
    confirmModel: "移除 {{name}} 的全部 {{n}} 个档位？",
    settings: "这些档位的别名与偏好设置也会移除。",
    history: "历史评价样本、总结和过往微任务记录会保留。若原生目录重新列出该模型，可再次发现它。",
    cancel: "取消",
    busy: "正在处理目录或设置，请稍候。",
    refused: "当前连接或授权无法移除 buddy。",
    successBuddy: "已移除 1 个档位。",
    successModel: "已移除 {{n}} 个档位。",
    failed: "移除失败。",
    invalidReply: "移除响应不完整。",
  },
  /** One clear choice and three buddy preference modes. */
  preference: {
    unset: "不设",
    prefer: "优先",
    pin: "固定",
    exclude: "排除",
  },
  unsaved: "未保存",
  loginExpired: "浏览器授权已失效，操作未提交；请重新授权。",
  models: {
    viewHarness: "查看环境",
    search: "搜索 buddy",
    enabledOnly: "仅显示已启用",
    showUnavailable: "显示不可用",
    enabled: "启用",
    discover: "发现模型",
    discoverBusy: "发现进行中",
    columns: {
      buddy: "Buddy",
      effort: "推理强度",
    },
    fold: "收起 {{name}}",
    unfold: "展开 {{name}}",
    modelCount: "{{n}} 个模型",
    harnessState: {
      missing: "未找到",
      "login-required": "未登录",
      unhealthy: "未通过",
      unknown: "未检测",
      unavailable: "不可用",
    },
    unavailable: "不可用",
    pending: "待确认",
    pendingHintNoTime: "最近一次读取未见此模型，复查前仍可使用；首次缺席满一小时后复查，仍缺席才记为不可用。无需操作。",
    pendingHint: "自 {{time}} 起读取未见此模型，复查前仍可使用；首次缺席满一小时后复查，仍缺席才记为不可用。无需操作。",
    noProfile: "已启用；尚未构建画像。",
    fresh: "新",
    reading: "正在读取不可用的 buddy",
    retry: "重试",
    limit: "只显示前 {{n}} 个不可用的 buddy；更早的请用搜索查找。",
    discovered: "新增 {{n}} 个 buddy，默认不启用",
    discoveredNone: "没有新的 buddy",
    refused: "连接中断或没有写入资格，暂时不能发现模型；草稿仍保留。",
    empty: {
      none: "暂无模型",
      noneHint: "使用“发现模型”查找本机 harness 可用的模型。",
      filtered: "没有匹配的模型",
      filteredHint: "更换搜索词或清除筛选。",
    },
  },
  pane: {
    alias: "别名",
    preference: "偏好",
    noteNone: "选择偏好后可填写理由",
    enable: "启用 {{effort}}",
    buddyPreference: "{{effort}} 的偏好",
    buddyNote: "{{effort}} 的偏好理由",
    model: "模型服务",
    status: "状态",
    firstMissing: "首次缺席",
    samples: "计入评价",
    sampleCount: "{{n}} 次",
    available: "可用",
    unavailable: "不可用",
    pending: "待确认",
    note: "理由",
    locked: {
      session: "浏览器授权已失效，重新授权后可以修改",
      saving: "正在保存或等待核对，暂时不能修改",
      retired: "已不可用，不能启用",
      pinBuddy: "该 buddy 不可用或未启用，不能固定",
    },
  },
  /** The two other views keep their texts in files of their own. */
  harness,
  roles,
  evaluation,
};
