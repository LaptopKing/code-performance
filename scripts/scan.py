#!/usr/bin/env python3
"""Deterministic facts for the code-performance skill.

Does the token-free half of a performance review so the agent only has to judge:
- leads: candidate slow patterns found with ast-grep (await in a loop, a lookup inside a loop,
  a subprocess or query per item, a deep clone, ...), grouped per function, ranked by how hot
  the path looks, each with a short code excerpt, the faster route and the condition that must
  hold for the result to stay the same. Written to facts.json and, ranked, to leads.txt.
- inventory: code files, lines and complexity hotspots (scc when installed).
- commands: how to run this project's tests and benchmarks, and which tools exist.
A lead is not a finding: the agent confirms or dismisses it.

Usage: scan.py <scope> [--target TEXT --files F ...]
  --files limits the scan to those files (a targeted run on one flow); --target labels it.
Prints the path of the written facts.json.
"""
import argparse
import ast
import bisect
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

CACHE = Path(os.environ.get("CODE_PERF_CACHE", Path.home() / ".cache" / "code-performance"))
SKIP_GLOBS = ["!**/node_modules/**", "!**/dist/**", "!**/build/**", "!**/vendor/**", "!**/.venv/**",
              "!**/venv/**", "!**/coverage/**", "!**/*.min.js",
              # tests are not a performance target
              "!**/tests/**", "!**/test/**", "!**/__tests__/**", "!**/*.test.*", "!**/*.spec.*",
              "!**/test_*.py", "!**/*_test.py", "!**/*_test.go", "!**/*Test.java", "!**/*Tests.java",
              "!**/*_spec.rb", "!**/spec/**", "!**/*Test.php", "!**/target/**", "!**/benches/**"]
MAX_LEADS = 400
EXCERPTS = 60          # leads that get a code excerpt (the top of the ranking)
EXCERPT_AROUND = 3     # lines above and below the first hit

SPECIALISTS = {
    "algo": "algorithms & data structures",
    "io": "file I/O, async & concurrency",
    "data": "database & network calls",
    "proc": "subprocesses & media pipelines",
    "mem": "memory, copies & caching",
    "startup": "startup, imports, bundle & build",
    "ui": "frontend rendering & reactivity",
}

# Path parts that say how often code runs. A hint for ranking; the agent corrects it.
HOT_PARTS = {"routes", "route", "api", "handlers", "handler", "controllers", "controller", "services",
             "service", "repository", "repositories", "models", "workers", "jobs", "queue",
             "queues", "components", "pages", "views", "stores", "hooks", "dsp", "audio", "video", "render",
             "pipeline", "pipelines", "server", "middleware", "core"}
COLD_PARTS = {"scripts", "bin", "tools", "migrations", "seeds", "seed", "fixtures", "examples", "docs",
              "config", "setup", "install", "deploy"}

JS_LANGS = ["javascript", "typescript", "tsx"]


def body_of(kind, field="body"):
    """`X is the <field> of a <kind> node`: only the loop BODY counts, so work in the loop
    header (`for x of arr.filter(..)`, `for m in sorted(xs)`) runs once and is not a lead."""
    return {"inside": {"kind": kind, "field": field}}


def callback_of(call_kind, name_field, names, arg_field="arguments"):
    """X is the argument list (or block) of a call like `xs.map(...)` / `xs.each do ... end`."""
    return {"inside": {"kind": call_kind, "field": arg_field,
                       "has": {"field": name_field, "regex": f"^(.+\\.)?({names})$"}}}


ITER = "forEach|map|flatMap|reduce|filter|some|every"
LOOPS = {
    "javascript": [body_of("for_statement"), body_of("for_in_statement"), body_of("while_statement"),
                   body_of("do_statement"), callback_of("call_expression", "function", ITER)],
    "python": [body_of("for_statement"), body_of("while_statement"), body_of("list_comprehension"),
               body_of("generator_expression"), body_of("dictionary_comprehension")],
    "go": [body_of("for_statement")],
    "rust": [body_of("for_expression"), body_of("while_expression"), body_of("loop_expression"),
             callback_of("call_expression", "function", "for_each|map|filter|filter_map|flat_map|fold|any|all")],
    "java": [body_of("for_statement"), body_of("enhanced_for_statement"), body_of("while_statement"),
             body_of("do_statement"), callback_of("method_invocation", "name", ITER + "|anyMatch|allMatch")],
    "ruby": [body_of("for"), body_of("while"), body_of("until"),
             callback_of("call", "method", "each|each_with_index|each_with_object|map|flat_map|select|"
                                           "reject|filter_map|times|upto|inject|reduce|find_each", "block")],
    "php": [body_of("foreach_statement"), body_of("for_statement"), body_of("while_statement"),
            body_of("do_statement")],
    "bash": [body_of("for_statement"), body_of("c_style_for_statement"), body_of("while_statement")],
}
for _ts in ("typescript", "tsx"):
    LOOPS[_ts] = LOOPS["javascript"]


def call(regex, kind="call_expression", field="function"):
    """A call whose callee text (`fetch`, `exec.Command`, `v.sort`) matches regex."""
    return {"kind": kind, "has": {"field": field, "regex": f"^({regex})$"}}


def js_method(names):
    """A JS call `x.<name>(...)`."""
    return {"kind": "call_expression", "has": {"field": "function", "kind": "member_expression",
                                               "has": {"field": "property", "regex": f"^({names})$"}}}


def java_call(names, obj=None):
    r = {"kind": "method_invocation", "has": {"field": "name", "regex": f"^({names})$"}}
    if obj:
        r = {"kind": "method_invocation", "all": [{"has": r["has"]}, {"has": {"field": "object", "regex": obj}}]}
    return r


def ruby_call(names, receiver=None):
    r = {"kind": "call", "has": {"field": "method", "regex": f"^({names})$"}}
    if receiver:
        r = {"kind": "call", "all": [{"has": r["has"]}, {"has": {"field": "receiver", "regex": receiver}}]}
    return r


def php_fn(names):
    return call(names, kind="function_call_expression")


