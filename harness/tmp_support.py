"""Temp directories that get removed when the test ends.

``tempfile.mkdtemp`` is never cleaned up by the interpreter: 700 harness tests
left ~50k ``memcore_*`` directories and ~900 MB behind in the system temp dir.
"""
import atexit
import shutil
import tempfile

_orphans = []


def mkdtemp(case=None, prefix=''):
    """``tempfile.mkdtemp(prefix=...)``, removed at the case's teardown.

    Without a case (module-level fixtures) the directory is removed at exit.
    """
    path = tempfile.mkdtemp(prefix=prefix)
    if case is None:
        _orphans.append(path)
    else:
        case.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


@atexit.register
def _remove_orphans():
    for path in _orphans:
        shutil.rmtree(path, ignore_errors=True)
