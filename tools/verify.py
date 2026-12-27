"""One offline entry point for deterministic regressions and the real filter script."""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    node = shutil.which('node')
    if not node:
        print('[ERROR] Node.js is required for the filter regression; validation incomplete.')
        return 2
    for command in ([sys.executable,'-m','unittest','discover','-s','tests','-v'],
                    [node,'tests/test_srcfilter.js']):
        result = subprocess.run(command,cwd=ROOT)
        if result.returncode:
            return result.returncode
    print('[OK] Deterministic Python/browser regressions and the real filter script passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
