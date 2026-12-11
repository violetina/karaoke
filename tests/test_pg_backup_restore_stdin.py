"""pg_backup.sh must hand pg_restore the dump on STDIN, never as a path.

Regression for the nightly karaoke-k8s-pgbackup failure (every night 2026-12-06..11): the script ran
`sudo -u postgres pg_restore ... /home/tina/karaoke-backups/.pgdump.X/karaoke-k8s.dump`, and postgres cannot
traverse /home/tina (mode 750) -> "could not open input file: Permission denied".
The script is run against fake `sudo`/`kubectl` so no cluster or database is touched.
"""
from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "kind_bg" / "pg_backup.sh"
DUMP = b"PGDMP-fake-dump-bytes"


def _fakes(tmp: Path) -> dict:
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "kubectl").write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        echo "kubectl $*" >> "$FAKE_LOG"
        case " $* " in *" get deploy/postgres "*) exit 0;; esac
        printf 'PGDMP-fake-dump-bytes'
    """))
    (bin_dir / "sudo").write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        # fake sudo: drop `-n -u postgres`, log the command, capture stdin for pg_restore
        while [[ "$1" == -* ]]; do if [[ "$1" == "-u" ]]; then shift 2; else shift; fi; done
        cmd=$(basename "$1"); echo "$cmd ${*:2}" >> "$FAKE_LOG"
        case "$cmd" in
          pg_restore) cat > "$FAKE_STDIN" ;;
          psql) echo 42 ;;
        esac
    """))
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (tmp / "backups").mkdir()
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(tmp / "calls.log"),
            "FAKE_STDIN": str(tmp / "restore.stdin"), "BACKUP_ROOT": str(tmp / "backups")}


def _run(tmp_path: Path, *args: str):
    env = _fakes(tmp_path)
    r = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
    log = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return r, log, tmp_path / "restore.stdin"


def test_restore_reads_stdin_not_a_path(tmp_path):
    r, log, stdin_file = _run(tmp_path, "kind-karaoke-green")
    assert r.returncode == 0, r.stderr
    restore = [l for l in log if l.startswith("pg_restore")]
    assert len(restore) == 1
    assert "--no-owner -d karaoke_k8s_restore_tmp" in restore[0]
    assert ".dump" not in restore[0], f"pg_restore was given a file path (postgres cannot read /home/tina): {restore[0]}"
    assert stdin_file.read_bytes() == DUMP        # the dump reached pg_restore through stdin, intact


def test_swap_only_after_a_clean_restore(tmp_path):
    r, log, _ = _run(tmp_path, "kind-karaoke-green")
    assert r.returncode == 0, r.stderr
    kinds = [l.split()[0] for l in log if l.split()[0] in ("dropdb", "createdb", "pg_restore", "psql")]
    assert kinds.index("pg_restore") < len(kinds) - kinds[::-1].index("psql") - 1   # a psql (the rename) comes after the restore
    assert any("RENAME TO karaoke_k8s" in l for l in log)
    assert "host karaoke_k8s ready" in r.stdout


def test_default_context_is_live(tmp_path):
    r, log, _ = _run(tmp_path)            # no argument
    assert r.returncode == 0, r.stderr
    assert any("--context kind-karaoke-green" in l for l in log)
    assert not any("--context kind-karaoke " in l for l in log)   # never silently the (deleted) blue cluster


def test_missing_cluster_postgres_is_not_an_error(tmp_path):
    env = _fakes(tmp_path)
    (tmp_path / "bin" / "kubectl").write_text("#!/usr/bin/env bash\nexit 1\n")
    r = subprocess.run(["bash", str(SCRIPT), "kind-nope"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "nothing to back up" in r.stdout
