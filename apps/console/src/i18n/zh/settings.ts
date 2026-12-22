export default {
  title: "设置", theme: "主题", language: "语言", light: "浅色", dark: "深色", system: "跟随系统", browser: "跟随浏览器", chinese: "中文", english: "English",
  mesh: {
    title: "Mesh",
    enable: "启用 Mesh",
    description: "开启后在顶栏显示 Mesh 界面，用于通过桥接器连接多台个人设备并协同执行任务。",
    openMesh: "打开 Mesh",
    lockedBoth: "如需停用 Mesh，请先在 Mesh 中解绑全部设备并移除全部桥接器。",
    lockedBridges: "仍有已配置的桥接器保持后台连接；如需停用 Mesh，请先在 Mesh 中移除全部桥接器。",
    lockedNodes: "仍有已绑定设备；如需停用 Mesh，请先在 Mesh 中解绑全部设备。",
  },
  access: {
    title: "访问", allowAuthorized: "只允许已授权的浏览器",
    description: "开启后，新浏览器须经 hey-my-buddy console 给出的链接授权才能打开控制台。本机有其他账户，或端口转发至其他机器时应开启。",
    sessionData: "会话可能包含命令输入输出等敏感内容，默认仅在本机控制台显示；同一微任务重建会话续接（含跨提供方切换）时，Worker 可按需读取先前尝试的非推理记录，内容会流向当前执行的模型提供方。会话不进入备份或导出，不提供给路由、维护与画像面，随所属宏任务删除。",
    browsers: "已授权的浏览器", current: "当前", revoke: "撤销", revokeBrowser: "撤销浏览器 {{id}}", revokeCurrent: "撤销当前浏览器",
    confirmTitle: "撤销当前浏览器？", confirmBody: "撤销后，此浏览器无法继续操作控制台；运行 hey-my-buddy console 并使用其链接可重新授权。", cancel: "取消", confirm: "确认撤销",
    enabled: "已开启浏览器授权，当前浏览器已授权。", disabled: "已关闭浏览器授权，原有授权均已撤销。", revoked: "已撤销该浏览器的授权。", loggedOut: "已撤销当前浏览器；运行 hey-my-buddy console 重新授权。",
    unavailable: "访问设置暂不可用，请刷新控制台。", disconnected: "连接中断或当前浏览器无权修改。", busy: "正在保存访问设置。", loggedOutReason: "当前浏览器的授权已撤销，请重新授权。",
  },
  reminders: {
    title: "提醒", possiblyStuck: "疑似停滞", minutesWithoutProgress: "分钟无进展", silenceMinutes: "静默提醒阈值（分钟）",
    description: "执行持续无进展达到此时长，即标记为疑似停滞。", range: "请输入 1 至 1440 的整数分钟。", currentDuration: "当前保存值为 {{duration}}；请输入整数分钟才能修改。",
    save: "保存", saving: "保存中", saved: "提醒设置已保存。", unavailable: "提醒设置暂不可用，请刷新控制台。", disconnected: "连接中断或当前浏览器无权修改。", unchanged: "没有需要保存的改动。", busy: "正在保存提醒设置。", unsaved: "未保存",
  },
  version: {
    available: "PyPI 已发布版本 {{version}}",
    title: "版本", software: "软件版本", installedAt: "安装时间", details: "详细信息", contract: "契约版本", schema: "schema", sourceCommit: "来源提交", unrecorded: "未记录",
    runningSource: "正在运行（源码）", installedRuntime: "已安装运行时", loading: "正在读取版本…", unread: "尚未读取版本", failed: "无法读取版本：{{error}}",
  },
};