def php_method(names):
    return {"any": [{"kind": "member_call_expression", "has": {"field": "name", "regex": f"^({names})$"}},
                    {"kind": "scoped_call_expression", "has": {"field": "name", "regex": f"^({names})$"}}]}


def py(regex):
    return call(regex, kind="call")


def anyof(*rules):
    return {"any": list(rules)}


def js(body):
    return {lang: body for lang in JS_LANGS}


def rule(spec, weight, cost, route, check, bodies, loop=True):
    """weight 3/2/1 = how much this pattern usually costs when the path is hot.
    bodies = {ast-grep language: rule body}; one rule id covers every language."""
    return {"specialist": spec, "weight": weight, "cost": cost, "route": route, "check": check,
            "bodies": bodies, "loop": loop}


# External tools a shell loop starts once per item (builtins like echo/printf/test are free).
SHELL_TOOLS = ("ffmpeg|ffprobe|sox|magick|convert|identify|exiftool|mediainfo|grep|sed|awk|cut|tr|jq|yq|wc|"
               "sort|uniq|head|tail|cat|basename|dirname|date|expr|find|stat|bc|python3?|node|git")

RULES = {
    "await-in-loop": rule(
        "io", 3, "one await per item: items run one after another",
        "run the items concurrently (Promise.all / asyncio.gather / join_all), bounded",
        "items independent; result order kept; first failure still fails; no rate limit hit",
        {**js({"kind": "await_expression"}), "python": {"kind": "await"}, "rust": {"kind": "await_expression"}}),
    "lookup-in-loop": rule(
        "algo", 3, "linear search per item: O(n·m)",
        "build a hash set/map once before the loop, then look up by key",
        "the list is not changed inside the loop; equality matches the set's (===, equals/hashCode, eql?)",
        {**js(js_method("includes|indexOf|lastIndexOf|find|findIndex|some|filter")),
         "python": py(r"\w+\.index"), "go": call(r"slices\.(Contains|Index|IndexFunc|ContainsFunc)"),
         "rust": call(r".+\.(contains|position)"), "java": java_call("contains|indexOf|lastIndexOf"),
         "ruby": ruby_call(r"include\?|index|find_index|detect"), "php": php_fn("in_array|array_search")}),
    "sort-in-loop": rule(
        "algo", 2, "sort per item: O(n·m log m)",
        "sort once outside the loop, or a single pass / heap for min, max, top-k",
        "the sorted data does not change between iterations; same stability",
        {**js(js_method("sort|toSorted")), "python": py(r"sorted|\w+\.sort"),
         "go": call(r"sort\.(Slice|SliceStable|Strings|Ints|Float64s|Sort|Stable)|"
                    r"slices\.(Sort|SortFunc|SortStableFunc)"),
         "rust": call(r".+\.(sort|sort_by|sort_by_key|sort_unstable|sort_unstable_by)"), "java": java_call("sort"),
         "ruby": ruby_call("sort|sort_by|sort!|sort_by!"),
         "php": php_fn("sort|rsort|usort|uasort|uksort|ksort|krsort|asort|arsort")}),
    "regex-in-loop": rule(
        "algo", 1, "regex compiled per item",
        "compile the regex once outside the loop (module level / static final)",
        "the pattern does not depend on the item; no shared match state (JS /g lastIndex)",
        {**js({"pattern": "new RegExp($$$)"}), "python": py(r"re\.compile"),
         "go": call(r"regexp\.(MustCompile|Compile)"), "rust": call(r"(regex::)?Regex::new"),
         "java": anyof(java_call("compile", obj="^Pattern$"), java_call("matches|replaceAll|replaceFirst")),
         "ruby": ruby_call("new", receiver="^Regexp$")}),
    "copy-in-loop": rule(
        "mem", 2, "copy of the whole array/object per item: O(n²)",
        "append into one accumulator (push / $a[] = / extend)",
        "the intermediate copies are not kept or shared anywhere",
        {**js({"kind": "spread_element"}), "php": php_fn("array_merge")}),
    "deep-copy": rule(
        "mem", 2, "deep copy of a whole structure (JSON round-trip, deepcopy, Marshal)",
        "a shallow copy, or no copy",
        "nothing mutates the nested parts of the copy",
        {**js({"pattern": "JSON.parse(JSON.stringify($X))"}), "python": py(r"(copy\.)?deepcopy"),
         "ruby": {"pattern": "Marshal.load(Marshal.dump($X))"}}, loop=False),
    "clone-in-loop": rule(
        "mem", 1, "allocates a copy per item",
        "borrow (&T / &str) or move instead of cloning",
        "the loop never mutates or keeps the copy beyond the source's lifetime",
        {"rust": call(r".+\.(clone|to_vec|to_owned|to_string)")}),
    "defer-in-loop": rule(
        "mem", 2, "defers pile up until the function returns (files/locks held)",
        "move the loop body into its own function so each defer runs per item",
        "the deferred call only has to run before the next item, not at function end",
        {"go": {"kind": "defer_statement"}}),
    "sync-io": rule(
        "io", 2, "blocks the event loop while it waits",
        "the fs/promises or async child_process version",
        "not startup-only code; callers can await; ordering of side effects kept",
        js(call(r"(\w+\.)?(readFileSync|writeFileSync|appendFileSync|existsSync|statSync|readdirSync|"
                r"copyFileSync|execSync|execFileSync|spawnSync)")), loop=False),
    "spawn-in-loop": rule(
        "proc", 3, "one process start per item",
        "one process for all items (batch args, one ffprobe/ffmpeg pass, xargs/awk), or a bounded pool",
        "the tool accepts many inputs and its output is identical; errors still reported per item",
        {**js(call(r"(\w+\.)?(spawn|exec|execFile|execa|execaCommand|fork|spawnSync|execSync)")),
         "python": py(r"subprocess\.\w+|os\.system|os\.popen"), "go": call(r"exec\.(Command|CommandContext)"),
         "rust": call(r"(std::process::)?Command::new"),
         "java": anyof({"kind": "object_creation_expression", "has": {"field": "type", "regex": "^ProcessBuilder$"}},
                       java_call("exec", obj="Runtime")),
         "ruby": anyof(ruby_call("system|spawn|exec|capture2|capture2e|capture3|popen|popen3"), {"kind": "subshell"}),
         "php": php_fn("exec|shell_exec|system|passthru|proc_open|popen"),
         "bash": {"kind": "command", "has": {"field": "name", "regex": f"^({SHELL_TOOLS})$"}}}),
    "http-in-loop": rule(
        "data", 3, "one network round trip per item",
        "one batch request, or bounded parallel with one shared keep-alive client",
        "a batch endpoint exists or requests are independent; order and error handling kept",
        {**js(call(r"fetch|axios(\.\w+)?|got(\.\w+)?|ky(\.\w+)?|\$fetch")),
         "python": py(r"(requests|httpx|session|client)\.(get|post|put|request)|urlopen"),
         "go": call(r"http\.(Get|Post|Head|PostForm)|\w*[Cc]lient\.(Do|Get|Post|Head)"),
         "rust": call(r"reqwest::(blocking::)?get|.*[Cc]lient\.(get|post|put|execute)"),
         "java": java_call("send|sendAsync|openConnection|getForObject|getForEntity|postForObject|"
                           "postForEntity|exchange"),
         "ruby": ruby_call("get|post|put|request|get_response",
                           receiver=r"Net::HTTP|HTTParty|Faraday|RestClient|client"),
         "php": anyof(php_fn("curl_exec"), php_method("request|sendRequest")),
         "bash": {"kind": "command", "has": {"field": "name", "regex": "^(curl|wget|http)$"}}}),
    "query-in-loop": rule(
        "data", 3, "one DB query per item (N+1)",
        "one IN (...) query, a join or eager loading (includes / with), then map back by key",
        "same rows and order after mapping back; no per-row transaction semantics",
        {**js(js_method("query|execute|findOne|findUnique|findFirst|findById|findMany|findAll|aggregate|"
                        "countDocuments")),
         "python": py(r"\w+\.(execute|executemany|fetchone)"),
         "go": call(r".+\.(Query|QueryRow|Exec|QueryContext|QueryRowContext|ExecContext)"),
         "rust": call(r".+\.(execute|fetch_one|fetch_all|fetch_optional|query_row)"),
         "java": java_call("executeQuery|executeUpdate|createQuery|findById|getSingleResult|getResultList"),
         "ruby": ruby_call(r"find_by\w*|where|pluck|exists\?|find_or_create_by|find_each"),
         "php": anyof(php_fn("mysqli_query|pg_query|pg_execute"),
                      php_method("query|execute|prepare|findBy|findOneBy|find|findOrFail|where|first"))}),
    "deep-watch": rule(
        "ui", 1, "deep watcher walks the whole object on every change",
        "watch the one field that matters (getter), or shallowRef",
        "the handler only cares about that field",
        js({"kind": "pair", "all": [{"has": {"field": "key", "regex": "^deep$"}},
                                     {"has": {"field": "value", "regex": "^true$"}}]}), loop=False),
}


