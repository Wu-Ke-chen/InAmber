"""start.sh: starts the program on a machine that has nothing but the basic shell tools.

PATH holds only those tools, so a launcher that reaches for python3, sudo, pip, curl or a package manager fails here,
and the script runs under `sh` (dash on most systems, so bash-only syntax fails too).
"""

import fnmatch
import glob
import os
import platform
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest

from common import PROJECT, SANDBOX, skip_where_check_sh_cannot_run

ARCH = platform.machine()
BASIC_TOOLS = (
    "sh",
    "tar",
    "gzip",
    "uname",
    "dirname",
    "readlink",
    "mkdir",
    "rm",
    "tail",
    "sleep",
    "nohup",
    "grep",
)
LINK_TARGET = f"_sysconfigdata__linux_{ARCH}-linux-gnu.py"
STAYS_ALIVE = '#!/bin/sh\necho "$(pwd)|$*" >> started.log\nexec sleep 3\n'


class TestLauncher(unittest.TestCase):
    def setUp(self):
        self.project = tempfile.mkdtemp(prefix="專案 資料夾_", dir=SANDBOX)
        shutil.copy(os.path.join(PROJECT, "start.sh"), self.project)
        os.mkdir(os.path.join(self.project, "bundled-runtime"))
        self.bundle = os.path.join(self.project, "bundled-runtime", f"linux-{ARCH}.tar.gz")
        self.unpacked = os.path.join(self.project, ".runtime", ARCH)
        self.tools = tempfile.mkdtemp(prefix="tools_", dir=SANDBOX)
        for tool in BASIC_TOOLS:
            os.symlink(shutil.which(tool), os.path.join(self.tools, tool))

    def make_bundle(self, python: str = STAYS_ALIVE, mode: int = 0o755):
        """A bundle whose bin/python is the given script, with the one symbolic link of the real bundles and its target."""
        script = os.path.join(self.tools, "python-script")
        with open(script, "w") as f:
            f.write(python)
        os.chmod(script, mode)
        with tarfile.open(self.bundle, "w:gz") as tar:
            tar.add(script, arcname="./bin/python")
            tar.add(script, arcname=f"./lib/python3.13/{LINK_TARGET}")
            link = tarfile.TarInfo(f"./lib/python3.13/_sysconfigdata__{ARCH}-linux-gnu.py")
            link.type, link.linkname = tarfile.SYMTYPE, LINK_TARGET
            tar.addfile(link)

    def unpacked_files(self) -> list[str]:
        """What is beside the symbolic link of the bundle, or the link as well if it was unpacked."""
        return os.listdir(os.path.join(self.unpacked, "lib", "python3.13"))

    def add_tool(self, name: str, script: str):
        path = os.path.join(self.tools, name)
        with open(path, "w") as f:
            f.write(script)
        os.chmod(path, 0o755)

    def launch(self, script: str = "start.sh", cwd: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", script],
            cwd=cwd or self.project,
            env={"PATH": self.tools, "DISPLAY": ":0"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
            check=False,
        )

    def started(self) -> list[str]:
        try:
            with open(os.path.join(self.project, "started.log")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_first_launch_unpacks_the_runtime_and_starts_the_program(self):
        self.make_bundle()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.started(), [f"{self.project}|-m inamber"])
        self.assertTrue(os.path.isfile(os.path.join(self.unpacked, "bin", "python")))

    def test_later_launches_reuse_the_unpacked_runtime(self):
        self.make_bundle()
        self.launch()
        kept = os.path.join(self.unpacked, "kept")
        open(kept, "w").close()
        self.launch()
        self.assertTrue(os.path.exists(kept), "the runtime was unpacked again")
        self.assertEqual(len(self.started()), 2)

    def test_an_updated_bundle_replaces_the_unpacked_runtime(self):
        self.make_bundle()
        self.launch()
        old = os.path.join(self.unpacked, "from-the-old-version")
        open(old, "w").close()
        self.make_bundle()
        later = time.time() + 5  # what `git pull` does to the file: a newer modification time
        os.utime(self.bundle, (later, later))
        self.launch()
        self.assertFalse(os.path.exists(old))

    def test_an_interrupted_unpacking_is_not_trusted(self):
        # Killed while unpacking: bin/python may be there while the libraries are not.
        self.make_bundle()
        os.makedirs(os.path.join(self.unpacked, "bin"))
        with open(os.path.join(self.unpacked, "bin", "python"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(self.unpacked, "bin", "python"), 0o755)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.started()), 1)

    def test_a_damaged_bundle_is_reported(self):
        with open(self.bundle, "wb") as f:
            f.write(b"this is not a gzip file")
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn("bundled-runtime/linux-", result.stdout)
        self.assertEqual(self.started(), [])

    def test_the_runtime_is_unpacked_without_its_symbolic_link(self):
        # On a disk without symbolic links (exFAT) tar failed on this one, an unused alias, and nothing started
        # (measured).
        self.make_bundle()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.unpacked_files(), [LINK_TARGET])
        self.assertEqual(len(self.started()), 1)

    def test_a_tar_that_does_not_know_exclude_still_unpacks(self):
        # Some builds of busybox have no --exclude (Ubuntu's, for one): they unpack as before.
        self.make_bundle()
        os.remove(os.path.join(self.tools, "tar"))  # a link: writing through it would change the real tar
        self.add_tool(
            "tar",
            "#!/bin/sh\n"
            'case "$*" in *--exclude*) echo "tar: unrecognized option" >&2; exit 1 ;; esac\n'
            f'exec {shlex.quote(shutil.which("tar"))} "$@"\n',
        )
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("unrecognized", result.stdout)
        self.assertEqual(len(self.started()), 1)

    def test_the_bundles_hold_no_link_but_the_one_left_out(self):
        # A rebuild that brings another link would fail on exFAT again: leave it out too (start.sh, tools/check.sh).
        for bundle in glob.glob(os.path.join(PROJECT, "bundled-runtime", "linux-*.tar.gz")):
            arch = os.path.basename(bundle).removeprefix("linux-").removesuffix(".tar.gz")
            with self.subTest(arch), tarfile.open(bundle) as tar:
                links = [member.name for member in tar if member.issym() or member.islnk()]
                left_out = f"./lib/*/_sysconfigdata__{arch}-linux-gnu.py"  # as start.sh tells tar
                self.assertEqual([name for name in links if not fnmatch.fnmatch(name, left_out)], [])

    def test_a_folder_that_cannot_run_programs_is_explained(self):
        # A noexec mount (a USB stick, a shared partition) fails like a file without the execute bit: access(2) says no.
        # What nohup then prints, a bare "Permission denied", does not tell the user what to do.
        self.make_bundle(mode=0o644)
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn("noexec", result.stdout)
        self.assertEqual(self.started(), [])

    def test_a_colon_in_the_folder_path_is_explained(self):
        # --library-path is a colon-separated list, so "a:b/InAmber" splits in two and the bundled Python cannot
        # find its libraries (measured on Alpine: "libm.so.6: cannot open shared object file").
        self.make_bundle()
        moved = os.path.join(tempfile.mkdtemp(prefix="a:b_", dir=SANDBOX), "InAmber")
        shutil.move(self.project, moved)
        self.project = moved
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn("冒號", result.stdout)
        self.assertFalse(os.path.exists(os.path.join(moved, ".runtime")), "it failed only after unpacking")
        self.assertEqual(self.started(), [])

    def test_a_program_that_dies_at_startup_shows_why(self):
        self.make_bundle('#!/bin/sh\necho "no display found" >&2\nexit 1\n')
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no display found", result.stdout)

    def test_a_cpu_without_bundle_uses_a_complete_system_python(self):
        self.add_tool("python3", '#!/bin/sh\n[ "$1" = -c ] && exit 0\necho "$(pwd)|$*" >> started.log\nexec sleep 3\n')
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.started(), [f"{self.project}|-m inamber"])

    def test_a_cpu_without_bundle_or_python_says_what_is_needed(self):
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn(ARCH, result.stdout)
        self.assertIn("Python 3.10", result.stdout)

    def test_the_startup_log_is_made_anew_for_every_launch(self):
        # It was only emptied: a log made once under umask 0 stayed writable for everyone (found 0666 in the user's
        # project folder), and one that cannot be opened (left by a run with sudo) stopped every launch, with the old
        # log shown as the reason.
        self.make_bundle()
        log = os.path.join(self.project, "startup_error.log")
        umask = os.umask(0o022)
        self.addCleanup(os.umask, umask)
        for n, mode in enumerate((0o666, 0o444), 1):
            with self.subTest(mode=oct(mode)):
                with open(log, "w") as f:
                    f.write("the log of an earlier run\n")
                os.chmod(log, mode)
                result = self.launch()
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len(self.started()), n)  # the program was started
                self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o644)

    def test_the_log_under_its_earlier_name_goes(self):
        # gui_startup.log is startup_error.log now. Left behind, it would sit next to the new one with a stale text.
        self.make_bundle()
        old = os.path.join(self.project, "gui_startup.log")
        open(old, "w").close()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(os.path.exists(old))

    def run_check_sh(self, python3: str) -> str:
        """What tools/check.sh prints, with the script *python3* first on PATH and "tests" that pass at once. It prepares
        the runtime the way start.sh does, then tests and lints."""
        skip_where_check_sh_cannot_run(self)
        self.make_bundle('#!/bin/sh\nprintf "Ran 1 test in 0.1s\\n\\nOK\\n"\n')
        os.mkdir(os.path.join(self.project, "tools"))
        shutil.copy(os.path.join(PROJECT, "tools", "check.sh"), os.path.join(self.project, "tools"))
        self.add_tool("python3", "#!/bin/sh\n" + python3)
        result = subprocess.run(
            ["sh", "tools/check.sh", "--gui"],  # --gui: without a virtual display
            cwd=self.project,
            env={"PATH": f"{self.tools}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertIn("CHECK tests=1 ", result.stdout, result.stderr)
        self.assertEqual(self.unpacked_files(), [LINK_TARGET])
        return result.stdout

    def test_check_sh_finds_pyflakes_with_a_virtual_environment_active(self):
        # An activated .venv (VS Code does that) puts its python3, without pyflakes, first on PATH: all tests ran, then
        # "pyflakes is not available".
        system = ["/usr/bin/python3", "-m", "pyflakes", "--version"]
        if not os.path.exists(system[0]) or subprocess.run(system, capture_output=True, check=False).returncode:
            self.skipTest("the system's python3 has no pyflakes")
        printed = self.run_check_sh('echo "No module named pyflakes" >&2\nexit 1\n')
        self.assertNotIn("pyflakes is not available", printed)

    def test_check_sh_takes_the_pyflakes_of_the_python_on_path_where_it_has_one(self):
        # Installed with pip, as under pyenv or in CI: the system's python3 does not have it then.
        printed = self.run_check_sh('[ "$3" = --version ] || { echo "inamber/x.py:1:1: found by this one"; exit 1; }\n')
        self.assertIn("found by this one", printed)

    def test_a_second_launch_waits_while_another_one_unpacks(self):
        # A double click on the first start ran two launchers that unpacked into the same folder at once, and one of
        # them started the program on a runtime that was still being written (measured: 4 rounds of 15).
        self.make_bundle()
        other = subprocess.Popen(["sleep", "60"])  # the launcher that is unpacking right now
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lock = self.unpacked + ".lock"
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{other.pid}\n")
        launcher = subprocess.Popen(
            ["sh", "start.sh"],
            cwd=self.project,
            env={"PATH": self.tools, "DISPLAY": ":0"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(lambda: launcher.poll() is None and launcher.kill())
        time.sleep(2)
        self.assertEqual(self.started(), [])  # it waits
        os.makedirs(self.unpacked, exist_ok=True)  # the other one finishes and lets go
        subprocess.run(["tar", "-xzf", self.bundle, "-C", self.unpacked], check=True)
        mine = os.path.join(self.unpacked, "from the other launcher")
        open(mine, "w").close()
        open(os.path.join(self.unpacked, ".unpacked"), "w").close()
        shutil.rmtree(lock)
        out, _ = launcher.communicate(timeout=30)
        self.assertEqual(launcher.returncode, 0, out)
        self.assertEqual(len(self.started()), 1)
        self.assertTrue(os.path.exists(mine), "the runtime was unpacked a second time")

    def test_a_lock_left_by_a_killed_launch_does_not_block(self):
        self.make_bundle()
        gone = subprocess.Popen(["true"])
        gone.wait()  # its pid belongs to nobody now
        lock = self.unpacked + ".lock"
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{gone.pid}\n")
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.started()), 1)
        self.assertFalse(os.path.exists(lock))

    def test_a_symbolic_link_to_the_script_starts_the_program_in_the_project(self):
        # Made on the desktop, say: "$0" names the link, so the launcher looked for its files next to the link, said this
        # CPU has no bundled runtime, and ran whatever tkinter.py lay there (measured).
        self.make_bundle()
        desktop = tempfile.mkdtemp(prefix="desktop_", dir=SANDBOX)
        link = os.path.join(desktop, "InAmber")
        os.symlink(os.path.relpath(os.path.join(self.project, "start.sh"), desktop), link)
        chain = os.path.join(desktop, "a link to the link")
        os.symlink(link, chain)
        here = os.path.realpath(self.project)
        for n, script in enumerate((link, chain), 1):
            with self.subTest(script=os.path.basename(script)):
                result = self.launch(script, cwd=desktop)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(self.started(), [f"{here}|-m inamber"] * n)
        self.assertEqual(sorted(os.listdir(desktop)), ["InAmber", "a link to the link"])  # nothing was made there

    def test_cdpath_leads_neither_the_script_nor_bin_python_astray(self):
        # With CDPATH set, cd looks there first, and with "." in it (a common setting) dash and bash print where they
        # went: the real bin/python starts with rt=$(cd "$(dirname "$0")/.." && pwd -P), which then held the path
        # twice, and the program could not start (measured). The script was started as "sh <folder>/start.sh".
        self.make_bundle(
            '#!/bin/sh\nrt=$(cd "$(dirname "$0")/.." && pwd -P)\n'
            'case $rt in *"\n"*) rt="(the path twice)" ;; esac\n'
            'echo "$(pwd)|$rt|$*" >> started.log\nexec sleep 3\n'
        )
        name = os.path.basename(self.project)
        decoy = tempfile.mkdtemp(prefix="decoy_", dir=SANDBOX)
        os.mkdir(os.path.join(decoy, name))  # another folder of the same name
        for cdpath in (f".:{decoy}", f"{decoy}:."):
            with self.subTest(CDPATH=cdpath):
                open(os.path.join(self.project, "started.log"), "w").close()
                result = subprocess.run(
                    ["sh", os.path.join(name, "start.sh")],
                    cwd=os.path.dirname(self.project),
                    env={"PATH": self.tools, "DISPLAY": ":0", "CDPATH": cdpath},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=60,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(self.started(), [f"{self.project}|{self.unpacked}|-m inamber"])
                self.assertEqual(os.listdir(os.path.join(decoy, name)), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
