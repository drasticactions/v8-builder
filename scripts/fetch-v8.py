#!/usr/bin/env python3
import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPOT_TOOLS = ROOT / "depot_tools"
GCLIENT_ROOT = ROOT / "v8src"
V8_URL = "https://chromium.googlesource.com/v8/v8.git"
DEPOT_TOOLS_URL = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"
TARGET_OS = {"linux": "linux", "macos": "mac", "windows": "win", "ios": "ios", "iossimulator": "ios", "tvos": "ios",
             "tvossimulator": "ios"}


def run(args, cwd=None, env=None, capture=False):
    result = subprocess.run(args, cwd=cwd, env=env, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else None


def remote_refs(*patterns):
    out = run(["git", "ls-remote", V8_URL, *patterns], capture=True)
    return dict(reversed(line.split("\t")) for line in out.splitlines() if line)


def version_of(sha):
    url = f"https://chromium.googlesource.com/v8/v8/+/{sha}/include/v8-version.h?format=TEXT"
    with urllib.request.urlopen(url, timeout=60) as response:
        text = base64.b64decode(response.read()).decode()
    parts = [re.search(rf"#define\s+V8_{name}\s+(\d+)", text).group(1)
             for name in ("MAJOR_VERSION", "MINOR_VERSION", "BUILD_NUMBER", "PATCH_LEVEL")]
    return ".".join(parts)


def tag_commit(refs, version):
    return refs.get(f"refs/tags/{version}^{{}}") or refs[f"refs/tags/{version}"]


def resolve(ref):
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return version_of(ref), ref
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ref):
        refs = remote_refs(f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}")
        if not refs:
            sys.exit(f"No V8 tag {ref}")
        return ref, tag_commit(refs, ref)
    if re.fullmatch(r"\d+\.\d+", ref):
        refs = remote_refs(f"refs/tags/{ref}.*")
        versions = {name.removeprefix("refs/tags/").removesuffix("^{}") for name in refs}
        versions = [v for v in versions if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", v)]
        if not versions:
            sys.exit(f"No V8 tags for {ref}")
        version = max(versions, key=lambda v: tuple(int(p) for p in v.split(".")))
        return version, tag_commit(refs, version)
    sys.exit(f"{ref} is not a V8 milestone (15.6), version (15.6.75.27) or full commit SHA")


def depot_env():
    env = dict(os.environ)
    env["PATH"] = f"{DEPOT_TOOLS}{os.pathsep}{env['PATH']}"
    env["DEPOT_TOOLS_UPDATE"] = "0"
    env["DEPOT_TOOLS_METRICS"] = "0"
    env["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
    return env


def checkout(sha, target_os):
    if not (DEPOT_TOOLS / ".git").exists():
        run(["git", "clone", "--depth", "1", DEPOT_TOOLS_URL, str(DEPOT_TOOLS)])
    env = depot_env()
    gclient = str(DEPOT_TOOLS / ("gclient.bat" if os.name == "nt" else "gclient"))
    bootstrap = dict(env, DEPOT_TOOLS_UPDATE="1")
    run([gclient, "--version"], env=bootstrap)
    GCLIENT_ROOT.mkdir(exist_ok=True)
    (GCLIENT_ROOT / ".gclient").write_text(
        "solutions = [{\n"
        f'  "name": "v8", "url": "{V8_URL}@{sha}", "deps_file": "DEPS", "managed": False,\n'
        '  "custom_deps": {},\n'
        '  "custom_vars": {"checkout_instrumented_libraries": False, "download_remoteexec_cfg": False},\n'
        "}]\n"
        f'target_os = ["{TARGET_OS[target_os]}"]\n')
    run([gclient, "sync", "--no-history", "--shallow", "--nohooks", "--reset", "--force", "-r", f"v8@{sha}"],
        cwd=GCLIENT_ROOT, env=env)
    run([gclient, "runhooks"], cwd=GCLIENT_ROOT, env=env)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ref", required=True)
    parser.add_argument("--os", choices=sorted(TARGET_OS))
    parser.add_argument("--resolve-only", action="store_true")
    parser.add_argument("--github-output", action="store_true")
    args = parser.parse_args()

    version, sha = resolve(args.ref)
    result = {"version": version, "sha": sha, "tag": version}
    print(json.dumps(result))
    if args.github_output:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            for key, value in result.items():
                out.write(f"{key}={value}\n")
    if args.resolve_only:
        return
    if not args.os:
        sys.exit("--os is required to check out V8")
    checkout(sha, args.os)


if __name__ == "__main__":
    main()