def rule_yaml():
    """One ast-grep document per (rule, language). JSON is valid YAML, so no indentation games."""
    docs = []
    for rid, r in RULES.items():
        for lang, body in r["bodies"].items():
            body = dict(body)
            if r["loop"]:
                body["inside"] = {"stopBy": "end", "any": LOOPS[lang]}
            docs.append(json.dumps({"id": rid, "language": lang, "rule": body}))
    return "\n---\n".join(docs)


_FALLBACK_SKIP_DIRS = {
    "node_modules", "dist", "build", "vendor", ".venv", "venv", "coverage",
    "tests", "test", "__tests__", "spec", "target", "benches", ".git", "__pycache__",
    ".next", ".nuxt", ".svelte-kit", ".cache",
}
_FALLBACK_SKIP_FILES = (
    "*.min.js", "*.test.*", "*.spec.*", "test_*.py", "*_test.py",
    "*_test.go", "*Test.java", "*Tests.java", "*_spec.rb", "*Test.php",
)
_FALLBACK_PY_ATTR_CALLS = (
    ("spawn-in-loop", re.compile(r"^(subprocess\.\w+|os\.(?:system|popen))$")),
    ("regex-in-loop", re.compile(r"^re\.compile$")),
    ("http-in-loop", re.compile(r"^(?:requests|httpx|session|client)\.(?:get|post|put|request)$")),
    ("query-in-loop", re.compile(r"^\w+\.(?:execute|executemany|fetchone)$")),
    ("lookup-in-loop", re.compile(r"^\w+\.index$")),
    ("sort-in-loop", re.compile(r"^\w+\.sort$")),
)
_FALLBACK_PY_NAME_CALLS = (
    ("http-in-loop", re.compile(r"^urlopen$")),
    ("sort-in-loop", re.compile(r"^sorted$")),
)
_FALLBACK_TEXT_RULES = {
    "js": [
        ("await-in-loop", True, re.compile(r"\bawait\b")),
        ("http-in-loop", True, re.compile(r"\b(?:fetch|axios(?:\.\w+)?|got(?:\.\w+)?|ky(?:\.\w+)?|\$fetch)\s*\(")),
        ("query-in-loop", True, re.compile(r"\.\s*(?:query|execute|findOne|findUnique|findFirst|findById|findMany|findAll|aggregate|countDocuments)\s*\(")),
        ("lookup-in-loop", True, re.compile(r"\.\s*(?:includes|indexOf|lastIndexOf|find|findIndex|some|filter)\s*\(")),
        ("sort-in-loop", True, re.compile(r"\.\s*(?:sort|toSorted)\s*\(")),
        ("regex-in-loop", True, re.compile(r"\bnew\s+RegExp\s*\(")),
        ("copy-in-loop", True, re.compile(r"\.\.\.\w+")),
        ("deep-copy", False, re.compile(r"JSON\.parse\s*\(\s*JSON\.stringify\s*\(")),
        ("sync-io", False, re.compile(r"\b(?:readFileSync|writeFileSync|appendFileSync|existsSync|statSync|readdirSync|copyFileSync|execSync|execFileSync|spawnSync)\s*\(")),
        ("spawn-in-loop", True, re.compile(r"\b(?:spawn|exec|execFile|execa|execaCommand|fork|spawnSync|execSync)\s*\(")),
        ("deep-watch", False, re.compile(r"\bdeep\s*:\s*true\b")),
    ],
    "go": [
        ("spawn-in-loop", True, re.compile(r"\bexec\.(?:Command|CommandContext)\s*\(")),
        ("http-in-loop", True, re.compile(r"\b(?:http\.(?:Get|Post|Head|PostForm)|\w*[Cc]lient\.(?:Do|Get|Post|Head))\s*\(")),
        ("query-in-loop", True, re.compile(r"\.\s*(?:Query|QueryRow|Exec|QueryContext|QueryRowContext|ExecContext)\s*\(")),
        ("lookup-in-loop", True, re.compile(r"\bslices\.(?:Contains|Index|IndexFunc|ContainsFunc)\s*\(")),
        ("sort-in-loop", True, re.compile(r"\b(?:sort\.(?:Slice|SliceStable|Strings|Ints|Float64s|Sort|Stable)|slices\.(?:Sort|SortFunc|SortStableFunc))\s*\(")),
        ("regex-in-loop", True, re.compile(r"\bregexp\.(?:MustCompile|Compile)\s*\(")),
        ("defer-in-loop", True, re.compile(r"\bdefer\b")),
    ],
    "rust": [
        ("await-in-loop", True, re.compile(r"\.await\b")),
        ("spawn-in-loop", True, re.compile(r"\b(?:std::process::)?Command::new\s*\(")),
        ("http-in-loop", True, re.compile(r"\b(?:reqwest::(?:blocking::)?get|\w*[Cc]lient\.(?:get|post|put|execute))\s*\(")),
        ("query-in-loop", True, re.compile(r"\.\s*(?:execute|fetch_one|fetch_all|fetch_optional|query_row)\s*\(")),
        ("lookup-in-loop", True, re.compile(r"\.\s*(?:contains|position)\s*\(")),
        ("sort-in-loop", True, re.compile(r"\.\s*(?:sort|sort_by|sort_by_key|sort_unstable|sort_unstable_by)\s*\(")),
        ("regex-in-loop", True, re.compile(r"\b(?:regex::)?Regex::new\s*\(")),
        ("clone-in-loop", True, re.compile(r"\.\s*(?:clone|to_vec|to_owned|to_string)\s*\(")),
    ],
    "java": [
        ("spawn-in-loop", True, re.compile(r"\b(?:new\s+ProcessBuilder|Runtime\.getRuntime\(\)\.exec)\s*\(")),
        ("query-in-loop", True, re.compile(r"\.\s*(?:executeQuery|executeUpdate|createQuery|findById|getSingleResult|getResultList)\s*\(")),
        ("lookup-in-loop", True, re.compile(r"\.\s*(?:contains|indexOf|lastIndexOf)\s*\(")),
        ("sort-in-loop", True, re.compile(r"\.\s*sort\s*\(")),
        ("regex-in-loop", True, re.compile(r"\bPattern\.compile\s*\(")),
    ],
    "ruby": [
        ("spawn-in-loop", True, re.compile(r"\b(?:system|spawn|exec|capture2|capture2e|capture3|popen|popen3)\b")),
        ("query-in-loop", True, re.compile(r"\.\s*(?:find_by\w*|where|pluck|exists\?|find_or_create_by|find_each)\b")),
        ("lookup-in-loop", True, re.compile(r"\.\s*(?:include\?|index|find_index|detect)\b")),
        ("sort-in-loop", True, re.compile(r"\.\s*(?:sort|sort_by|sort!|sort_by!)\b")),
        ("deep-copy", False, re.compile(r"Marshal\.load\s*\(\s*Marshal\.dump\s*\(")),
    ],
    "php": [
        ("spawn-in-loop", True, re.compile(r"\b(?:exec|shell_exec|system|passthru|proc_open|popen)\s*\(")),
        ("query-in-loop", True, re.compile(r"(?:\b(?:mysqli_query|pg_query|pg_execute)|->\s*(?:query|execute|prepare|findBy|findOneBy|find|findOrFail|where|first))\s*\(")),
        ("lookup-in-loop", True, re.compile(r"\b(?:in_array|array_search)\s*\(")),
        ("copy-in-loop", True, re.compile(r"\barray_merge\s*\(")),
    ],
    "bash": [
        ("spawn-in-loop", True, re.compile(rf"(?:^\s*|[;&|]\s*)\b(?:{SHELL_TOOLS})\b")),
        ("http-in-loop", True, re.compile(r"(?:^\s*|[;&|]\s*)\b(?:curl|wget|http)\b")),
    ],
}
_EXT_LANG = {
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js", ".vue": "vue",
    ".go": "go", ".rs": "rust", ".java": "java", ".rb": "ruby", ".php": "php", ".sh": "bash", ".bash": "bash",
}
_CB_LOOP_RE = re.compile(r"\.\s*(?:forEach|map|flatMap|reduce|filter|some|every|for_each|filter_map|flat_map|fold|any|all|each|each_with_index|each_with_object|select|reject|times|upto|inject|find_each)\s*\(")
_BRACE_LOOP_RE = re.compile(r"^\s*(?:for|while|do|loop)\b")
_RB_LOOP_RE = re.compile(r"^\s*(?:for|while|until)\b|\.\s*(?:each|each_with_index|each_with_object|map|flat_map|select|reject|times|upto|inject|reduce|find_each)\b.*\bdo\b")
_SH_LOOP_RE = re.compile(r"^\s*(?:for|while)\b")


