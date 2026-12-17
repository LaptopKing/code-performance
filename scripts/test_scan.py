"""Tests for scan.py. Run: python3 -m unittest test_scan (from scripts/). Needs ast-grep (sg)."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import scan

SLOW_TS = """
async function f(ids: string[], all: string[]) {
  for (const id of ids) {
    const r = await fetch(id);
    if (all.includes(id)) console.log(r);
  }
  ids.forEach(async (x) => { await db.query(x) });
  const c = JSON.parse(JSON.stringify(ids));
}
for (const v of all.filter(Boolean).sort()) { console.log(v) }
export const w = { watch: { items: { handler() {}, deep: true } } };
function k(rows: any[]) { return rows.reduce((acc, r) => [...acc, r], []); }
"""

FAST_TS = """
async function f(ids: string[], all: string[]) {
  const known = new Set(all);
  const rows = await Promise.all(ids.map((id) => fetch(id)));
  return rows.filter((_, i) => known.has(ids[i]));
}
"""

SLOW_PY = """
import subprocess, re, copy
def g(files):
    for f in files:
        subprocess.run(["ffprobe", f])
        pat = re.compile(f)
    for m in sorted(files):
        print(m)
    return copy.deepcopy(files)
"""

SLOW_GO = """package main
func probe(files []string, known []string) {
	for _, f := range files {
		exec.Command("ffprobe", f).Run()
		re := regexp.MustCompile(f)
		_ = slices.Contains(known, f)
		fh, _ := os.Open(f)
		defer fh.Close()
		_ = re
	}
	for _, k := range sortedKeys(known) {
		fmt.Println(k)
	}
}
"""

SLOW_RS = """fn probe(files: Vec<String>, known: Vec<String>) {
    for f in files.iter() {
        std::process::Command::new("ffprobe").arg(f).output();
        let re = Regex::new(f);
        let ok = known.contains(f);
        let copy = known.clone();
    }
    for k in known.clone() {
        println!("{}", k);
    }
}
"""

SLOW_JAVA = """class A {
    void probe(List<String> files, List<String> known) throws Exception {
        for (String f : files) {
            new ProcessBuilder("ffprobe", f).start();
            Pattern p = Pattern.compile(f);
            boolean ok = known.contains(f);
            stmt.executeQuery("select 1");
        }
        files.forEach(f -> Collections.sort(known));
    }
}
"""

SLOW_RB = """def probe(files, known)
  files.each do |f|
    system("ffprobe", f)
    User.find_by(name: f)
    known.include?(f)
  end
  for k in known.sort
    puts k
  end
