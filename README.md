# Skills

[中文](README.zh-CN.md) · **English**

A personal collection of reusable [Agent Skills](https://agentskills.io/specification) — portable, self-contained folders of instructions, scripts, and references that teach a coding agent how to do a specific job well.

Each skill follows the open `SKILL.md` convention. Claude Code, Codex, Cursor and other compatible hosts can read the instructions. Features such as addressed message delivery depend on the tools available in the host.

## Skills

| Skill | What it does |
| --- | --- |
| [`codex-flow`](skills/codex-flow/SKILL.md) | Launch a Codex App team from the current conversation. Each task has its own implementation thread, Reviewers check exact commits and a local board tracks progress. |
| [`macos-proxy-leak-audit`](skills/macos-proxy-leak-audit/SKILL.md) | Audits WebRTC and DNS leaks on macOS behind Clash Verge / TUN, traces where system DNS really comes from, and isolates the foreign browser without breaking domestic WebRTC. |

### [codex-flow](skills/codex-flow/SKILL.md)

[Install the skill](#install), then open a Git project in Codex App. The current conversation becomes Lead and identifies the project from its working directory. Use one macOS or Linux host with Python 3.9+ and a recent Git. Rex is optional.

#### Start a team

> `$codex-flow` Start a team for this project. Create or reuse one independent Reviewer. Allow assignment, review, revision and result messages. Open the read-only board.

Give Lead a task in the same conversation.

> Add a regression test for search. Use an isolated worktree and allow local commits. Return the review and test results here and wait for my merge decision.

Lead puts the task on the stack, then opens a dedicated implementation conversation when a slot is free. The default is two implementation slots and one permanent Reviewer. A deputy participates only on request.

#### Enable automatic dispatch

> Open a managed control board. Automatically assign the approved search test on main when a slot opens. Allow a separate worktree, a dedicated conversation and handoff messages. Keep other tasks manual.

Lead records the scope and returns immediately. The managed board needs a live desktop connection and explicit dispatch permission. A viewer or a control board alone leaves dispatch off. Keep the board service running. It stops after 30 minutes without requests. [Setup and recovery](skills/codex-flow/references/handoffs.md#automatic-dispatch)

- **Capacity.** Set 1–64 implementation slots (default 2). Waiting repairs have priority. A title-only task stays manual and can hold a place ahead of scheduled tasks. Lowering the limit lets active tasks finish.
- **Deferred results.** When Lead is busy, the board asks the original sender to retry a pending approval or blocker in queue order. The sender reuses the same event ID after checking Lead is idle. Only `received` confirms receipt. [Retry rules](skills/codex-flow/references/handoffs.md#deferred-lead-results)
- **Direct follow-ups.** A request for changes in the original implementation conversation can update both views and reserve a slot. Short turns or ambiguous wording can escape detection. Check `$codex-flow status` before resuming manually. Design and implementation still require their own approvals. [Detection and limits](skills/codex-flow/references/handoffs.md#direct-follow-ups)

#### Review and verification

- The implementation conversation submits the exact commit directly to the shared review queue. Each Reviewer takes one task at a time in submission order.
- Reviewers send changes directly back to the original conversation. Revised commits rejoin the end of the queue. Approvals and blockers go to Lead for verification or a decision.
- Ask `$codex-flow status` to inspect the team. Launching again reuses it. To adjust capacity, tell Lead “Set the implementation limit to three, add one temporary Reviewer and open the control board.” Each temporary Reviewer gets a separate conversation and finishes any current review before retiring.

#### Use the board

| Mode | What you can do |
| --- | --- |
| Demo | Open the local copy of [board.html](skills/codex-flow/assets/board.html) or run `python3 -I -B skills/codex-flow/scripts/board.py --demo` from the repository root. Play or step through fictional tasks. |
| Read-only (default) | Follow handoffs on the canvas (画布) and inspect evidence in the list (列表). Switching views preserves zoom, pan, list filters, expanded details and each view’s scroll position until you reload. |
| Private controls | Adjust capacity and separately confirm an eligible local fast-forward merge, task closure and worktree cleanup. After closure, archive the task conversation. Permanent deletion requires a further confirmation with the task ID. Both conversation actions preserve code and task history. |

Keep live board links private. The [managed control board](skills/codex-flow/references/handoffs.md#desktop-archive) connects to Codex App at launch and can archive while Lead is idle. If the host job ends, ask Lead to reopen the board.

The [handoff guide](skills/codex-flow/references/handoffs.md) covers setup, [board navigation](skills/codex-flow/references/handoffs.md#local-browser-board) and recovery. Review and revision messages require an active, authorized conversation, a trusted thread ID and Codex App tools. Other clients can use manual handoffs. The skill never merges automatically. Independent Codex review cannot satisfy a cross-family review requirement.

### [macos-proxy-leak-audit](skills/macos-proxy-leak-audit/SKILL.md)

Your proxy exit says Frankfurt, but a WebRTC test still shows your real address. This skill finds out why.

- Traces the true source of system DNS, including the `114.114.114.114` placeholder Clash Verge's TUN helper writes — which looks like a leak but usually is not
- Checks IPv6 bypass, scoped resolvers, TUN routes, and leftover PAC / WPAD configuration
- Explains why CN STUN servers can go `DIRECT` and expose your real IPv4, and isolates just the foreign browser (a Chrome profile with a WebRTC-restriction extension, or a Firefox profile with `media.peerconnection.enabled=false`) while keeping domestic WebRTC working
- Re-tests the proxy exit and the recursive resolver, and documents rollback before changing anything
- Read-only by default; every system or Clash change requires explicit confirmation

Bundled: a read-only audit script, a forensics command reference, and a Clash Verge DNS/TUN model.

## Install

### Any agent (skills CLI)

```bash
npx skills add real-jacket/skills
```

Pick the skills and agents interactively, or install one directly:

```bash
npx skills add real-jacket/skills --skill macos-proxy-leak-audit -a claude-code
npx skills add real-jacket/skills --skill codex-flow -a codex
```

Add `-g` to install for all projects instead of the current one.

### Claude Code (plugin marketplace)

```bash
/plugin marketplace add real-jacket/skills
/plugin install macos-proxy-leak-audit@jacket-skills
```

### Manually

Copy or symlink a skill directory into your agent's skills directory:

```bash
cp -R skills/macos-proxy-leak-audit <your-agent-skills-dir>/
```

The exact path is host-specific and deliberately not hardcoded here. Back up any existing copy first.

## How a skill is laid out

```text
skills/<skill-name>/
├── SKILL.md          # required: YAML frontmatter + instructions
├── references/       # optional: detail loaded only when needed
├── scripts/          # optional: deterministic helpers
└── assets/           # optional: files copied into the output
```

`SKILL.md` frontmatter carries `name` (lowercase kebab-case, matching the directory) and `description` (what it does plus the exact phrases that should trigger it). Everything else is optional.

The design rule is progressive disclosure: only the `name` and `description` sit in the agent's context permanently. The body loads when the skill triggers, and `references/` loads only if the agent decides it needs it. That is why `SKILL.md` stays short and the detail lives in references.

## Repository layout

```text
skills/
├── .claude-plugin/
│   └── marketplace.json   # makes the repo installable as a plugin marketplace
├── .github/workflows/
│   └── validate.yml       # CI runs validation, Python tests and ShellCheck
├── skills/
│   ├── codex-flow/
│   └── macos-proxy-leak-audit/
├── tests/
│   ├── test_codex_board.py
│   └── test_codex_flow.py
├── scripts/
│   └── validate-skills.mjs
├── template/
│   └── SKILL.md           # starting point for a new skill
├── LICENSE
├── README.md
└── README.zh-CN.md
```

## Adding a skill

1. Copy `template/` to `skills/<skill-name>/` and keep the directory name identical to the frontmatter `name`.
2. Add the entry to `.claude-plugin/marketplace.json`.
3. Validate before committing:

   ```bash
   node scripts/validate-skills.mjs
   python3 -B -m unittest discover -s tests -q
   ```

The validator checks that frontmatter parses, the name matches the directory, the description is long enough to trigger reliably, every `references/` and `scripts/` path mentioned in `SKILL.md` actually exists, bundled scripts are executable, and `marketplace.json` lists exactly the skills that exist. CI also runs ShellCheck and the Codex Flow tests. The tests require Python 3.11+ and use temporary Git worktrees and simulated conversation tools. See the [client checks](skills/codex-flow/references/handoffs.md#client-checks) for UI and delivery verification.

## Safety

- `codex-flow` stores plaintext briefs, thread IDs and handoffs per Git project in `~/.local/state/codex-flow/`. Keep secrets out of the notes and redact output before sharing.
- `skills/macos-proxy-leak-audit/scripts/audit-macos-leaks.sh` is read-only. It does not change network settings.
- Its output contains local network details. Review and redact before sharing.
- Any `networksetup -set*`, Clash config edit, or restart requires explicit confirmation — the skill instructs the agent to ask first.
- No personal public IPs, UUIDs, subscription URLs, or credentials are stored in this repository.

Review any skill before use: skills run with the permissions you give your agent.

## License

[MIT](LICENSE) © real-jacket
