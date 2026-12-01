#!/usr/bin/env python3
import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPOT_TOOLS = ROOT / "depot_tools"
V8 = ROOT / "v8src" / "v8"
OUT = ROOT / "out"
RELEASE = ROOT / "release"

ARCHES = {"linux": {"x64", "arm64"}, "macos": {"arm64"}, "windows": {"x64", "arm64"}, "ios": {"arm64"},
          "iossimulator": {"arm64"}, "tvos": {"arm64"}, "tvossimulator": {"arm64"}}
RIDS = {"linux": "linux", "macos": "osx", "windows": "win", "ios": "ios", "iossimulator": "iossimulator",
        "tvos": "tvos", "tvossimulator": "tvossimulator"}
CUSTOM_LIBCXX = {"linux", "windows"}
APPLE_MOBILE = {"ios": ("iphoneos", "device"), "iossimulator": ("iphoneos", "simulator"),
                "tvos": ("tvos", "device"), "tvossimulator": ("tvos", "simulator")}
APPLE_MOBILE_DEPLOYMENT_TARGET = "15.0"

COMMON_ARGS = {
    "is_debug": False,
    "is_component_build": False,
    "v8_monolithic": True,
    "v8_monolithic_for_shared_library": True,
    "v8_use_external_startup_data": False,
    "v8_enable_i18n_support": True,
    "icu_use_data_file": False,
    "v8_enable_temporal_support": False,
    "v8_enable_sandbox": False,
    "v8_enable_partition_alloc": False,
    "cppgc_enable_object_section_gcinfo": False,
    "v8_generate_external_defines_header": True,
    "v8_enable_test_features": False,
    "treat_warnings_as_errors": False,
    "symbol_level": 0,
    "v8_symbol_level": 0,
    "use_remoteexec": False,
    "use_siso": False,
    "clang_use_chrome_plugins": False,
}

LIBCXX_DEFINE = re.compile(r"^(_LIBCPP_\w+|_LIBCXXABI_\w+|CR_LIBCXX_REVISION)(=.*)?$")


def gn_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return f'"{value}"'