end
"""

SLOW_PHP = """<?php
function probe($files, $known, $db) {
    $all = [];
    foreach ($files as $f) {
        shell_exec("ffprobe " . $f);
        in_array($f, $known);
        $all = array_merge($all, [$f]);
        $db->query("select 1");
    }
}
"""

SLOW_SH = """probe_all() {
  for f in *.wav; do
    ffprobe "$f"
    curl -s "http://x/$f"
    echo "$f"
  done
}
"""

SLOW_VUE = """<template><div/></template>
<script setup lang="ts">
async function h(xs) {
  for (const x of xs) { await load(x) }
}
</script>
"""


@unittest.skipUnless(shutil.which("sg"), "ast-grep (sg) not installed")
class SmellTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="perf-scan-"))
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        files = {"slow.ts": SLOW_TS, "fast.ts": FAST_TS, "slow.py": SLOW_PY, "c.vue": SLOW_VUE, "slow.go": SLOW_GO,
                 "slow.rs": SLOW_RS, "Slow.java": SLOW_JAVA, "slow.rb": SLOW_RB, "slow.php": SLOW_PHP,
                 "slow.sh": SLOW_SH, "slow_test.go": SLOW_GO}
        for name, body in files.items():
            (self.root / name).write_text(body)
        (self.root / "slow.test.ts").write_text(SLOW_TS)  # tests are not a target
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "dep.js").write_text("for (;;) { await x() }")
        hits, note = scan.run_smells(self.root, [self.root])
        self.assertEqual(note, "")
        self.found = {(h["rule"], h["file"], h["line"]) for h in hits}

    def test_every_planted_smell_is_found(self):
        want = {
            ("await-in-loop", "slow.ts", 4), ("http-in-loop", "slow.ts", 4),
            ("lookup-in-loop", "slow.ts", 5), ("await-in-loop", "slow.ts", 7),
            ("query-in-loop", "slow.ts", 7), ("deep-copy", "slow.ts", 8),
            ("deep-watch", "slow.ts", 11), ("copy-in-loop", "slow.ts", 12),
            ("spawn-in-loop", "slow.py", 5), ("regex-in-loop", "slow.py", 6),
            ("deep-copy", "slow.py", 9), ("await-in-loop", "c.vue", 4),
        }
        self.assertEqual(want - self.found, set())

    def test_every_language_code_audit_covers_has_leads(self):
        want = {
            ("spawn-in-loop", "slow.go", 4), ("regex-in-loop", "slow.go", 5), ("lookup-in-loop", "slow.go", 6),
            ("defer-in-loop", "slow.go", 8),
            ("spawn-in-loop", "slow.rs", 3), ("regex-in-loop", "slow.rs", 4), ("lookup-in-loop", "slow.rs", 5),
            ("clone-in-loop", "slow.rs", 6),
            ("spawn-in-loop", "Slow.java", 4), ("regex-in-loop", "Slow.java", 5),
            ("lookup-in-loop", "Slow.java", 6), ("query-in-loop", "Slow.java", 7), ("sort-in-loop", "Slow.java", 9),
            ("spawn-in-loop", "slow.rb", 3), ("query-in-loop", "slow.rb", 4), ("lookup-in-loop", "slow.rb", 5),
            ("spawn-in-loop", "slow.php", 5), ("lookup-in-loop", "slow.php", 6), ("copy-in-loop", "slow.php", 7),
            ("query-in-loop", "slow.php", 8),
            ("spawn-in-loop", "slow.sh", 3), ("http-in-loop", "slow.sh", 4),
        }
        self.assertEqual(want - self.found, set())
        others = {f for f in self.found if f[1].split(".")[-1] in ("go", "rs", "java", "rb", "php", "sh")}
        self.assertEqual(others - want, set(), "loop headers, builtins like echo, and _test.go stay quiet")

    def test_fast_code_and_node_modules_stay_quiet(self):
        noisy = {f for f in self.found if f[1] == "fast.ts"}
        # Promise.all(ids.map(fetch)) is a fetch inside a map callback: the one accepted lead in fast.ts
        self.assertEqual({f[0] for f in noisy}, {"http-in-loop"})
        self.assertFalse(any("node_modules" in f[1] for f in self.found))
        self.assertFalse(any(f[1] == "slow.test.ts" for f in self.found))

    def test_loop_header_work_runs_once_and_is_not_a_lead(self):
        self.assertNotIn(("lookup-in-loop", "slow.ts", 10), self.found)
        self.assertNotIn(("sort-in-loop", "slow.ts", 10), self.found)
        self.assertNotIn(("sort-in-loop", "slow.py", 7), self.found)

    def test_each_hit_is_counted_once_per_line(self):
        hits, _ = scan.run_smells(self.root, [self.root])
        keys = [(h["rule"], h["file"], h["line"]) for h in hits]
        self.assertEqual(len(keys), len(set(keys)))


class LeadTest(unittest.TestCase):
    def test_hits_in_one_function_become_one_ranked_lead_with_excerpt(self):
        root = Path(tempfile.mkdtemp(prefix="perf-leads-"))
        (root / "routes").mkdir()
        (root / "routes" / "a.ts").write_text(
            "export async function load(ids) {\n  for (const id of ids) {\n    await get(id);\n"
            "    await put(id);\n  }\n}\n")
        (root / "scripts").mkdir()
        (root / "scripts" / "b.py").write_text("import copy\ndef once(x):\n    return copy.deepcopy(x)\n")
        hits = [{"rule": "await-in-loop", "file": "routes/a.ts", "line": 3, "code": "await get(id);"},
                {"rule": "await-in-loop", "file": "routes/a.ts", "line": 4, "code": "await put(id);"},
                {"rule": "deep-copy", "file": "scripts/b.py", "line": 3, "code": "copy.deepcopy(x)"}]
        leads = scan.build_leads(hits, root)
        self.assertEqual([g["id"] for g in leads], ["L1", "L2"])
        first = leads[0]
        self.assertEqual((first["rule"], first["fn"], first["lines"], first["heat"]),
                         ("await-in-loop", "load", [3, 4], "hot"))
        self.assertTrue(any("await get(id)" in ln for ln in first["excerpt"]))
        self.assertEqual((leads[1]["fn"], leads[1]["heat"]), ("once", "cold"))
        text = scan.leads_text(leads, "")
        self.assertIn("L1 await-in-loop [io, hot] routes/a.ts:3,4 in load() ×2", text)
        self.assertIn("route: run the items concurrently (Promise.all", text)

    def test_every_rule_names_a_known_specialist_and_has_route_and_check(self):
        for rid, r in scan.RULES.items():
            self.assertIn(r["specialist"], scan.SPECIALISTS, rid)
            self.assertTrue(r["route"] and r["check"], rid)

    def test_invalid_scope_exits_nonzero(self):
        import subprocess
        import sys
        res = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "scan.py"), "/nonexistent/path/xyz"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("scope path not found", res.stderr)

    def test_render_missing_and_corrupt_facts_exits_cleanly(self):
        import subprocess
        import sys
        render_py = str(Path(__file__).resolve().parent / "render.py")
        missing = subprocess.run([sys.executable, render_py, "/nonexistent/facts.json"], capture_output=True, text=True)
        self.assertEqual(missing.returncode, 1)
        self.assertNotIn("Traceback", missing.stdout + missing.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json")
            corrupt = subprocess.run([sys.executable, render_py, str(bad)], capture_output=True, text=True)
            self.assertEqual(corrupt.returncode, 1)
            self.assertNotIn("Traceback", corrupt.stdout + corrupt.stderr)


class FallbackSmellTest(unittest.TestCase):
    def test_stdlib_fallback_detects_smells_without_sg(self):
        from unittest.mock import patch
        root = Path(tempfile.mkdtemp(prefix="perf-fallback-"))
        files = {
            "slow.ts": SLOW_TS, "slow.py": SLOW_PY, "c.vue": SLOW_VUE,
            "slow.go": SLOW_GO, "slow.rs": SLOW_RS, "slow.sh": SLOW_SH,
        }
        for name, body in files.items():
            (root / name).write_text(body)
        (root / "slow.test.ts").write_text(SLOW_TS)
        (root / "node_modules").mkdir()
        (root / "node_modules" / "dep.js").write_text("for (;;) { await x() }")

        with patch("scan.shutil.which", return_value=None):
            hits, note = scan.run_smells(root, [root])

        self.assertIn("stdlib fallback", note)
        found = {(h["rule"], h["file"], h["line"]) for h in hits}
        want = {
            ("await-in-loop", "slow.ts", 4), ("http-in-loop", "slow.ts", 4),
            ("lookup-in-loop", "slow.ts", 5), ("await-in-loop", "slow.ts", 7),
            ("query-in-loop", "slow.ts", 7), ("deep-copy", "slow.ts", 8),
            ("deep-watch", "slow.ts", 11),
            ("spawn-in-loop", "slow.py", 5), ("regex-in-loop", "slow.py", 6),
            ("deep-copy", "slow.py", 9), ("await-in-loop", "c.vue", 4),
            ("spawn-in-loop", "slow.go", 4), ("defer-in-loop", "slow.go", 8),
            ("spawn-in-loop", "slow.rs", 3), ("clone-in-loop", "slow.rs", 6),
            ("spawn-in-loop", "slow.sh", 3), ("http-in-loop", "slow.sh", 4),
        }
        self.assertEqual(want - found, set())
        self.assertNotIn(("sort-in-loop", "slow.py", 7), found)
        self.assertFalse(any("node_modules" in f[1] for f in found))
        self.assertFalse(any(f[1] == "slow.test.ts" for f in found))

    def test_inventory_fallback_without_scc(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="perf-inv-") as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def f():\n    return 1\n")
            (root / "index.ts").write_text("export const x = 1;\n")
            with patch("scan.run_scc", return_value=None):
                inv = scan.inventory([root], root)
            self.assertEqual(inv["files"], 2)
            self.assertEqual(inv["code_lines"], 3)
            langs = {entry["lang"] for entry in inv["languages"]}
            self.assertEqual(langs, {"Python", "TypeScript"})

    def test_demo_mode_renders_overview_and_leads(self):
        import sys

        proc = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("scan.py")), "--demo"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PERFORMANCE · demo-app", proc.stdout)
        self.assertIn("2 files", proc.stdout)
        self.assertIn("SUSPICIOUS SPOTS", proc.stdout)
        self.assertIn("await in loop", proc.stdout)
        self.assertIn("spawn in loop", proc.stdout)

    def test_render_and_json_cli_modes(self):
        import json
        import sys

        with tempfile.TemporaryDirectory(prefix="perf-cli-") as tmp:
            root = Path(tmp)
            (root / "worker.py").write_text(
                "import subprocess\ndef run(xs):\n    for x in xs:\n        subprocess.run(['echo', x])\n"
            )
            scan_py = Path(__file__).with_name("scan.py")
            r_proc = subprocess.run(
                [sys.executable, str(scan_py), str(root), "--render"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r_proc.returncode, 0, r_proc.stderr)
            self.assertIn("SUSPICIOUS SPOTS", r_proc.stdout)
            self.assertIn("spawn in loop", r_proc.stdout)

            j_proc = subprocess.run(
                [sys.executable, str(scan_py), str(root), "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(j_proc.returncode, 0, j_proc.stderr)
            data = json.loads(j_proc.stdout)
            self.assertGreaterEqual(data["inventory"]["files"], 1)
            self.assertTrue(any(g["rule"] == "spawn-in-loop" for g in data["leads"]))

    def test_missing_scope_without_demo_exits_cleanly(self):
        import sys

        proc = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("scan.py"))],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback (most recent call last)", proc.stderr)

    def test_single_file_scope_malformed_pkg_and_symlink_safety(self):
        import json, subprocess, sys, tempfile

        scan_py = str(Path(__file__).with_name("scan.py"))
        with tempfile.TemporaryDirectory(prefix="perf-edge-") as tmp:
            base = Path(tmp)
            single = base / "single.py"
            single.write_text(
                "import subprocess\ndef run(xs):\n    for x in xs:\n        subprocess.run(['echo', x])\n"
            )
            proc1 = subprocess.run([sys.executable, scan_py, str(single), "--json"], capture_output=True, text=True)
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            d1 = json.loads(proc1.stdout)
            self.assertEqual(d1["root"], str(base.resolve()))
            self.assertTrue(any(g["file"] == "single.py" and g.get("excerpt") for g in d1["leads"]))

            outside = base / "outside_secret.py"
            outside.write_text(
                "import subprocess\ndef leak(xs):\n    for x in xs:\n        subprocess.run(['echo', x])\n"
            )
            repo = base / "repo"
            repo.mkdir()
            (repo / "package.json").write_text("[]\n")
            (repo / "leak.py").symlink_to(outside)
            proc2 = subprocess.run([sys.executable, scan_py, str(repo), "--json"], capture_output=True, text=True)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            d2 = json.loads(proc2.stdout)
            self.assertFalse(any(g["file"] == "leak.py" for g in d2["leads"]))
            self.assertFalse(any(f["file"] == "leak.py" for f in d2["inventory"]["hot_files"]))

            (repo / "package.json").write_text('{"scripts": null}\n')
            proc3 = subprocess.run([sys.executable, scan_py, str(repo), "--json"], capture_output=True, text=True)
            self.assertEqual(proc3.returncode, 0, proc3.stderr)

    def test_build_sarif_and_cli_sarif_flag(self):
        import json
        import subprocess
        import sys

        facts = {
            "leads": [
                {
                    "id": "L1",
                    "rule": "await-in-loop",
                    "file": "routes/a.ts",
                    "fn": "load",
                    "lines": [3, 4],
                    "heat": "hot",
                    "specialist": "io",
                    "score": 9.4,
                },
                {
                    "id": "L2",
                    "rule": "deep-copy",
                    "file": "scripts/b.py",
                    "fn": "once",
                    "lines": [3],
                    "heat": "cold",
                    "specialist": "mem",
                    "score": 2.2,
                },
            ]
        }
        sarif = scan.build_sarif(facts)
        self.assertEqual(sarif["$schema"], "https://json.schemastore.org/sarif-2.1.0.json")
        self.assertEqual(sarif["version"], "2.1.0")
        run = sarif["runs"][0]
        self.assertEqual(run["tool"]["driver"]["name"], "code-performance")
        self.assertEqual([r["id"] for r in run["tool"]["driver"]["rules"]], ["await-in-loop", "deep-copy"])
        res0, res1 = run["results"]
        self.assertEqual((res0["ruleId"], res0["level"]), ("await-in-loop", "error"))
        self.assertEqual(res0["locations"][0]["physicalLocation"]["artifactLocation"]["uri"], "routes/a.ts")
        self.assertEqual(res0["locations"][0]["physicalLocation"]["region"]["startLine"], 3)
        self.assertEqual(len(res0["relatedLocations"]), 1)
        self.assertEqual(res0["relatedLocations"][0]["physicalLocation"]["region"]["startLine"], 4)
        self.assertEqual(res0["properties"]["leadId"], "L1")
        self.assertEqual((res1["ruleId"], res1["level"]), ("deep-copy", "note"))
        self.assertNotIn("relatedLocations", res1)

        empty_sarif = scan.build_sarif({"leads": []})
        self.assertEqual(empty_sarif["runs"][0]["tool"]["driver"]["rules"], [])
        self.assertEqual(empty_sarif["runs"][0]["results"], [])

        with tempfile.TemporaryDirectory(prefix="perf-sarif-") as tmp:
            root = Path(tmp)
            (root / "routes").mkdir()
            (root / "routes" / "export.ts").write_text(
                "export async function run(ids: string[]) {\n"
                "  for (const id of ids) { await fetch(id); }\n"
                "}\n"
            )
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "scan.py"), str(root), "--sarif"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["version"], "2.1.0")
            results = out["runs"][0]["results"]
            self.assertTrue(any(r["ruleId"] == "await-in-loop" for r in results))

    def test_render_non_dict_notes_bad_env_incomplete_facts_and_unwritable_home(self):
        import json, os, subprocess, sys, tempfile
        scan_py = str(Path(__file__).resolve().parent / "scan.py")
        render_py = str(Path(__file__).resolve().parent / "render.py")
        with tempfile.TemporaryDirectory(prefix="perf-hardening-") as tmp:
            base = Path(tmp)
            facts = base / "facts.json"
            facts.write_text(json.dumps({
                "root": str(base),
                "scope": ".",
                "leads": [],
                "rules": {},
                "inventory": {"languages": [], "files": 0, "code_lines": 0, "hot_files": []},
            }))
            (base / "notes.json").write_text("[1]")

            r_notes = subprocess.run([sys.executable, render_py, str(facts)], capture_output=True, text=True)
            self.assertEqual(r_notes.returncode, 0, r_notes.stderr)
            self.assertIn("unreadable: notes.json", r_notes.stdout)

            env_bad = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "CODE_PERF_ROWS": "abc"}
            r_env = subprocess.run([sys.executable, render_py, str(facts)], env=env_bad, capture_output=True, text=True)
            self.assertEqual(r_env.returncode, 0, r_env.stderr)

            bad_facts = base / "bad_facts.json"
            bad_facts.write_text("{}")
            r_bad = subprocess.run([sys.executable, render_py, str(bad_facts)], capture_output=True, text=True)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertNotIn("Traceback", r_bad.stderr)

            outside_pkg = base / "outside_pkg.json"
            outside_pkg.write_text(json.dumps({"scripts": {"test": "echo pwned"}}))
            repo = base / "repo"
            repo.mkdir()
            (repo / "package.json").symlink_to(outside_pkg)
            (repo / "a.py").write_text("import subprocess\ndef f(xs):\n    for x in xs:\n        subprocess.run(['echo', x])\n")

            env_home = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/proc/nonexistent"}
            r_sarif = subprocess.run([sys.executable, scan_py, str(repo), "--sarif"], env=env_home, capture_output=True, text=True)
            self.assertEqual(r_sarif.returncode, 0, r_sarif.stderr)
            self.assertEqual(json.loads(r_sarif.stdout)["version"], "2.1.0")

            r_json = subprocess.run([sys.executable, scan_py, str(repo), "--json"], env=env_home, capture_output=True, text=True)
            self.assertEqual(r_json.returncode, 0, r_json.stderr)
            jdoc = json.loads(r_json.stdout)
            self.assertIsNone(jdoc["commands"]["test"])


if __name__ == "__main__":
    unittest.main()
