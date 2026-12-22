#!/usr/bin/env python3
"""Break working code on purpose, then see whose tests notice.

Why: a test suite can only miss a bug that is there. In the 2026-07-28 run every
solution passed the expert suite, so `llm_missed` = 0 was the only possible
answer. This gives the suites something to miss.

For each task:
  1. Take two working solutions: the run's own, and one by a second model
     (scripts/broken-code-solutions.json).
  2. Make every one-step change on a fixed list: flip a comparison, swap an
     arithmetic operator, swap and/or, drop a not, flip true/false, shift a
     number by one, blank a string (or fill an empty one), drop a line, return
     nothing. None are picked by hand. The same changed program is counted once.
  3. Run the expert suite and the LLM-written suite from the run on each one.

A suite catches a change when a test that passed on the original code now fails,
errors or hangs. Tests that already fail on the original code are left out, so
neither suite gets credit for disagreeing with the other.

Usage: python3 scripts/broken-code-test.py [results/<run>.json]
"""
import ast
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RUN = os.path.join(ROOT, "results", "2026-07-28-sonnet5-baseline-be74d362.json")
SECOND = os.path.join(ROOT, "scripts", "broken-code-solutions.json")
SUITES = ("expert", "llm")

# Runs inside a temp folder: every changed version of one task, against both suites.
RUNNER = '''
import importlib, json, os, signal, sys, unittest
sys.path.insert(0, os.getcwd())
out = os.fdopen(os.dup(1), "w")
os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
job = json.load(open("_job.json"))
LIMIT = 1.5  # seconds per test, so an endless loop counts as caught

class Slow(BaseException):
    pass

def ring(*_):
    raise Slow("too slow")

signal.signal(signal.SIGALRM, ring)

class Result(unittest.TestResult):
    known = None  # ids already failing on the original code; None means run every test

    def _bad(self, test):
        if self.known is not None and test.id() not in self.known:
            self.stop()

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._bad(test)

    def addError(self, test, err):
        super().addError(test, err)
        self._bad(test)

    def addSubTest(self, test, sub, err):
        super().addSubTest(test, sub, err)
        if err is not None:
            self._bad(sub)

    def startTest(self, test):
        super().startTest(test)
        signal.setitimer(signal.ITIMER_REAL, LIMIT)

    def stopTest(self, test):
        signal.setitimer(signal.ITIMER_REAL, 0)
        super().stopTest(test)

def failing(code, tests, known):
    for name in (job["entry"][:-3], "suite_x"):
        sys.modules.pop(name, None)
    for name, text in ((job["entry"], code), ("suite_x.py", tests)):
        with open(name, "w", encoding="utf-8") as f:
            f.write(text)
    importlib.invalidate_caches()
    try:
        signal.setitimer(signal.ITIMER_REAL, LIMIT)
        module = importlib.import_module("suite_x")
        signal.setitimer(signal.ITIMER_REAL, 0)
        result = Result()
        result.known = known
        unittest.defaultTestLoader.loadTestsFromModule(module).run(result)
        return sorted({t.id() for t, _ in result.failures + result.errors})
    except BaseException as e:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return ["did not load: " + type(e).__name__]

original = {s: failing(job["codes"][0], tests, None) for s, tests in job["suites"].items()}
rows = [original]
for code in job["codes"][1:]:
    rows.append({s: failing(code, tests, original[s]) for s, tests in job["suites"].items()})
out.write(json.dumps(rows))
out.flush()
os._exit(0)
'''

COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
           ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In,
           ast.Is: ast.IsNot, ast.IsNot: ast.Is}
ARITHMETIC = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.Div: ast.Mult,
              ast.FloorDiv: ast.Mult, ast.Mod: ast.FloorDiv}
KEEP = (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom, ast.Pass)


def docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            found.add(id(body[0].value))
    return found


def changes_for(node, is_docstring):
    if isinstance(node, ast.Compare) and type(node.ops[0]) in COMPARE:
        yield "flip comparison"
    if isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in ARITHMETIC:
        yield "swap arithmetic"
    if isinstance(node, ast.BoolOp):
        yield "swap and/or"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "drop not"
    if isinstance(node, ast.Constant) and not is_docstring:
        if isinstance(node.value, bool):
            yield "flip true/false"
        elif isinstance(node.value, (int, float)):
            yield "number plus one"
            yield "number minus one"
        elif isinstance(node.value, str):
            yield "blank or fill string"


def apply_change(tree, node, how):
    if how == "flip comparison":
        node.ops[0] = COMPARE[type(node.ops[0])]()
    elif how == "swap arithmetic":
        node.op = ARITHMETIC[type(node.op)]()
    elif how == "swap and/or":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif how == "flip true/false":
        node.value = not node.value
    elif how == "number plus one":
        node.value += 1
    elif how == "number minus one":
        node.value -= 1
    elif how == "blank or fill string":
        node.value = "" if node.value else "X"
    elif how == "drop not":
        for parent in ast.walk(tree):
            for field, value in ast.iter_fields(parent):
                if value is node:
                    setattr(parent, field, node.operand)
                elif isinstance(value, list) and any(x is node for x in value):
                    value[:] = [node.operand if x is node else x for x in value]