def _iter_fallback_files(paths):
    for base in paths:
        p = Path(base)
        if p.is_file():
            if not any(fnmatch.fnmatch(p.name, g) for g in _FALLBACK_SKIP_FILES):
                yield p
            continue
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = [d for d in dirnames if d not in _FALLBACK_SKIP_DIRS]
            for fn in filenames:
                if any(fnmatch.fnmatch(fn, g) for g in _FALLBACK_SKIP_FILES):
                    continue
                fpath = Path(dirpath) / fn
                if fpath.is_symlink():
                    continue
                yield fpath


def _py_call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _py_call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _scan_python_ast(text, rel):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    lines = text.splitlines()
    hits = []

    def emit(rule_id, lineno):
        code = lines[lineno - 1].strip()[:160] if 1 <= lineno <= len(lines) else ""
        hits.append({"rule": rule_id, "file": rel, "line": lineno, "code": code})

    def walk(node, in_loop):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            walk(node.iter, in_loop)
            for child in (*node.body, *node.orelse):
                walk(child, True)
            return
        if isinstance(node, ast.While):
            walk(node.test, in_loop)
            for child in (*node.body, *node.orelse):
                walk(child, True)
            return
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            for gen in node.generators:
                walk(gen.iter, in_loop)
                for if_node in gen.ifs:
                    walk(if_node, True)
            walk(node.elt, True)
            return
        if isinstance(node, ast.DictComp):
            for gen in node.generators:
                walk(gen.iter, in_loop)
                for if_node in gen.ifs:
                    walk(if_node, True)
            walk(node.key, True)
            walk(node.value, True)
            return
        if isinstance(node, ast.Await) and in_loop:
            emit("await-in-loop", node.lineno)
        elif isinstance(node, ast.Call):
            cname = _py_call_name(node.func)
            if cname in ("copy.deepcopy", "deepcopy"):
                emit("deep-copy", node.lineno)
            if in_loop:
                for rid, pat in _FALLBACK_PY_ATTR_CALLS:
                    if pat.match(cname):
                        emit(rid, node.lineno)
                for rid, pat in _FALLBACK_PY_NAME_CALLS:
                    if pat.match(cname):
                        emit(rid, node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, in_loop)

    walk(tree, False)
    return hits


