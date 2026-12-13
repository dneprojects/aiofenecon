# Releasing aiofenecon to PyPI

Creating a **GitHub release** runs `.github/workflows/publish.yml`, which builds
the sdist + wheel and uploads them to PyPI via Trusted Publishing (no API token).

## One-time setup

1. PyPI → account → *Publishing* → *Add a pending publisher*: project
   `aiofenecon`, owner `dneprojects`, repository `aiofenecon`, workflow
   `publish.yml`, environment `pypi`.
2. GitHub environment `pypi` in the repository settings.

## Each release

1. Bump `__version__` in `src/aiofenecon/__init__.py` and add a `CHANGELOG.md` entry.
2. Commit, then create a GitHub release whose tag is `vX.Y.Z`.
3. Check the Actions run and the PyPI page.