def break_code(source):
    """The code as Python prints it back, plus every distinct one-change version."""
    base = ast.parse(source)
    docs = docstrings(base)
    clean = ast.unparse(base)
    seen, versions = {clean}, []

    def keep(tree, label):
        try:
            text = ast.unparse(tree)
            compile(text, "changed", "exec")
        except Exception:
            return
        if text not in seen:
            seen.add(text)
            versions.append((label, text))

    for i, node in enumerate(list(ast.walk(base))):
        for how in changes_for(node, id(node) in docs):
            tree = copy.deepcopy(base)
            apply_change(tree, list(ast.walk(tree))[i], how)
            keep(tree, f"line {getattr(node, 'lineno', 0)}: {how}")
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for j, line in enumerate(block):
                if not isinstance(line, ast.stmt) or isinstance(line, KEEP):
                    continue
                if isinstance(line, ast.Expr) and isinstance(line.value, ast.Constant):
                    continue
                tree = copy.deepcopy(base)
                target = getattr(list(ast.walk(tree))[i], field)
                if isinstance(line, ast.Return):
                    if line.value is None or (isinstance(line.value, ast.Constant) and line.value.value is None):
                        continue
                    target[j].value = ast.Constant(value=None)
                    keep(tree, f"line {line.lineno}: return nothing")
                else:
                    target[j] = ast.Pass()
                    keep(tree, f"line {line.lineno}: drop {'guard' if isinstance(line, ast.If) else 'line'}")
    return clean, versions


def run_task(entry, suites, codes):
    """Run in a temp folder. On macOS, also block the network and writes outside it."""
    work = os.path.realpath(tempfile.mkdtemp(prefix="broken-code-"))
    try:
        with open(os.path.join(work, "_runner.py"), "w", encoding="utf-8") as f:
            f.write(RUNNER)
        with open(os.path.join(work, "_job.json"), "w", encoding="utf-8") as f:
            json.dump({"entry": entry, "suites": suites, "codes": codes}, f)
        fence = []
        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            fence = ["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)(deny file-write*)"
                     f'(allow file-write* (subpath "{work}") (subpath "/dev"))']
        done = subprocess.run(fence + [sys.executable, "-B", "-E", "-s", "_runner.py"], cwd=work, timeout=300,
                              capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": work, "LC_ALL": "C.UTF-8"})
        if not done.stdout.strip():
            raise SystemExit(f"runner failed on {entry}: {done.stderr[-400:]}")
        return json.loads(done.stdout)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    run_file = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_RUN
    with open(run_file, encoding="utf-8") as f:
        run = json.load(f)
    with open(SECOND, encoding="utf-8") as f:
        second = json.load(f)

    jobs = []
    for task in sorted(run["tasks"], key=lambda t: t["id"]):
        written = (task.get("testAuthorship") or {}).get("llm")
        if not written or not task["passed"]:
            continue
        with open(os.path.join(ROOT, "tasks", task["id"], "test_suite.py"), encoding="utf-8") as f:
            suites = {"expert": f.read(), "llm": written["testCode"]}
        for code in (task["attempts"][0]["finalCode"], second["solutions"].get(task["id"])):
            if code:
                clean, versions = break_code(code)
                jobs.append((task["id"], task["entryFile"], suites, [("original", clean)] + versions))
    if not jobs:
        raise SystemExit("This run has no LLM-written suites. Use a run made with --tests both.")

    with ThreadPoolExecutor(min(6, os.cpu_count() or 2)) as pool:
        answers = list(pool.map(lambda j: run_task(j[1], j[2], [text for _, text in j[3]]), jobs))

    rows, left_out = {}, set()
    for (task_id, _, _, versions), answer in zip(jobs, answers):
        for s in SUITES:
            left_out.update((task_id, s, t.split(".")[-1]) for t in answer[0][s])
        for (label, text), failed in list(zip(versions, answer))[1:]:
            new = {s: sorted(set(failed[s]) - set(answer[0][s])) for s in SUITES}
            rows.setdefault((task_id, text), {"task": task_id, "change": label, **new})
    rows = list(rows.values())

    expert = [r for r in rows if r["expert"]]
    missed = [r for r in expert if not r["llm"]]
    extra = [r for r in rows if r["llm"] and not r["expert"]]
    print(f"Working code by {run['config']['model']} and {second['model']}")
    print(f"{len(rows)} one-step changes")
    print(f"  caught by the expert suite      {len(expert)}")
    print(f"  of those, caught by the LLM's   {len(expert) - len(missed)}   (missed {len(missed)})")
    print(f"  caught by the LLM's suite only  {len(extra)}")
    print(f"  caught by neither               {len(rows) - len(expert) - len(extra)}")
    for r in missed:
        print(f"\nMissed: {r['task']}, {r['change']} (expert test: {r['expert'][0].split('.')[-1]})")
    print("\nLeft out, because they fail on the original code:")
    for task_id, s, test in sorted(left_out):
        print(f"  {task_id}: {s} suite, {test}")
    print(f"\n{'task':28s} changes  expert  LLM missed  LLM only")
    for task_id in sorted({r["task"] for r in rows}):
        mine = [r for r in rows if r["task"] == task_id]
        print(f"{task_id:28s} {len(mine):7d} {sum(bool(r['expert']) for r in mine):7d}"
              f" {sum(r['task'] == task_id for r in missed):11d} {sum(r['task'] == task_id for r in extra):9d}")


if __name__ == "__main__":
    main()