def _scan_text_lines(lines, lang, rel, line_offset=0):
    rules = _FALLBACK_TEXT_RULES.get(lang, [])
    if not rules:
        return []
    hits = []
    loop_depths = []
    depth = 0
    for idx, line in enumerate(lines, 1):
        lineno = idx + line_offset
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*")):
            continue
        is_loop_header = False
        if lang in ("js", "go", "rust", "java", "php"):
            if _BRACE_LOOP_RE.match(line) or _CB_LOOP_RE.search(line):
                is_loop_header = True
                if "{" in line or "(" in line:
                    loop_depths.append(depth)
        elif lang == "ruby":
            if _RB_LOOP_RE.match(line) or _CB_LOOP_RE.search(line):
                is_loop_header = True
                loop_depths.append(depth)
        elif lang == "bash":
            if _SH_LOOP_RE.match(line):
                is_loop_header = True
                loop_depths.append(depth)

        in_loop = bool(loop_depths) and not is_loop_header
        if is_loop_header and "{" in line and "}" in line:
            in_loop = True  # single-line loop/callback like `for (...) { await x }` or `xs.forEach(x => { ... })`

        for rid, needs_loop, pat in rules:
            if (not needs_loop or in_loop) and pat.search(line):
                hits.append({"rule": rid, "file": rel, "line": lineno, "code": stripped[:160]})

        if lang in ("js", "go", "rust", "java", "php"):
            depth += line.count("{") - line.count("}")
            while loop_depths and depth <= loop_depths[-1]:
                loop_depths.pop()
        elif lang == "ruby":
            if re.search(r"\b(?:do|def|if|unless|case|begin|for|while|until)\b", line):
                depth += 1
            if re.search(r"\bend\b", line):
                depth = max(0, depth - 1)
                while loop_depths and depth <= loop_depths[-1]:
                    loop_depths.pop()
        elif lang == "bash":
            if re.search(r"\bdo\b", line):
                depth += 1
            if re.search(r"\bdone\b", line):
                depth = max(0, depth - 1)
                while loop_depths and depth <= loop_depths[-1]:
                    loop_depths.pop()
    return hits


def _fallback_smells(root, paths):
    hits, seen = [], set()
    for fpath in _iter_fallback_files(paths):
        ext = fpath.suffix.lower()
        if ext != ".py" and ext not in _EXT_LANG:
            continue
        try:
            text = fpath.read_text(errors="replace")
        except OSError:
            continue
        rel = os.path.relpath(fpath, root)
        if ext == ".py":
            raw_hits = _scan_python_ast(text, rel)
        elif ext == ".vue":
            raw_hits = []
            lines = text.splitlines()
            in_script = False
            script_lines, start_idx = [], 0
            for i, ln in enumerate(lines):
                if not in_script and re.search(r"<script\b", ln, re.IGNORECASE):
                    in_script = True
                    start_idx = i + 1
                    script_lines = []
                elif in_script and re.search(r"</script>", ln, re.IGNORECASE):
                    raw_hits.extend(_scan_text_lines(script_lines, "js", rel, start_idx))
                    in_script = False
                elif in_script:
                    script_lines.append(ln)
        else:
            raw_hits = _scan_text_lines(text.splitlines(), _EXT_LANG[ext], rel)
        for h in raw_hits:
            key = (h["rule"], h["file"], h["line"])
            if key not in seen:
                seen.add(key)
                hits.append(h)
    return hits, "ast-grep (sg) missing: used stdlib fallback scanner (install ast-grep for full AST precision)"


def run_smells(root, paths):
    """Run every rule in one ast-grep pass over paths. Returns (hits, note)."""
    if not shutil.which("sg"):
        return _fallback_smells(root, paths)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "sgconfig.yml"
        cfg.write_text('ruleDirs: []\nlanguageGlobs:\n  html: ["*.vue"]\n')  # parse <script> in .vue files
        cmd = ["sg", "scan", "-c", str(cfg), "--inline-rules", rule_yaml(), "--json=stream"]
        for g in SKIP_GLOBS:
            cmd += ["--globs", g]
        try:
            proc = subprocess.run(cmd + [str(p) for p in paths], capture_output=True, text=True, cwd=root, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"ast-grep failed: {exc}"
    if proc.returncode not in (0, 1) and not proc.stdout:
        return [], f"ast-grep failed: {proc.stderr.strip()[:120]}"
    hits, seen = [], set()
    for line in proc.stdout.splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = (m["ruleId"], m["file"], m["range"]["start"]["line"])
        if key in seen:  # a nested loop matches once per enclosing loop
            continue
        seen.add(key)
        hits.append({"rule": m["ruleId"], "file": os.path.relpath(Path(root) / m["file"], root),
                     "line": m["range"]["start"]["line"] + 1, "code": m["lines"].strip()[:160]})
    return hits, ""


CONTROL = r"(?!(?:if|for|while|switch|catch|return|new|else|elif|unless|until)\b)"
FN_PATTERNS = [
    re.compile(r"^\s*(?:async\s+)?def\s+(?:self\.)?(\w+[?!]?)"),                       # Python, Ruby
    re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)"),                                      # Go
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)"),  # Rust
    re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+&?(\w+)"),  # PHP
    re.compile(r"^\s*(?:function\s+)?([\w-]+)\s*\(\)\s*\{?\s*$"),                          # shell
    re.compile(r"^\s*(?:(?:public|private|protected|static|final|synchronized|abstract|override)\s+)+"
               r"[\w<>\[\],.? ]+?\s+" + CONTROL + r"(\w+)\s*\("),                               # Java

    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:function|\(|\w+\s*=>)"),
    re.compile(r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|async\s+)*(?!if\b|for\b|while\b|switch\b|"
               r"catch\b|return\b)(\w+)\s*\([^)]*\)\s*(?::\s*[^{]+)?\{\s*$"),
]