def depot_env():
    env = dict(os.environ)
    env["PATH"] = f"{DEPOT_TOOLS}{os.pathsep}{env['PATH']}"
    env["DEPOT_TOOLS_UPDATE"] = "0"
    env["DEPOT_TOOLS_METRICS"] = "0"
    env["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
    return env


def run(args, cwd=None, capture=False):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=depot_env(), check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else None


def install_sysroots(arch):
    script = V8 / "build" / "linux" / "sysroot_scripts" / "install-sysroot.py"
    for sysroot_arch in sorted({"amd64", "arm64" if arch == "arm64" else "amd64"}):
        run([sys.executable, script, f"--arch={sysroot_arch}"], cwd=V8)


def fit_windows_sdk():
    kits = pathlib.Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "Include"
    installed = sorted((d.name for d in kits.iterdir() if re.fullmatch(r"10\.0\.\d+\.\d+", d.name)),
                       key=lambda v: tuple(int(p) for p in v.split(".")))
    if not installed:
        sys.exit(f"No Windows SDK in {kits}")
    sdk = installed[-1]
    toolchain = V8 / "build" / "toolchain" / "win" / "setup_toolchain.py"
    text = toolchain.read_text()
    pinned = re.search(r"SDK_VERSION = '([^']+)'", text).group(1)
    if pinned not in installed:
        toolchain.write_text(text.replace(f"SDK_VERSION = '{pinned}'", f"SDK_VERSION = '{sdk}'"))
        print(f"Windows SDK {pinned} is not installed; using {sdk}")
    header = (kits / sdk / "shared" / "sdkddkver.h").read_text()
    defined = re.findall(r"#define\s+(NTDDI_WIN\w+)\s", header)
    config = V8 / "build" / "config" / "win" / "BUILD.gn"
    text = config.read_text()
    match = re.search(r"NTDDI_VERSION=(NTDDI_\w+)", text)
    if match and match.group(1) not in defined:
        config.write_text(text.replace(match.group(0), f"NTDDI_VERSION={defined[-1]}"))
        print(f"{match.group(1)} is not defined by SDK {sdk}; using {defined[-1]}")


def args_for(os_name, arch):
    args = dict(COMMON_ARGS, target_cpu=arch, use_custom_libcxx=os_name in CUSTOM_LIBCXX)
    if os_name == "linux":
        args["use_sysroot"] = True
    if os_name in APPLE_MOBILE:
        platform, environment = APPLE_MOBILE[os_name]
        args.update(target_os="ios", target_platform=platform, target_environment=environment,
                    ios_deployment_target=APPLE_MOBILE_DEPLOYMENT_TARGET, ios_enable_code_signing=False,
                    v8_jitless=True, v8_enable_lite_mode=False, v8_enable_turbofan=False, v8_enable_maglev=False,
                    v8_enable_webassembly=False, v8_enable_drumbrake=False, v8_use_metagen_instance_types=False,
                    use_blink=True)
    return args


def build(os_name, arch, out):
    args = args_for(os_name, arch)
    text = "\n".join(f"{key}={gn_value(value)}" for key, value in args.items())
    run([sys.executable, DEPOT_TOOLS / "gn.py", "gen", out, f"--args={text}"], cwd=V8)
    targets = ["v8_monolith"]
    if args["use_custom_libcxx"]:
        targets.append("buildtools/third_party/libc++:libc++")
        if os_name != "windows":
            targets.append("buildtools/third_party/libc++abi:libc++abi")
    jobs = os.environ.get("JOBS")
    run([sys.executable, DEPOT_TOOLS / "autoninja.py", "-C", out, *(["-j", jobs] if jobs else []), *targets], cwd=V8)
    return args


def libcxx_defines(out):
    return sorted({d for d in gn_list(out, "//:v8_libbase", "defines") if LIBCXX_DEFINE.match(d)})


def archive_libcxx(os_name, out, lib_dir):
    objects = [p for d in ("libc++", "libc++abi") for p in (out / "obj" / "buildtools" / "third_party" / d).rglob("*")
               if p.suffix in (".o", ".obj")]
    if not objects:
        sys.exit("No libc++ objects were built")
    tools = V8 / "third_party" / "llvm-build" / "Release+Asserts" / "bin"
    if os_name == "windows":
        target = lib_dir / "libc++.lib"
        run([tools / "lld-link.exe", "/lib", f"/out:{target}", *objects])
    else:
        target = lib_dir / "libc++.a"
        run([tools / "llvm-ar", "rcs", target, *objects])


def gn_list(out, label, what):
    text = run([sys.executable, DEPOT_TOOLS / "gn.py", "desc", out, label, what], cwd=V8, capture=True)
    return [line.strip() for line in text.splitlines() if line.strip()]


def copy_headers(source, dest, keep=lambda path: True):
    dest.mkdir(parents=True, exist_ok=True)
    headers = [h for h in sorted(source.glob("*.h")) if keep(h)]
    if not headers:
        sys.exit(f"No headers in {source}")
    for header in headers:
        if (dest / header.name).exists():
            sys.exit(f"{dest / header.name} already exists")
        shutil.copy2(header, dest / header.name)


def copy_extra_headers(out, include):
    copy_headers(out / "gen" / "include" / "inspector", include / "inspector")
    copy_headers(V8 / "third_party" / "inspector_protocol" / "crdtp", include / "crdtp",
                 lambda path: "test" not in path.stem)
    icu = V8 / "third_party" / "icu" / "source"
    for part in ("common", "i18n"):
        copy_headers(icu / part / "unicode", include / "unicode")
    version = re.search(r'#define\s+U_ICU_VERSION\s+"([^"]+)"', (icu / "common" / "unicode" / "uvernum.h").read_text())
    return {
        "version": version.group(1),
        "defines": gn_list(out, "//third_party/icu:icu_config", "defines"),
        "build_defines": gn_list(out, "//third_party/icu:icu_code", "defines"),
    }


def copy_licenses(out, dest, custom_libcxx):
    dest.mkdir(parents=True)
    for license in sorted(V8.glob("LICENSE*")):
        shutil.copy2(license, dest / f"v8-{license.name}")
    text = run([sys.executable, DEPOT_TOOLS / "gn.py", "desc", out, "//:v8_monolith", "deps", "--all"], cwd=V8,
               capture=True)
    names = {m.group(1) for m in re.finditer(r"^//third_party/([^/:]+)", text, re.M)}
    if custom_libcxx:
        names |= {"libc++", "libc++abi"}
    for name in sorted(names):
        for base in (V8 / "third_party" / name, V8 / "third_party" / name / "src"):
            found = sorted(base.glob("LICENSE*")) + sorted(base.glob("COPYING*"))
            if found:
                for license in found:
                    shutil.copy2(license, dest / f"{name}-{license.name}")
                break


def package(os_name, arch, tag, sha, version, args, out):
    rid = f"{RIDS[os_name]}-{arch}"
    name = f"v8-{tag}-{rid}"
    stage = OUT / "stage" / name
    shutil.rmtree(stage, ignore_errors=True)
    lib_dir = stage / "lib"
    lib_dir.mkdir(parents=True)
    monolith = out / "obj" / ("v8_monolith.lib" if os_name == "windows" else "libv8_monolith.a")
    shutil.copy2(monolith, lib_dir / monolith.name)
    shutil.copytree(V8 / "include", stage / "include")
    shutil.copy2(out / "gen" / "include" / "v8-gn.h", stage / "include" / "v8-gn.h")
    icu = copy_extra_headers(out, stage / "include")
    shutil.copy2(out / "args.gn", stage / "args.gn")
    info = {"version": version, "sha": sha, "tag": tag, "rid": rid, "os": os_name, "arch": arch,
            "libraries": [monolith.name], "defines": ["V8_GN_HEADER"], "icu": icu, "args": args}
    if args["use_custom_libcxx"]:
        archive_libcxx(os_name, out, lib_dir)
        shutil.copytree(V8 / "third_party" / "libc++" / "src" / "include", stage / "libcxx" / "include")
        shutil.copytree(V8 / "third_party" / "libc++abi" / "src" / "include", stage / "libcxx" / "abi")
        config = stage / "libcxx" / "config"
        config.mkdir()
        for header in ("__config_site", "__assertion_handler"):
            shutil.copy2(V8 / "buildtools" / "third_party" / "libc++" / header, config / header)
        info["libraries"].append("libc++.lib" if os_name == "windows" else "libc++.a")
        info["libcxx"] = {
            "include": ["libcxx/config", "libcxx/include"] + ([] if os_name == "windows" else ["libcxx/abi"]),
            "defines": libcxx_defines(out),
            "cflags": [] if os_name == "windows" else ["-nostdinc++"],
            "ldflags": [] if os_name == "windows" else ["-nostdlib++"],
        }
    else:
        info["libcxx"] = None
    copy_licenses(out, stage / "licenses", args["use_custom_libcxx"])
    (stage / "build-info.json").write_text(json.dumps(info, indent=2) + "\n")
    RELEASE.mkdir(exist_ok=True)
    archive = RELEASE / f"{name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(stage, arcname=name)
    print(f"{archive} {archive.stat().st_size / 1e6:.1f} MB")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("os", choices=sorted(ARCHES))
    parser.add_argument("arch")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    if args.arch not in ARCHES[args.os]:
        sys.exit(f"{args.os} builds {sorted(ARCHES[args.os])}, not {args.arch}")
    out = OUT / f"{args.os}-{args.arch}"
    if args.os == "linux":
        install_sysroots(args.arch)
    if args.os == "windows":
        fit_windows_sdk()
    gn_args = build(args.os, args.arch, out)
    package(args.os, args.arch, args.tag, args.sha, args.version, gn_args, out)


if __name__ == "__main__":
    main()
