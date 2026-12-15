import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from importlib.metadata import entry_points

TESTSDIR = pathlib.Path(__file__).parent
SCRIPT_PREFIX = "tv_grab_pyepg_"
VALIDATOR = "tv_validate_grabber"
TIMEOUT = 600
ATTEMPTS = 2  # the live data can change between the validator's grabs


def find_grabbers() -> dict[str, str]:
    """Map grabber script name -> module to run with `python -m`."""
    return {
        ep.name: ep.module
        for ep in entry_points(group="console_scripts")
        if ep.dist is not None
        and ep.dist.name == "pyepggrab"
        and ep.name.startswith(SCRIPT_PREFIX)
    }


def find_configs(script: str) -> list[pathlib.Path]:
    name = script.removeprefix(SCRIPT_PREFIX)
    testdata = TESTSDIR.joinpath(f"test_live_{name}", "testdata")
    return sorted(testdata.glob("testconfig*.conf"))


class TestValidateGrabbers(unittest.TestCase):
    def test_grabbers_found(self) -> None:
        self.assertTrue(find_grabbers(), "no grabbers found, is pyepggrab installed?")

    def test_configs_found(self) -> None:
        for script in find_grabbers():
            with self.subTest(grabber=script):
                self.assertTrue(
                    find_configs(script),
                    f"no testconfig*.conf found for {script}",
                )

    def test_validate(self) -> None:
        if not shutil.which(VALIDATOR):
            msg = f"{VALIDATOR} not found on PATH (install XMLTV, e.g. xmltv-util)"
            if os.environ.get("CI"):
                self.fail(msg)  # CI installs it, so a skip would hide a broken setup
            self.skipTest(msg)

        for script, module in find_grabbers().items():
            for config in find_configs(script):
                with self.subTest(grabber=script, config=config.name):
                    self._validate(module, config)

    def _validate(self, module: str, config: pathlib.Path) -> None:
        cmd = shlex.join([sys.executable, "-m", module])
        output = ""
        for _ in range(ATTEMPTS):
            sp = subprocess.run(
                args=[VALIDATOR, "--keep-files", "--config-file", str(config), cmd],
                capture_output=True,
                check=False,
                text=True,
                timeout=TIMEOUT,
            )
            output = sp.stdout + sp.stderr
            details = collect_kept_files(output)
            if sp.returncode == 0:
                return
            output += details

        self.fail(f"{VALIDATOR} failed:\n{output}")


def collect_kept_files(output: str) -> str:
    """Return the diffs and logs kept by --keep-files, then delete them."""
    match = re.search(r"^Saving output files in (.+)$", output, re.MULTILINE)
    if not match:
        return ""
    keptdir = pathlib.Path(match.group(1).strip())
    parts = [
        f"\n--- {f.name} ---\n{f.read_text(errors='replace')}"
        for f in sorted([*keptdir.glob("*.diff"), *keptdir.glob("*.log")])
    ]
    shutil.rmtree(keptdir, ignore_errors=True)
    return "".join(parts)


if __name__ == "__main__":
    unittest.main()