def _build_fn_index(lines):
    """Build sorted (fn_lines, fn_names) index for O(log F) enclosing_function lookup."""
    fn_lines = []
    fn_names = []
    for idx, line in enumerate(lines, start=1):
        for pat in FN_PATTERNS:
            m = pat.match(line)
            if m:
                fn_lines.append(idx)
                fn_names.append(m.group(1))
                break
    return fn_lines, fn_names


def _enclosing_from_index(fn_lines, fn_names, line_no):
    pos = bisect.bisect_right(fn_lines, line_no) - 1
    return fn_names[pos] if pos >= 0 else "(top level)"


def enclosing_function(lines, line_no):
    """Name of the nearest function header above line_no (1-based). A heuristic, not a parser."""
    for i in range(line_no - 1, -1, -1):
        for pat in FN_PATTERNS:
            m = pat.match(lines[i])
            if m:
                return m.group(1)
    return "(top level)"


def heat(path):
    parts = {p.lower() for p in Path(path).parts[:-1]}
    if parts & COLD_PARTS:
        return "cold"
    if parts & HOT_PARTS:
        return "hot"
    return "warm"


def build_leads(hits, root):
    """Group hits per (rule, file, function), rank them, number them L1..Ln, excerpt the top ones."""
    texts = {}
    fn_indices = {}

    def lines_of(f):
        if f not in texts:
            try:
                texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
            except OSError:
                texts[f] = []
        return texts[f]

    def fn_index_of(f):
        if f not in fn_indices:
            fn_indices[f] = _build_fn_index(lines_of(f))
        return fn_indices[f]

    groups = {}
    for h in hits:
        fn_lines, fn_names = fn_index_of(h["file"])
        fn = _enclosing_from_index(fn_lines, fn_names, h["line"])
        g = groups.setdefault((h["rule"], h["file"], fn), {"rule": h["rule"], "file": h["file"], "fn": fn,
                                                          "lines": [], "code": h["code"]})
        g["lines"].append(h["line"])
    heat_score = {"hot": 3, "warm": 2, "cold": 1}
    leads = []
    for g in groups.values():
        r = RULES[g["rule"]]
        g["lines"].sort()
        g["heat"] = heat(g["file"])
        g["specialist"] = r["specialist"]
        g["route"], g["check"] = r["route"], r["check"]
        g["score"] = heat_score[g["heat"]] * r["weight"] + min(len(g["lines"]), 5) * 0.2
        leads.append(g)
    leads.sort(key=lambda g: (-g["score"], g["file"], g["lines"][0]))
    leads = leads[:MAX_LEADS]
    for i, g in enumerate(leads, 1):
        g["id"] = f"L{i}"
        if i <= EXCERPTS:
            src = lines_of(g["file"])
            first = g["lines"][0]
            lo, hi = max(1, first - EXCERPT_AROUND), min(len(src), first + EXCERPT_AROUND)
            g["excerpt"] = [f"{n:>5}| {src[n - 1][:110]}" for n in range(lo, hi + 1)]
    return leads


def leads_text(leads, note):
    """The agent's reading list: ranked leads with excerpt, route and check. Read it with head."""
    out = [note] if note else []
    for g in leads:
        r = RULES[g["rule"]]
        where = f"{g['file']}:{','.join(map(str, g['lines'][:6]))}"
        out.append(f"{g['id']} {g['rule']} [{g['specialist']}, {g['heat']}] {where} in {g['fn']}()"
                   + (f" ×{len(g['lines'])}" if len(g["lines"]) > 1 else ""))
        out.append(f"   cost: {r['cost']}")
        out.append(f"   route: {r['route']}")
        out.append(f"   check: {r['check']}")
        out.extend("   " + ln for ln in g.get("excerpt", []))
    return "\n".join(out) + "\n"


def build_sarif(facts):
    """Map facts['leads'] to a SARIF v2.1.0 document for GitHub Actions / IDE annotations."""
    leads = facts.get("leads", [])
    rules = []
    seen_rules = set()
    results = []
    for g in leads:
        rule_id = g["rule"]
        r = RULES[rule_id]
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rules.append({
                "id": rule_id,
                "name": rule_id,
                "shortDescription": {"text": r["cost"]},
                "fullDescription": {
                    "text": f"{r['cost']}. Faster route: {r['route']}. Check: {r['check']}."
                },
                "defaultConfiguration": {"level": "warning" if r["weight"] >= 2 else "note"},
                "properties": {
                    "specialist": r["specialist"],
                    "weight": r["weight"],
                    "tags": ["performance", r["specialist"]],
                },
            })
        heat_val = g.get("heat", "warm")
        if heat_val == "hot" and r["weight"] >= 3:
            level = "error"
        elif heat_val == "cold" or r["weight"] <= 1:
            level = "note"
        else:
            level = "warning"
        uri = g["file"].replace("\\", "/")
        lines = g["lines"]
        result = {
            "ruleId": rule_id,
            "level": level,
            "message": {
                "text": (
                    f"{g['id']} [{g['specialist']}, {heat_val}] in {g['fn']}(): "
                    f"{r['cost']}. Route: {r['route']} (check: {r['check']})"
                )
            },
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": uri},
                        "region": {"startLine": lines[0]},
                    }
                }
            ],
            "properties": {
                "leadId": g["id"],
                "function": g["fn"],
                "heat": heat_val,
                "specialist": g["specialist"],
                "score": g["score"],
                "lines": lines,
            },
        }
        if len(lines) > 1:
            result["relatedLocations"] = [
                {
                    "id": idx,
                    "physicalLocation": {
                        "artifactLocation": {"uri": uri},
                        "region": {"startLine": ln},
                    },
                    "message": {"text": f"Additional {rule_id} occurrence in {g['fn']}()"},
                }
                for idx, ln in enumerate(lines[1:], start=1)
            ]
        results.append(result)
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "code-performance",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }


