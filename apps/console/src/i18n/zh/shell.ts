/** The frame around every page: top bar, connection state and the startup screen. */
export default {
  maintenanceValidation: {
    invalidJson: {
      single: "维护回答的 JSON 格式无效",
      multiple: "{{total}} 处维护回答的 JSON 格式无效",
    },
    citationOutsideBatch: {
      single: "归纳引用了本批次之外的微任务",
      multiple: "{{total}} 处引用指向本批次之外的微任务",
    },
    citationOutsideEvidence: {
      single: "归纳引用了冻结证据之外的微任务",
      multiple: "{{total}} 份归纳引用了冻结证据之外的微任务",
    },
    unknown: {
      single: "维护回答未通过校验",
      multiple: "维护回答有 {{total}} 处未识别的校验问题",
    },
    wrongType: {
      single: "回答中的字段类型不正确",
      multiple: "回答中有 {{total}} 处字段类型不正确",
    },
    invalidValue: {
      single: "回答包含不允许的值",
      multiple: "回答中有 {{total}} 处取值不合法",
    },
    requiredField: {
      single: "回答缺少必填字段",
      multiple: "回答中有 {{total}} 处缺少必填字段",
    },
    unexpectedField: {
      single: "回答包含未声明的字段",
      multiple: "回答中有 {{total}} 处字段未声明",
    },
    textTooShort: {
      single: "回答中的文字为空",
      multiple: "回答中有 {{total}} 处文字为空",
    },
    textTooLong: {
      single: "回答中的文字超过长度上限",
      multiple: "回答中有 {{total}} 处文字超过长度上限",
    },
    tooManyItems: {
      single: "回答包含过多条目",
      multiple: "回答中有 {{total}} 处条目数量超限",
    },
    invalidUnicode: {
      single: "回答包含无效的 Unicode 文本",
      multiple: "{{total}} 个条目包含无效的 Unicode 文本",
    },
    stagedConflict: {
      single: "条目与已暂存的内容冲突",
      multiple: "{{total}} 个条目与已暂存的内容冲突",
    },
    duplicateNode: {
      single: "新领域节点的标识重复",
      multiple: "{{total}} 个新领域节点的标识重复",
    },
    blankNode: {
      single: "新领域节点的名称或定义为空",
      multiple: "{{total}} 个新领域节点的名称或定义为空",
    },
    changedNode: {
      single: "更正试图改动已写入的领域节点",
      multiple: "更正试图改动 {{total}} 个已写入的领域节点",
    },
    nulNode: {
      single: "领域节点的字段包含空字符",
      multiple: "{{total}} 个领域节点的字段包含空字符",
    },
    inactiveParent: {
      single: "领域节点的上级无效",
      multiple: "{{total}} 项领域树改动涉及无效的上级节点",
    },
    parentCycle: {
      single: "领域节点的上级关系形成环",
      multiple: "{{total}} 项领域树改动会使上级关系形成环",
    },
    duplicateName: {
      single: "活动领域节点的名称重复",
      multiple: "{{total}} 项领域树改动会使活动节点的名称重复",
    },
    duplicateMerge: {
      single: "同一领域节点被重复合并",
      multiple: "{{total}} 个领域节点被重复合并",
    },
    inactiveMergeSource: {
      single: "合并的来源节点无效",
      multiple: "{{total}} 项合并的来源节点无效",
    },
    inactiveMergeTarget: {
      single: "合并的目标节点无效",
      multiple: "{{total}} 项合并的目标节点无效",
    },
    duplicateClassification: {
      single: "同一微任务被重复分类",
      multiple: "{{total}} 个微任务被重复分类",
    },
    inactiveClassificationNode: {
      single: "分类指向无效的领域节点",
      multiple: "{{total}} 个微任务的分类指向无效的领域节点",
    },
    unknownRun: {
      single: "分类指向未知的微任务",
      multiple: "分类指向 {{total}} 个未知的微任务",
    },
    missingClassification: {
      single: "微任务缺少分类",
      multiple: "{{total}} 个微任务缺少分类",
    },
    unreadTaskSection: {
      single: "任务正文未读全",
      multiple: "{{total}} 个微任务的任务正文未读全",
    },
    duplicateSummary: {
      single: "同一种类提交了多份归纳",
      multiple: "{{total}} 个种类分别提交了多份归纳",
    },
    unknownKind: {
      single: "归纳对应的种类未知",
      multiple: "{{total}} 份归纳对应的种类未知",
    },
    missingSummary: {
      single: "缺少一份归纳",
      multiple: "缺少 {{total}} 份归纳",
    },
    unreadSummarySections: {
      single: "归纳所需的微任务分节未读全",
      multiple: "{{total}} 份归纳所需的微任务分节未读全",
    },
    summaryTooLong: {
      single: "归纳超过字节上限",
      multiple: "{{total}} 份归纳超过字节上限",
    },
    duplicateCitation: {
      single: "归纳重复引用了同一微任务",
      multiple: "{{total}} 份归纳重复引用了微任务",
    },
    deletedCitation: {
      single: "归纳引用的微任务已删除",
      multiple: "{{total}} 份归纳引用了已删除的微任务",
    },
  },
  reasonNoProcesses: "无",
  reasonProcess: "{{executable}}（{{pid}}）",
  reasonFact: "{{name}}：{{value}}",
  reasonParam: {
    "errors": "问题",
    "access": "权限",
    "adapter": "执行适配器",
    "bound": "边界",
    "buddy": "Buddy",
    "buddyId": "Buddy 标识",
    "bytes": "字节",
    "catalogReadAt": "目录读取",
    "cause": "原因",
    "collection": "集合",
    "conflictIds": "冲突",
    "continuationId": "续接",
    "count": "数量",
    "disposition": "结果",
    "enabled": "启用",
    "errorCode": "错误代码",
    "harness": "Harness",
    "kind": "类型",
    "leadRunId": "Lead 微任务",
    "legalEfforts": "合法推理强度",
    "limit": "上限",
    "missingCapabilities": "缺少的能力",
    "operation": "操作",
    "paths": "路径",
    "recordId": "记录",
    "requiredCapability": "所需能力",
    "retryAt": "重试时间",
    "shape": "形状",
    "total": "总数",
    "unfinished": "未完成的微任务"
  },
  reasonValue: {
    "violation": {
      "type": "必须是文字",
      "empty": "不能为空",
      "length": "最多 64 个字符",
      "format": "不能含“ / ”、方括号或控制字符"
    },
    "yes": "是",
    "no": "否",
    "operation": {
      "probe": "检测",
      "account-read": "账户读取"
    },
    "bound": {
      "disabled": "已停用",
      "unavailable": "不可用",
      "excluded": "已排除",
      "capability-missing": "缺少能力",
      "identity-changed": "身份已变化",
      "constraints": "约束不符",
      "not-pinned": "未被固定选择",
      "harness-unavailable": "harness 不可用",
      "quota-exhausted": "额度已耗尽",
      "not-a-candidate": "不在候选内"
    },
    "disposition": {
      "completed": "完成",
      "waiting": "等待",
      "assistance": "协助",
      "attention": "关注"
    },
    "state": {
      "queued": "排队",
      "executing": "执行中",
      "waiting-owned": "等待名下微任务",
      "awaiting-host": "等待 Host",
      "delivered": "待验收",
      "accepted": "已验收",
      "interrupted": "已打断",
      "cancelled": "已取消",
      "failed": "失败"
    }
  },
  identifier: { copy: "复制标识 {{value}}", copied: "已复制", failed: "复制失败，请重试" },
  actor: {
    unknownOrigin: "未记录发起者", microTask: "微任务 {{id}}",
    events: {
      dispatch: "{{time}} {{role}} 派发「{{title}}」",
      decide: "{{time}} {{role}} 处置了「{{title}}」的工作区冲突",
      continue: "{{time}} {{role}} 续接「{{title}}」", integrate: "{{time}} {{role}} 整合了「{{title}}」的产出",
      accept: "{{time}} {{role}} 验收通过「{{title}}」", reject: "{{time}} {{role}} 对「{{title}}」提出验收问题",
      stop: "{{time}} {{role}} 停止了「{{title}}」", console: "{{time}} 控制台停止了「{{title}}」",
      service: "{{time}} 服务停止了「{{title}}」", unknown: "{{time}} 停止了「{{title}}」（发起者未知）",
      takeover: "{{time}} {{role}} 接管了「{{title}}」", other: "{{time}} {{role}} {{action}}「{{title}}」",
    },
    unrecorded: "未记录", identity: "{{role}} · {{id}}", recordedBy: "记录来源",
    markerIdentity: "{{sentence}}，记录来源 {{actor}}", origin: "发起 {{role}}", reason: "停止理由",
    roles: { host: "Host", lead: "Lead", console: "控制台", service: "服务", workflow: "黑板", bridge: "桥接" },
    stop: { host: "由 Host 停止", lead: "由 Lead 停止", console: "从控制台停止", service: "由服务停止", workflow: "由黑板停止", bridge: "由桥接停止", "node-owner": "由远端节点所有者停止", unknown: "已停止（发起者未知）" },
    interrupt: { host: "由 Host 打断", lead: "由 Lead 打断", console: "从控制台打断", service: "由服务打断", workflow: "由黑板打断", bridge: "由桥接打断", "node-owner": "由远端节点所有者打断", unknown: "已打断（发起者未知）" },
    cancel: { host: "由 Host 取消", lead: "由 Lead 取消", console: "从控制台取消", service: "由服务取消", workflow: "由黑板取消", bridge: "由桥接取消", "node-owner": "由远端节点所有者取消", unknown: "已取消（发起者未知）" },
  },
  /** A length of time: the number comes first, then the unit. */
  duration: { hour: "{{n}} 时", minute: "{{n}} 分", second: "{{n}} 秒" },
  relative: { second: "{{n}} 秒前", minute: "{{n}} 分钟前", hour: "{{n}} 小时前", day: "{{n}} 天前" },
  skipToContent: "跳至主要内容",
  timelineFix: {
    fixes: "修正 {{title}}",
    fixedBy: "有 {{count}} 项修正",
    target: "被修正的微任务",
  },
  nav: { mesh: "Mesh",
    label: "主要导航",
    tasks: "任务",
    buddies: "Buddy",
    settings: "设置",
    pendingHost: "等待 Host 决定的微任务",
    unsaved: "有未保存的修改",
  },
  connection: {
    lost: "连接中断",
    retry: "重试连接",
  },
  runtimeUpdated: {
    message: "控制台已更新，刷新后使用新版本",
    refresh: "刷新",
  },
  reminders: {
    overdue: "已超过预期",
    possiblyStuck: "疑似停滞",
  },
  macroWork: {
    pause: "暂停", resume: "继续", end: "结束",
    pausing: "暂停中", paused: "已暂停",
    title: "结束宏任务", cancel: "取消", confirm: "确认结束",
    scope: "没了结的微任务会先被打断，再写上你在控制台结束它们的取消决定，检出随后回收。已交付的留给 Host 验收。结束不能撤销。",
    scopeUnfinished: "结束 {{count}} 个微任务", scopeDelivered: "保留 {{count}} 个已交付微任务",
    pauseUnknown: "暂停的结果未知，可能已生效；可以重试同一请求或刷新核对。",
    resumeUnknown: "继续的结果未知，可能已生效；可以重试同一请求或刷新核对。",
    endUnknown: "结束的结果未知，可能已生效；可以重试同一请求或刷新核对。",
  },
  draft: {
    label: "未保存的修改",
    unsaved: "{{n}} 项未保存",
    unresolved: "保存结果待核对",
    save: "保存",
    saving: "正在保存…",
    retry: "重试同一保存",
    discard: "放弃",
    unresolvedNote: "保存结果未知，可能已生效；请核对后重试。",
    unavailable: {
      connection: "连接中断；请重试连接，草稿已保留。",
      login: "浏览器授权已失效；请运行 hey-my-buddy console 重新授权，草稿已保留。",
    },
    reload: "重新读取设置",
  },
  startup: {
    entryUnavailable: "控制台入口已失效或暂不可用", reopenCommand: "hey-my-buddy console",
    connecting: "正在连接本地黑板",
    waiting: "正在连接…",
    failed: "暂时无法连接黑板",
    reconnect: "重新连接",
  },
};
