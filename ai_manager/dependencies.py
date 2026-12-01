"""New dependencies a task branch adds (RULES.md rule 17): listed in its result notice for the manager and owner.

added(root, base) compares each changed dependency manifest or lockfile between the branch base and HEAD and returns
the package names that are new: pyproject.toml, requirements*.txt, uv.lock, poetry.lock, Pipfile(.lock),
package.json, package-lock.json, npm-shrinkwrap.json, yarn.lock, pnpm-lock.yaml, Cargo.toml / Cargo.lock, go.mod,
Gemfile(.lock). Core records them as a `task.dependencies` event when the checks pass; Chat.result_notice shows them.
"""
import json
import re
import subprocess
import tomllib
from pathlib import PurePosixPath

EVENT = "task.dependencies"
LIMIT = 60
REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    return result.stdout if result.returncode == 0 else None


def _name(spec):
    match = REQUIREMENT.match(str(spec))
    return match.group(1).lower().replace("_", "-") if match else None


def _toml(text):
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return {}


def pyproject(text):
    data = _toml(text)
    project, names = data.get("project", {}), set()
    specs = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        specs += group
    for group in data.get("dependency-groups", {}).values():
        specs += [s for s in group if isinstance(s, str)]
    specs += data.get("tool", {}).get("uv", {}).get("dev-dependencies", [])
    names |= {n for n in map(_name, specs) if n}
    poetry = data.get("tool", {}).get("poetry", {})
    for table in [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {}),
                  *[g.get("dependencies", {}) for g in poetry.get("group", {}).values()]]:
        names |= {k.lower() for k in table if k.lower() != "python"}
    return names


def requirements(text):
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-") and (name := _name(line)):
            names.add(name)
    return names


def lock_packages(text):
    """uv.lock / poetry.lock / Cargo.lock: [[package]] name = ..."""
    return {p.get("name", "").lower() for p in _toml(text).get("package", []) if p.get("name")}


def package_json(text):
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    return {name for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
            for name in (data.get(key) or {})}


def npm_lock(text):
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    names = {path.rsplit("node_modules/", 1)[-1] for path in (data.get("packages") or {}) if "node_modules/" in path}
    return names | set(data.get("dependencies") or {})


def yarn_lock(text):
    return {m.group(1) for m in re.finditer(r'^"?(@?[^@\s"]+)@', text, re.M)}


def pnpm_lock(text):
    return {m.group(1) for m in re.finditer(r"^\s{2,4}'?/?(@?[^@\s:'/]+(?:/[^@\s:']+)?)@", text, re.M)}


def cargo_toml(text):
    data = _toml(text)
    return {k for key in ("dependencies", "dev-dependencies", "build-dependencies") for k in data.get(key, {})}


def go_mod(text):
    names, block = set(), False
    for line in text.splitlines():
        line = line.split("//", 1)[0].strip()
        if line.startswith("require ("):
            block = True
        elif block and line == ")":
            block = False
        elif block and line:
            names.add(line.split()[0])
        elif line.startswith("require "):
            names.add(line.split()[1])
    return names


def gemfile(text):
    return set(re.findall(r"^\s*gem\s+['\"]([^'\"]+)", text, re.M))


def gemfile_lock(text):
    return set(re.findall(r"^\s{4}([A-Za-z0-9_.-]+) \(", text, re.M))


def pipfile(text):
    data = _toml(text)
    return {k.lower() for key in ("packages", "dev-packages") for k in data.get(key, {})}


def pipfile_lock(text):
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    return {k for key in ("default", "develop") for k in (data.get(key) or {})}


def parser(path):
    name = PurePosixPath(path).name
    if name == "pyproject.toml":
        return pyproject
    if re.fullmatch(r"requirements.*\.(txt|in)", name):
        return requirements
    return {"uv.lock": lock_packages, "poetry.lock": lock_packages, "Cargo.lock": lock_packages,
            "package.json": package_json, "package-lock.json": npm_lock, "npm-shrinkwrap.json": npm_lock,
            "yarn.lock": yarn_lock, "pnpm-lock.yaml": pnpm_lock, "Cargo.toml": cargo_toml, "go.mod": go_mod,
            "Gemfile": gemfile, "Gemfile.lock": gemfile_lock, "Pipfile": pipfile,
            "Pipfile.lock": pipfile_lock}.get(name)


def diff(path, before, after):
    """New package names in one manifest: names in `after` that are not in `before`."""
    parse = parser(path)
    return sorted(parse(after or "") - parse(before or "")) if parse else []


def added(root, base, head="HEAD"):
    """[{file, name}] for every dependency the branch adds between base and head (at most LIMIT)."""
    changed = _git(root, "diff", "--name-only", "--diff-filter=AM", base, head)
    found = []
    for path in (changed or "").splitlines():
        if not parser(path):
            continue
        before = _git(root, "show", f"{base}:{path}") or ""
        after = _git(root, "show", f"{head}:{path}") or ""
        found += [{"file": path, "name": name} for name in diff(path, before, after)]
    return found[:LIMIT]


def notice(found):
    """The result-notice field: new dependencies, or None when there are none."""
    if not found:
        return None
    return {"count": len(found), "packages": [f"{f['name']} ({f['file']})" for f in found],
            "note": "New dependencies this task added; the owner should know them (supply-chain risk)."}
