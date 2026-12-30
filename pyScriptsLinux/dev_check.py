from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess


def run_git_status(repo: Path) -> dict[str, object]:
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    dirty_lines = [line for line in result.stdout.splitlines() if line.strip()]
    return {
        "repo": str(repo),
        "ok": result.returncode == 0,
        "dirty_files": len(dirty_lines),
    }


def main() -> None:
    targets = [
        Path.home() / "projects",
    ]
    usage = shutil.disk_usage(Path.home())
    free_gb = round(usage.free / (1024**3), 2)

    repos = [
        p.parent
        for base in targets
        if base.exists()
        for p in base.rglob(".git")
        if p.is_dir()
    ]

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "home_free_gb": free_gb,
        "repos": [run_git_status(repo) for repo in sorted(repos)],
    }

    out_path = Path("/mnt/newvolume/NEWPROJECTS2027/pyScriptsLinux/state/dev_check.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
