"""Local output and scratch directories for SMKDS tools."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parents[1]


def build_path(path):
    root = PROJECT / 'build'
    dest = (PROJECT / path).resolve()
    if root.is_symlink() or (dest != root and root not in dest.parents):
        raise ValueError(f'Build output must stay inside {root}: {path}')
    return dest


def prepare_output(parser, path):
    if Path.cwd() != PROJECT:
        parser.error('Run the build from the SMKDS project root')
    try:
        out = build_path(path)
        tmp = build_path('build/.nds-tmp')
        cache = build_path('build/go-cache')
    except ValueError as error:
        parser.error(str(error))
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ.update(TMPDIR=str(tmp), GOTMPDIR=str(tmp), GOCACHE=str(cache))
    return out


def scratch_dir(prefix):
    tmp = build_path('build/.nds-tmp')
    tmp.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=tmp)
