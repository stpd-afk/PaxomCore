"""Exercise the actual C# updater and installation transaction without a network or a production key."""
import subprocess
import tempfile
from pathlib import Path

desktop = Path(__file__).resolve().parents[1]
csc = Path("C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe")


def main():
    with tempfile.TemporaryDirectory(prefix="PaxomCore-test-") as directory:
        target = Path(directory) / "Probe.exe"
        subprocess.run([
            str(csc), "/nologo", "/platform:x64", "/target:exe", "/codepage:65001",
            "/r:System.Web.Extensions.dll", f"/resource:{desktop / 'channel.json'},channel",
            f"/out:{target}", str(desktop / "tests/Probe.cs"), str(desktop / "Updates.cs"),
            str(desktop / "Installation.cs"),
        ], check=True, cwd=directory)
        subprocess.run([str(target)], check=True, cwd=directory, timeout=60)


if __name__ == "__main__":
    main()
