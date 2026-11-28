import os
import pathlib

# Lets live tests pick up CFCRAWLER_TEST_PROXY from a gitignored .env locally;
# CI sets it from the `live-tests` environment secret instead.
_env_file = pathlib.Path(__file__).parent.parent / ".env"
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())
