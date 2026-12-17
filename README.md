# code-performance

A [Claude Code](https://claude.com/claude-code) skill that finds ways to make existing code **faster or
lighter without changing what it does**, and shows them as a one-screen terminal dashboard. Sibling of
[code-audit](https://github.com/LaptopKing/code-audit): same dashboard style, different question.

Supports the same languages as code-audit: JavaScript, TypeScript, JSX/TSX, Vue `<script>`, Python,
Go, Rust, Java, Ruby, PHP and shell.

## Try it in 2 seconds (no `ast-grep` or `scc` required)

```bash
python3 scripts/scan.py --demo           # zero-config sample scan + dashboard
python3 scripts/scan.py . --render       # scan any repo and render the leads dashboard
python3 scripts/scan.py . --json         # print facts JSON to stdout
```

## Install

Needs `git`, Python 3.8+ and [ast-grep](https://ast-grep.github.io) (`sg`). Cloning into the skills
folder is the whole install (restart the agent session). Linux, macOS and Windows.

**One command**

```bash
git clone https://github.com/LaptopKing/code-performance ~/.claude/skills/code-performance
```

Windows (PowerShell): `git clone https://github.com/LaptopKing/code-performance $HOME\.claude\skills\code-performance`

**One prompt** (paste into Claude Code or any other agent)

```text
Install the code-performance skill: clone https://github.com/LaptopKing/code-performance into my
agent's skills folder (~/.claude/skills/code-performance for Claude Code) and check that `sg` is installed.
```

**Other agents**

| Agent | Clone into |
|-------|------------|
| Claude Code | `~/.claude/skills/code-performance` |
| Codex, Gemini CLI, OpenCode | `~/.agents/skills/code-performance` |

Update: `git -C ~/.claude/skills/code-performance pull`.
Needed: `brew install ast-grep` (or `npm i -g @ast-grep/cli`, `cargo install ast-grep`).
Optional: `brew install scc hyperfine`. scc adds size and complexity hotspots; hyperfine times the
before and after of `apply`.

## Usage

```text
/code-performance                         review the whole repo
/code-performance src/import              review one folder
why is the mix export slow?               a targeted review of one flow
```

Then type a command to switch pages, no rescan:

| Type | Shows / does |
|------|--------------|
| `show 2` | proposal 2 in full: now, faster way, why the result stays the same, risk, timing |
| `apply 2` | makes change 2, runs the tests and times it before and after; keeps it only if tests pass and it is faster |
| `leads` · `leads harmless` | every suspicious spot the pattern scan found, and what became of it |
| `hotpaths` | where the time goes: the code that runs most |
| `check more spots` | judges the next batch of suspicious spots on a big repo |
| `deep` | opt-in multi-agent review (up to 13 agents, asks first: costs several 100k tokens) |
| `rescan` | run the scan again after code changes |

## Example

code-audit reviewed by this skill (`/code-performance ~/projects/code-audit`), after `apply 1`:

```text
PERFORMANCE · code-audit · 10 files · whole scope · 2026-11-24 10:44
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
WHERE TIME GOES  the 3 security scanners (minutes per audit); everything else takes seconds
FASTER ROUTES    1 found, same results · 1 applied
SPOTS CHECKED    4 suspicious patterns: 0 became routes · 4 harmless
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
     what gets faster                                         runs       work   gain                    where
  1. Run the 3 security scanners at the same time (applied)   often      small  4.78 s→2.27 s timed     scripts/scan.py:500-505
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
timed = measured, others are estimates · unsure = one thing not verified yet
next: show 1 (details) · leads (all spots) · hotpaths
```

The review found one faster route: run the 3 security scanners at the same time. `apply 1` made the
change, kept the 15 tests green and timed it with offline fake scanners: 4.78 s → 2.27 s with the
same findings. The other 4 suspicious spots were checked and are harmless (`leads` shows why).

Suspicious spots come from `scripts/scan.py`: ast-grep rules for patterns that are often slow, such as
a database call, a process start or a list search inside a loop. Each one comes with a code excerpt,
the faster route, and the condition that must hold for the result to stay the same. Claude checks
each spot, then times the best few when that is safe: on copies, under a minute, outputs asserted
equal, repo untouched. A default run uses no subagents, so it stays cheap in tokens. Full agent
instructions: [`SKILL.md`](SKILL.md).

## Tests

```bash
cd scripts && python3 -m unittest test_scan
```
