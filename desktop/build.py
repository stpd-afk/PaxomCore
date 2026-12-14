"""Build PaxomCore without reading project config, runtime data or credentials."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
desktop = root / "desktop"
dest = root / "dist"
build = root / "diagnostics" / "desktop-build"
static = root / "lead_hunter" / "static"
csc = Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")

# Add new modules only after reviewing the public package contents.
modules = """agents browser_metrics browser_source config contacts db demo_http demos desktop
lead_rules main map_dom map_geo models publishing smart_discovery telegram_bot web website_analyzer""".split()
assets = "index.html app.css app.js lucide.LICENSE lucide.min.js paxomcore-mark.svg paxom-galaxy.jpg paxom-galaxy.CREDIT.txt".split()
# Leaflet 1.9.4 and Leaflet.draw 1.0.4: exact distributable files, no checkout or package cache.
leaflet = """leaflet.css leaflet.draw.css leaflet.js leaflet.draw.js Leaflet.LICENSE Leaflet.Draw.LICENSE
images/layers-2x.png images/layers.png images/marker-icon-2x.png images/marker-icon.png
images/marker-shadow.png images/spritesheet-2x.png images/spritesheet.png images/spritesheet.svg""".split()
packages = set("""annotated_types beautifulsoup4 bs4 dotenv greenlet numpy numpy.libs PIL pillow
playwright pydantic pydantic_core pyee python_dotenv pyyaml shapely shapely.libs soupsieve
typing_inspection typing_extensions yaml _yaml""".split())


def compile_cs(name, output, *args):
    subprocess.run([str(csc), "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
                    "/codepage:65001", "/win32icon:" + str(desktop / "paxomcore.ico"),
                    "/out:" + str(output), *args, str(build / "Version.cs"),
                    str(desktop / (name + ".cs"))], check=True)


def add_tree(z, path, prefix, skip=()):
    for file in sorted(path.rglob("*")):
        rel = file.relative_to(path)
        if set(rel.parts).intersection({"__pycache__", ".git", "node_modules_cache", *skip}):
            continue
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"Linked files not allowed: {rel}")
        if not file.is_file() or file.suffix in {".pyc", ".pyo"} or file.name == "direct_url.json":
            continue
        if file.name.startswith(".env") or file.suffix.lower() in {
            ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log", ".key", ".pem", ".pfx", ".p12"
        }:
            raise ValueError(f"Unexpected file in dependency: {rel}")
        z.write(file, prefix + "/" + rel.as_posix())


def main(sdk):
    dest.mkdir(exist_ok=True)
    build.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    if sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32 or not (base / "python312.dll").is_file():
        raise RuntimeError("Use the Windows Python 3.12 x64 virtual environment.")
    libs = Path(sys.prefix) / "Lib/site-packages"
    channel = desktop / "channel.json"
    cfg = json.loads(channel.read_text(encoding="utf-8"))
    version = cfg["version"]
    if (not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version)
            or max(map(int, version.split("."))) >= 65535
            or type(cfg["sequence"]) is not int or not 1 <= cfg["sequence"] < 2**31
            or not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", cfg["repository"])
            or not re.fullmatch(r"<RSAKeyValue><Modulus>[A-Za-z0-9+/]{512}</Modulus>"
                                r"<Exponent>AQAB</Exponent></RSAKeyValue>", cfg["publicKey"])):
        raise ValueError("Invalid desktop/channel.json")
    (build / "Version.cs").write_text(
        'using System.Reflection;\n[assembly: AssemblyProduct("PaxomCore")]\n'
        f'[assembly: AssemblyVersion("{version}.0")]\n[assembly: AssemblyFileVersion("{version}.0")]\n'
        f'[assembly: AssemblyInformationalVersion("{version}")]\n', encoding="utf-8")
    dlls = [sdk / ("Microsoft.Web.WebView2." + name + ".dll") for name in ("Core","WinForms")]
    compile_cs("App", build / "PaxomCore.exe", *["/r:" + str(path) for path in dlls],
               "/r:System.Web.Extensions.dll", "/resource:" + str(channel) + ",channel",
               "/resource:" + str(desktop / "updates.js") + ",updates.js", str(desktop / "Updates.cs"))
    payload = build / "runtime.zip"
    with ZipFile(payload, "w", ZIP_DEFLATED, compresslevel=3) as z:
        for file in [build / "PaxomCore.exe", *dlls, sdk / "WebView2Loader.dll", base / "LICENSE.txt",
                     base / "python.exe", base / "python3.dll", base / "python312.dll",
                     base / "vcruntime140.dll", base / "vcruntime140_1.dll"]:
            z.write(file, file.name)
        z.write(desktop / "defaults.yaml", "config.yaml")
        z.writestr("python312._pth", ".\nDLLs\nLib\nLib/site-packages\n")
        add_tree(z, base / "DLLs", "DLLs", {"_tkinter.pyd", "tk86t.dll", "tcl86t.dll"})
        add_tree(z, base / "Lib", "Lib", {"test","tests","idlelib","ensurepip","tkinter","site-packages","turtledemo"})
        for folder in sorted(libs.iterdir()):
            name = folder.name.split("-")[0] if folder.name.endswith(".dist-info") else folder.name
            if folder.is_dir() and name in packages:
                add_tree(z, folder, "Lib/site-packages/" + folder.name, {"tests"})
        z.write(libs / "typing_extensions.py","Lib/site-packages/typing_extensions.py")
        for module in modules:
            z.write(root / "lead_hunter" / (module + ".py"),"lead_hunter/" + module + ".py")
        for name in [*assets, *("vendor/leaflet/" + name for name in leaflet)]:
            z.write(static / name, "lead_hunter/static/" + name)
    target = dest / "PaxomCore-Setup.exe"
    compile_cs("Setup", target, "/r:System.IO.Compression.dll", str(desktop / "Installation.cs"),
               "/resource:" + str(payload) + ",payload")
    print(target, target.stat().st_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("sdk", type=Path)
    main(parser.parse_args().sdk.resolve())
