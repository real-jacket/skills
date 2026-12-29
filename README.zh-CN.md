# Skills

**中文** · [English](README.md)

个人收集的可复用 [Agent Skills](https://agentskills.io/specification) —— 每个 skill 都是自包含的文件夹，包含指令、脚本和参考资料，让编码 Agent 掌握某项具体工作的正确做法。

所有技能遵循开放的 `SKILL.md` 约定。Claude Code、Codex、Cursor 等宿主可以读取技能说明。自动投递等功能取决于宿主提供的工具。

## 技能列表

| Skill | 作用 |
| --- | --- |
| [`codex-flow`](skills/codex-flow/SKILL.md) | 在 Codex App 当前对话启动团队。每个任务独立实施，可调实施并发和 Reviewer 数量，看板默认只读。 |
| [`macos-proxy-leak-audit`](skills/macos-proxy-leak-audit/SKILL.md) | 排查 macOS 上 Clash Verge / TUN 场景的 WebRTC 与 DNS 泄漏，追溯系统 DNS 的真实来源，并隔离境外浏览器而不影响国内 WebRTC。 |

### [codex-flow](skills/codex-flow/SKILL.md)

[安装技能](#安装)后，在 Codex App 中打开 Git 项目。当前对话成为 Lead，项目从对话工作目录识别。团队共用一台 Mac 或 Linux 主机，需要 Python 3.9+ 和较新版本的 Git。Rex 可选。

#### 启动团队

> `$codex-flow` 在当前项目建队，创建或复用一个独立 Reviewer，允许派发、送审、返修、复审和结果通知，打开只读看板。

接下来直接在 Lead 对话里交代任务。

> 给搜索补一个回归测试。用独立工作树，允许本地提交。把审查和测试结果发回这里，等我确认合入。

Lead 先把任务放入任务栈，有空位时再为它新建独立实施对话。默认可同时实施 2 个任务，常驻 1 位 Reviewer。副手只在明确指定时参与。

#### 启用自动调度

> 打开托管控制看板。有空位时，自动派发已确认的搜索测试任务，目标分支为 main。允许创建独立工作树和实施对话并发送交接通知。其他任务仍由我手动安排。

Lead 登记范围后即可返回。自动调度需要明确授权和可用的桌面连接。只读看板和普通控制看板都不会自动派发。请保持看板服务运行，连续 30 分钟没有请求时服务会退出。[配置和恢复](skills/codex-flow/references/handoffs.md#automatic-dispatch)

- **实施名额**可设为 1–64 个，默认 2 个。等待返修的任务优先。只登记标题的任务保留手动派发方式，排在前面时会占用可派发位置。调低上限不会中断在办任务。
- **结果补发**会按顺序处理 Lead 忙时积压的审批和阻塞通知。看板唤醒原发送方，由其确认 Lead 空闲后用原事件 ID 投递。只有 `received` 表示对方已接收。[补发规则](skills/codex-flow/references/handoffs.md#deferred-lead-results)
- **实施状态同步**会识别原实施对话中的修改请求，更新画布、列表和名额。过短的对话轮次或含义模糊的措辞可能漏判。手动恢复前先查 `$codex-flow status`。方案审定与实施授权仍需分别确认。[识别范围和限制](skills/codex-flow/references/handoffs.md#direct-follow-ups)

#### 审查与验证

- 实施对话将具体提交直接送入共享审查队列。每位 Reviewer 按送审顺序取任务，一次审查一个。
- Reviewer 把返修意见直接发回原实施对话，修复后重新排到队尾。审查通过或遇到阻塞时，交给 Lead 验证或决策。
- 输入 `$codex-flow status` 可查看现状，再次启动会复用团队。也可以直接告诉 Lead “把实施上限调到 3，增加一位临时 Reviewer，打开控制看板。”每位临时 Reviewer 都有独立对话，调减时会先完成手上的审查再退出。

#### 使用看板

| 模式 | 能做什么 |
| --- | --- |
| 离线演示 | 用浏览器打开本地的 [board.html](skills/codex-flow/assets/board.html)，或在仓库根目录运行 `python3 -I -B skills/codex-flow/scripts/board.py --demo`。可播放或逐步查看虚构任务的流转。 |
| 只读看板（默认） | 在画布追踪任务流转，在列表展开交接记录和验证证据。切换时保留画布缩放与位置、列表筛选与展开状态，以及各自的滚动位置。重新加载页面后重置。 |
| 私有控制看板 | 调整并发，逐项确认符合条件的本地快进合并、结束任务和清理工作树。结束后可归档该任务的实施对话。永久删除已归档对话需要另行输入任务编号确认。两项对话操作都保留代码和任务历史。 |

请勿分享实时看板链接。[托管控制看板](skills/codex-flow/references/handoffs.md#desktop-archive)启动时连接 Codex 客户端，Lead 空闲时也能归档。若宿主任务已结束，可让 Lead 重新打开看板。

[交接指南](skills/codex-flow/references/handoffs.md)涵盖建队、[看板操作](skills/codex-flow/references/handoffs.md#local-browser-board)和异常恢复。送审、返修等通知需要活跃且获授权的对话、可信的当前对话 ID 和 Codex App 对话工具，其他客户端可以手动交接。技能不会自动合并。独立的 Codex 审查不能替代跨模型审查要求。

### [macos-proxy-leak-audit](skills/macos-proxy-leak-audit/SKILL.md)

代理出口显示在法兰克福，但 WebRTC 测试仍然暴露出你的真实地址。这个 skill 负责找出原因。

- 追溯系统 DNS 的真实来源，包括 Clash Verge 的 TUN 助手写入的 `114.114.114.114` 占位地址 —— 它看起来像泄漏，但通常并不是
- 检查 IPv6 旁路、scoped resolver、TUN 路由，以及 PAC / WPAD 残留配置
- 解释为什么国内 STUN 服务器会走 `DIRECT` 从而暴露真实 IPv4，并只隔离境外浏览器（Chrome 独立 profile 配合 WebRTC 限制扩展，或 Firefox profile 设置 `media.peerconnection.enabled=false`），同时保持国内 WebRTC 可用
- 复测代理出口与递归解析器，并在改动前先写好回滚方案
- 默认只读；任何系统或 Clash 改动都需要明确确认

附带：只读审计脚本、取证命令参考、Clash Verge DNS/TUN 模型说明。

## 安装

### 任意 Agent（skills CLI）

```bash
npx skills add real-jacket/skills
```

交互式选择 skill 和 Agent，或直接安装指定的一个：

```bash
npx skills add real-jacket/skills --skill macos-proxy-leak-audit -a claude-code
npx skills add real-jacket/skills --skill codex-flow -a codex
```

加 `-g` 可安装到所有项目而不是当前项目。

### Claude Code（插件市场）

```bash
/plugin marketplace add real-jacket/skills
/plugin install macos-proxy-leak-audit@jacket-skills
```

### 手动安装

把 skill 目录复制或软链接到你的 Agent skills 目录：

```bash
cp -R skills/macos-proxy-leak-audit <your-agent-skills-dir>/
```

具体路径因宿主而异，这里刻意不写死。覆盖已有的同名 skill 前请先备份。

## 目录结构

```text
skills/<skill-name>/
├── SKILL.md          # 必需：YAML frontmatter + 指令
├── references/       # 可选：按需加载的详细资料
├── scripts/          # 可选：确定性脚本
└── assets/           # 可选：复制到输出中的文件
```

`SKILL.md` 的 frontmatter 包含 `name`（小写 kebab-case，与目录名一致）和 `description`（说明做什么，以及哪些说法应该触发它）。其余部分都是可选的。

设计原则是渐进式披露：只有 `name` 和 `description` 会常驻 Agent 上下文；skill 被触发时才加载正文；`references/` 仅在 Agent 判断需要时才加载。所以 `SKILL.md` 保持精简，细节放在 references 里。

## 仓库结构

```text
skills/
├── .claude-plugin/
│   └── marketplace.json   # 使仓库可作为插件市场安装
├── .github/workflows/
│   └── validate.yml       # CI 执行结构校验、Python 测试和 ShellCheck
├── skills/
│   ├── codex-flow/
│   └── macos-proxy-leak-audit/
├── tests/
│   ├── test_codex_board.py
│   └── test_codex_flow.py
├── scripts/
│   └── validate-skills.mjs
├── template/
│   └── SKILL.md           # 新建 skill 的起点
├── LICENSE
├── README.md
└── README.zh-CN.md
```

## 新增一个 skill

1. 复制 `template/` 到 `skills/<skill-name>/`，目录名必须与 frontmatter 的 `name` 完全一致。
2. 在 `.claude-plugin/marketplace.json` 中添加对应条目。
3. 提交前先校验：

   ```bash
   node scripts/validate-skills.mjs
   python3 -B -m unittest discover -s tests -q
   ```

校验器会检查：frontmatter 能否解析、name 是否与目录名一致、description 是否足够长以保证可靠触发、`SKILL.md` 中提到的每个 `references/` 与 `scripts/` 路径是否真实存在、随附脚本是否可执行，以及 `marketplace.json` 是否恰好列出了实际存在的 skill。CI 还会运行 ShellCheck 和 Codex Flow 测试。测试需要 Python 3.11+，使用临时 Git 工作树和模拟对话工具。界面与消息投递的验证步骤见[客户端检查](skills/codex-flow/references/handoffs.md#client-checks)。

## 安全说明

- `codex-flow` 在 `~/.local/state/codex-flow/` 按 Git 项目保存明文简报、对话 ID 和交接记录。请勿填入密钥，分享结果前先脱敏。
- `skills/macos-proxy-leak-audit/scripts/audit-macos-leaks.sh` 是只读的，不会修改网络设置。
- 其输出包含本地网络信息，分享前请先审阅并脱敏。
- 任何 `networksetup -set*`、Clash 配置修改或重启都需要明确确认 —— skill 会指示 Agent 先询问。
- 仓库中不包含任何个人公网 IP、UUID、订阅链接或凭证。

使用任何 skill 前请自行审阅：skill 会以你授予 Agent 的权限运行。

## License

[MIT](LICENSE) © real-jacket
