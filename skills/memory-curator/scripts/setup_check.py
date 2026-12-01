#!/usr/bin/env python3
"""memory-curator 실행 환경 점검. 기본은 점검만 하고, --install을 주면 빠진 프로그램을 설치함.
설치는 스킬이 목록을 사용자에게 보여주고 승인받은 뒤에 --install로 다시 실행함.

  python setup_check.py [--archive <보관 저장소 폴더>] [--install]
"""
import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

WINGET = {
    "git": "Git.Git",
    "gh": "GitHub.cli",
    "python": "Python.Python.3.13",
    "google-drive": "Google.GoogleDrive",
}
APT = {"git": "git", "gh": "gh", "python": "python3", "rclone": "rclone"}


def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def drive_installed():
    if platform.system() != "Windows":
        return shutil.which("rclone") is not None, "rclone"
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),):
        if Path(base, "Google", "Drive File Stream").exists():
            return True, "google-drive"
    return False, "google-drive"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", default=os.environ.get("CLAUDE_ARCHIVE") or os.getcwd())
    ap.add_argument("--install", action="store_true")
    a = ap.parse_args()

    checks = {
        "python": sys.version_info >= (3, 11),
        "git": shutil.which("git") is not None,
        "gh": shutil.which("gh") is not None,
    }
    if checks["gh"]:
        rc, _ = run(["gh", "auth", "status"])
        checks["gh-login"] = rc == 0
    ok, drive_key = drive_installed()
    checks[drive_key] = ok

    archive = Path(a.archive)
    cfg_path = archive / "config.json"
    checks["archive-git"] = (archive / ".git").exists()
    cfg = {}
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    checks["config.json"] = cfg_path.exists()
    if cfg.get("artifact_root"):
        checks["artifact_root"] = Path(cfg["artifact_root"]).exists()

    missing = [k for k, v in checks.items() if not v]
    installable = [k for k in missing if k in (WINGET if platform.system() == "Windows" else APT)]
    report = {"os": platform.system(), "archive": str(archive), "checks": checks, "missing": missing,
              "install": {k: (f"winget install -e --id {WINGET[k]}" if platform.system() == "Windows"
                              else f"sudo apt-get install -y {APT[k]}") for k in installable},
              "manual": [k for k in missing if k not in installable]}
    if a.install and installable:
        done = {}
        for k in installable:
            cmd = (["winget", "install", "-e", "--id", WINGET[k], "--accept-source-agreements",
                    "--accept-package-agreements"] if platform.system() == "Windows"
                   else ["sudo", "apt-get", "install", "-y", APT[k]])
            rc, out = run(cmd)
            done[k] = "ok" if rc == 0 else out[-300:]
        report["installed"] = done
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main())
