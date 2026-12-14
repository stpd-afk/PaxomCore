"""Run the existing-install upgrade with real built payload, isolated targets and synthetic data.

The compiled test setup differs only in its install root, shortcut paths, registry sink, mutexes
and process scope. Only a running application in the test installation blocks this test.
No production entry point accepts an alternate root or registry path.
"""
from pathlib import Path
import hashlib
import sqlite3
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
desktop = root / "desktop"
build = root / "diagnostics" / "desktop-build"
csc = Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")


def replace_once(src, a, b):
    if src.count(a) != 1:
        raise ValueError(f"Recheck isolation: {a}")
    return src.replace(a, b)


def main():
    src = (desktop / "Setup.cs").read_text(encoding="utf-8")
    for special_folder in ("LocalApplicationData", "DesktopDirectory", "Programs"):
        src = replace_once(src, f"Environment.GetFolderPath(Environment.SpecialFolder.{special_folder})",
                           f'Path.Combine(Environment.CurrentDirectory,"{special_folder}")')
    begin = src.index("        using(var key=Registry.CurrentUser.CreateSubKey(Key))")
    end = src.index("    async void Go", begin)
    src = src[:begin] + '        File.WriteAllText(Path.Combine(root,"registered"),Application.ProductVersion);\n    }\n' + src[end:]
    src = src.replace("Local\\PaxomCore.", "Local\\PaxomCore.Tests.")
    # Don't let an unrelated real desktop session invalidate an isolated test.
    src = src.replace('Process.GetProcessesByName("PaxomCore").Length>0',
                      'System.Linq.Enumerable.Any(Process.GetProcessesByName("PaxomCore"), '
                      'p=>String.Equals(p.MainModule.FileName,executable,StringComparison.OrdinalIgnoreCase))')
    if "Environment.GetFolderPath" in src or "Registry.CurrentUser.CreateSubKey" in src:
        raise RuntimeError("Unisolated install target")
    with tempfile.TemporaryDirectory(prefix="upgrade-", dir=root / "diagnostics") as tmp:
        sandbox = Path(tmp)
        for target in ("DesktopDirectory", "Programs"):
            (sandbox / target).mkdir()
        sysroot = sandbox / "LocalApplicationData/PaxomCore"
        source = sandbox / "Setup.Test.cs"
        source.write_text(src, encoding="utf-8")
        exe = sandbox / "Setup.Test.exe"
        subprocess.run([
            str(csc), "/nologo", "/platform:x64", "/target:winexe", "/codepage:65001",
            "/r:System.IO.Compression.dll", f"/resource:{build / 'runtime.zip'},payload",
            f"/win32icon:{desktop / 'paxomcore.ico'}", f"/out:{exe}", str(source),
            str(build / "Version.cs"), str(desktop / "Installation.cs")
        ], check=True, cwd=sandbox)

        def expect(code):
            p = subprocess.run([str(exe), "--upgrade-existing"], cwd=sandbox, timeout=125)
            if p.returncode != code:
                raise RuntimeError(f"Expected status {code}, got {p.returncode}")

        expect(2)
        print("PASS absent installation refused",flush=True)
        (sysroot / "App").mkdir(parents=True)
        data = sysroot / "Data"
        (data / "Browser").mkdir(parents=True)
        (data / "Browser/marker").write_bytes(b"test")
        (data / "config.yaml").write_bytes(b"custom: 1")
        with sqlite3.connect(data / "leads.db") as db:
            db.execute("CREATE TABLE test (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO test VALUES (101)")
        db.close()
        before = {path: path.read_bytes() for path in data.rglob("*") if path.is_file()}
        (sysroot / "Setup.exe").write_bytes(b"old")
        stub = sandbox / "Old.cs"
        stub.write_text('using System.Reflection;\n[assembly:AssemblyFileVersion("0.0.0.0")]\nclass Old { static void Main() { System.Threading.Thread.Sleep(3500); } }')
        subprocess.run([str(csc), "/nologo", "/platform:x64", "/target:winexe",
                        f"/out:{sysroot / 'App/PaxomCore.exe'}", str(stub)], check=True, cwd=sandbox)
        with subprocess.Popen([str(sysroot / "App/PaxomCore.exe")], cwd=sandbox,
                              creationflags=subprocess.CREATE_NO_WINDOW) as running:
            expect(3)
            running.wait(timeout=10)
        print("PASS busy fixture refused", flush=True)
        expect(0)
        assert (sysroot / "registered").is_file()
        assert hashlib.file_digest((sysroot / "Setup.exe").open("rb"), "sha256").digest() == hashlib.file_digest(exe.open("rb"), "sha256").digest()
        assert (sysroot / "App/PaxomCore.exe").read_bytes() == (build / "PaxomCore.exe").read_bytes()
        assert next(sysroot.glob("previous-*/Setup.exe")).read_bytes() == b"old"
        assert before == {path: path.read_bytes() for path in data.rglob("*") if path.is_file()}
        print("PASS upgraded 0.0.0.0, app + setup switched, old retained, SQLite + config + profile unchanged",flush=True)
        expect(4)
        print("PASS same version refused")


if __name__ == "__main__":
    main()