def run_scc(paths):
    if not shutil.which("scc"):
        return None
    try:
        out = subprocess.run(
            ["scc", "--by-file", "--format", "json", "--no-cocomo", *map(str, paths)],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


_LANG_NAMES = {
    ".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".vue": "Vue", ".go": "Go", ".rs": "Rust",
    ".java": "Java", ".rb": "Ruby", ".php": "PHP", ".sh": "Shell", ".bash": "Shell",
}


def inventory(paths, root):
    langs = run_scc(paths)
    if langs is None:
        files = []
        by_lang = Counter()
        for fpath in _iter_fallback_files(paths):
            lang = _LANG_NAMES.get(fpath.suffix.lower())
            if not lang:
                continue
            try:
                raw_lines = fpath.read_text(errors="replace").splitlines()
            except OSError:
                continue
            code_lines = sum(1 for ln in raw_lines if ln.strip())
            by_lang[lang] += code_lines
            files.append({
                "file": os.path.relpath(fpath.resolve(), root),
                "lang": lang,
                "lines": len(raw_lines),
                "code": code_lines,
                "complexity": 0,
            })
        return {
            "languages": [{"lang": k, "code": v} for k, v in by_lang.most_common(8)],
            "files": len(files),
            "code_lines": sum(f["code"] for f in files),
            "hot_files": sorted(files, key=lambda f: -f["code"])[:10],
            "note": "scc missing: used stdlib file/line inventory",
        }
    files = []
    for lang in langs:
        for f in lang.get("Files", []):
            if any(part in ("node_modules", "dist", "build", "vendor") for part in Path(f["Location"]).parts):
                continue
            files.append({"file": os.path.relpath(Path(f["Location"]).resolve(), root), "lang": lang["Name"],
                          "lines": f["Lines"], "code": f["Code"], "complexity": f["Complexity"]})
    by_lang = Counter()
    for f in files:
        by_lang[f["lang"]] += f["code"]
    return {
        "languages": [{"lang": k, "code": v} for k, v in by_lang.most_common(8)],
        "files": len(files),
        "code_lines": sum(f["code"] for f in files),
        "hot_files": sorted(files, key=lambda f: -f["complexity"])[:10],
    }


def commands(root):
    """How to run tests and benchmarks here, so `apply` can prove a change."""
    out = {"test": None, "bench": []}
    pkg = Path(root) / "package.json"
    pkg_safe = False
    try:
        pkg_safe = not pkg.is_symlink() and pkg.is_file() and pkg.resolve().is_relative_to(Path(root).resolve())
    except OSError:
        pkg_safe = False
    if pkg_safe:
        try:
            data = json.loads(pkg.read_text(errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = {}
        scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
        if not isinstance(scripts, dict):
            scripts = {}
        runner = "bun" if (Path(root) / "bun.lockb").exists() or (Path(root) / "bun.lock").exists() else "npm"
        if "test" in scripts:
            out["test"] = f"{runner} run test"
        out["bench"] += [f"{runner} run {k}" for k in scripts if "bench" in k or "perf" in k]
    if any((Path(root) / f).exists() for f in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")) \
            and not out["test"]:
        out["test"] = "python3 -m pytest -q"
    if (Path(root) / "Cargo.toml").exists():
        out["test"] = out["test"] or "cargo test"
        out["bench"].append("cargo bench")
    if (Path(root) / "pom.xml").exists():
        out["test"] = out["test"] or "mvn -q test"
    if (Path(root) / "build.gradle").exists() or (Path(root) / "build.gradle.kts").exists():
        out["test"] = out["test"] or ("./gradlew test" if (Path(root) / "gradlew").exists() else "gradle test")
    if (Path(root) / "Gemfile").exists():
        out["test"] = out["test"] or ("bundle exec rspec" if (Path(root) / "spec").is_dir() else "bundle exec rake test")
    if (Path(root) / "composer.json").exists():
        phpunit = (Path(root) / "vendor" / "bin" / "phpunit").exists()
        out["test"] = out["test"] or ("vendor/bin/phpunit" if phpunit else "composer test")
    if (Path(root) / "go.mod").exists():
        out["test"] = out["test"] or "go test ./..."
        out["bench"].append("go test -bench=. ./...")
    out["tools"] = {t: bool(shutil.which(t)) for t in ("hyperfine", "sg", "scc", "node", "py-spy", "jq")}
    return out


def repo_root(scope):
    base = Path(scope).parent if Path(scope).is_file() else Path(scope)
    r = subprocess.run(["git", "-C", str(base), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 else base


def cache_dir(root, scope, target):
    """One folder per scope (and per target, so a targeted run never wipes the overall review)."""
    key = hashlib.sha1(f"{scope}|{target or ''}".encode()).hexdigest()[:8]
    return CACHE / f"{Path(root).name}-{key}"


def scan_scope(scope, root, paths, target=None, explicit_files=False):
    hits, note = run_smells(root, paths)
    leads = build_leads(hits, root)
    rules = Counter(g["rule"] for g in leads)
    return {
        "scope": os.path.relpath(scope, root),
        "root": str(root),
        "target": target,
        "files": [os.path.relpath(p, root) for p in paths] if explicit_files else None,
        "scanned_at": dt.datetime.now().isoformat(timespec="seconds"),
        "specialists": SPECIALISTS,
        "inventory": inventory(paths, root),
        "rules": {k: {"leads": v, "specialist": RULES[k]["specialist"], "cost": RULES[k]["cost"]}
                  for k, v in rules.most_common()},
        "leads": leads,
        "lead_note": note,
        "commands": commands(root),
    }


def _render_dashboard(facts_path, page="leads", rows=32, cols=110):
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import render as dash_render

    p = dash_render.Page(rows, cols)
    facts, scout, specs, props, bad = dash_render.load(str(facts_path))
    getattr(dash_render, f"page_{page}")(p, facts, scout, specs, props, 1, "")
    if bad:
        p.lines.insert(2, f"⚠ unreadable: {', '.join(bad)} (rerun that verifier)")
    return p.render()


def run_demo():
    """Run a zero-config demo scan on a realistic sample project and render overview + leads."""
    with tempfile.TemporaryDirectory(prefix="code-perf-demo-") as tmp:
        demo_root = Path(tmp) / "demo-app"
        (demo_root / "routes").mkdir(parents=True)
        (demo_root / "pipeline").mkdir(parents=True)
        (demo_root / "routes" / "export.ts").write_text(
            "export async function exportUsers(ids: string[], known: string[]) {\n"
            "  const out = [];\n"
            "  for (const id of ids) {\n"
            "    const item = await fetch(`/api/users/${id}`);\n"
            "    if (known.includes(id)) out.push(item);\n"
            "  }\n"
            "  return out;\n"
            "}\n"
        )
        (demo_root / "pipeline" / "probe.py").write_text(
            "import copy, re, subprocess\n"
            "def probe_all(files, results):\n"
            "    for f in files:\n"
            "        subprocess.run(['ffprobe', f])\n"
            "        pat = re.compile(r'duration=(\\d+)')\n"
            "    return copy.deepcopy(results)\n"
        )
        facts = scan_scope(demo_root, demo_root, [demo_root])
        cache = Path(tmp) / "cache"
        cache.mkdir()
        facts_path = cache / "facts.json"
        facts_path.write_text(json.dumps(facts, indent=1))

        leads = facts["leads"]
        proposals = []
        applied_dir = cache / "applied"
        applied_dir.mkdir()
        for idx, g in enumerate(leads[:3]):
            rule_id = g["rule"]
            prop = {
                "id": g["id"],
                "title": {
                    "await-in-loop": "Batch user fetches with bounded Promise.all",
                    "spawn-in-loop": "Run one ffprobe pass for all media files",
                    "lookup-in-loop": "Index known IDs in a Set before looping",
                }.get(rule_id, f"Optimize {rule_id.replace('-', ' ')}"),
                "verdict": "confirmed",
                "gain_class": "high" if idx < 2 else "med",
                "effort": "S",
                "gain": "~5x faster" if idx == 0 else "O(n) -> O(1)",
            }
            proposals.append(prop)
            if idx == 0:
                (applied_dir / f"{g['id']}.json").write_text(
                    json.dumps({
                        "id": g["id"],
                        "status": "kept",
                        "bench_before": "1.84 s ± 0.04 s",
                        "bench_after": "0.31 s ± 0.01 s",
                        "tests_before": "12 passed",
                        "tests_after": "12 passed",
                    })
                )
        (cache / "notes.json").write_text(
            json.dumps({
                "summary": "sequential I/O and per-item subprocesses in export & probe",
                "proposals": proposals,
            })
        )
        overview = _render_dashboard(facts_path, page="overview", rows=26, cols=110)
        leads_page = _render_dashboard(facts_path, page="leads", rows=26, cols=110)
        return f"{overview}\n\n{leads_page}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("scope", nargs="?", help="directory or file to scan")
    ap.add_argument("--target", help="what the targeted run is about, e.g. 'mix export'")
    ap.add_argument("--files", nargs="+", help="only scan these files (the traced flow of the target)")
    ap.add_argument("--demo", action="store_true", help="run a zero-config demo scan and render the dashboard")
    ap.add_argument("--render", nargs="?", const="leads",
                    choices=["overview", "proposals", "show", "hotpaths", "specialists", "rejected", "leads"],
                    help="immediately render a dashboard page (default: leads)")
    ap.add_argument("--json", action="store_true", help="print facts JSON to stdout")
    ap.add_argument("--sarif", action="store_true", help="print SARIF v2.1.0 JSON to stdout")
    a = ap.parse_args()
    if a.demo:
        print(run_demo())
        return
    if not a.scope:
        print("error: scope path is required (or pass --demo)", file=sys.stderr)
        raise SystemExit(1)
    scope = Path(a.scope).resolve()
    if not scope.exists():
        print(f"error: scope path not found: {a.scope}", file=sys.stderr)
        raise SystemExit(1)
    root = repo_root(scope)
    if a.files:
        paths = [Path(f).resolve() for f in a.files]
        missing = [f for f, p in zip(a.files, paths) if not p.exists()]
        if missing:
            print(f"error: file path(s) not found: {', '.join(missing)}", file=sys.stderr)
            raise SystemExit(1)
    else:
        paths = [scope]
    facts = scan_scope(scope, root, paths, target=a.target, explicit_files=bool(a.files))
    out = cache_dir(root, scope, a.target)
    try:
        out.mkdir(parents=True, exist_ok=True)
        for old in ["scout.json", *[p.name for p in out.glob("notes*.json")]]:  # a new scan starts a new review
            (out / old).unlink(missing_ok=True)
        shutil.rmtree(out / "verified", ignore_errors=True)
        (out / "facts.json").write_text(json.dumps(facts, indent=1))
        (out / "leads.txt").write_text(leads_text(facts["leads"], facts["lead_note"]))
    except OSError as exc:
        if not (a.sarif or a.json):
            print(f"error: unable to write cache directory {out}: {exc}", file=sys.stderr)
            raise SystemExit(1)
    if a.sarif:
        print(json.dumps(build_sarif(facts), indent=2))
    elif a.json:
        print(json.dumps(facts, indent=1))
    elif a.render:
        print(_render_dashboard(out / "facts.json", page=a.render))
    else:
        print(out / "facts.json")


if __name__ == "__main__":
    main()
