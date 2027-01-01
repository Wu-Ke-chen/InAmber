"""What keeps logins out of Git: the .gitignore allow-list, and tools/check-secrets.sh with the git hooks that run it
(nothing that looks like a login may be committed or pushed)."""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from typing import ClassVar

from common import PROJECT, SANDBOX, Base, git_ignores, skip_where_check_sh_cannot_run

SCRIPT = os.path.join(PROJECT, "tools", "check-secrets.sh")
HOOKS = ("pre-commit", "pre-push")
TAB = "\t"
# The samples are assembled here at run time: a line that looks like a login would make the guard refuse this very file.
TOKEN = "ab12" * 10  # 40 hex digits, the shape of an auth_token
BINARY = b"\x89PNG\r\n\x1a\n\x00"  # git calls a file that holds a NUL byte binary
# git as a test needs it: with an author, and without the settings of whoever runs the tests
GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="t",
    GIT_AUTHOR_EMAIL="t@example.invalid",
    GIT_COMMITTER_NAME="t",
    GIT_COMMITTER_EMAIL="t@example.invalid",
)


def check(repo, *selection, env=GIT_ENV):
    """tools/check-secrets.sh on what git selects in *repo*: ("diff", "--cached") is what pre-commit asks about."""
    return subprocess.run(
        ["sh", SCRIPT, *selection],
        cwd=repo,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def hook_setup_commands():
    """The commands README.md gives for turning the hooks on: the tests run them, so that they cannot go stale."""
    with open(os.path.join(PROJECT, "README.md"), encoding="utf-8") as f:
        blocks = re.findall(r"```bash\n(.*?)```", f.read(), re.DOTALL)
    return textwrap.dedent(next(block for block in blocks if ".git/hooks" in block))


def write_files(root, files):
    """*files* is {path below *root*: str or bytes}."""
    for path, content in files.items():
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())


def scan_staged(changes, base=None):
    """What pre-commit says about really staged files: a throw-away repository commits *base* ({path: content}), then
    stages *changes* (the same; None removes the file)."""
    with tempfile.TemporaryDirectory() as repo:

        def git(*args):
            subprocess.run(["git", "-C", repo, *args], env=GIT_ENV, capture_output=True, check=True)

        git("init", "-q")
        if base:
            write_files(repo, base)
            git("add", "-f", "-A")
            git("commit", "-q", "-m", "base")
        for path in (path for path, content in changes.items() if content is None):
            os.remove(os.path.join(repo, path))
        write_files(repo, {path: content for path, content in changes.items() if content is not None})
        git("add", "-f", "-A")
        return check(repo, "diff", "--cached")


def cookie_export():
    """What a browser extension writes: a Netscape cookie file (auth_token is an HttpOnly cookie)."""
    return (
        "# Netscape HTTP Cookie File\n"
        + TAB.join(["#HttpOnly_.x.com", "TRUE", "/", "TRUE", "1893456000", "auth_token", TOKEN])
        + "\n"
    )


class TestScanner(unittest.TestCase):
    LOGINS: ClassVar[dict[str, tuple[str, ...]]] = {
        "Netscape cookie file, HttpOnly line": ("notes.txt", *cookie_export().splitlines()),
        "Netscape line of a session cookie": (
            "a.txt",
            TAB.join([".x.com", "TRUE", "/", "FALSE", "0", "guest_id", "v1"]),
        ),
        "JSON export on one line": ("c.json", f'[{{"domain": ".x.com", "name": "auth_token", "value": "{TOKEN}"}}]'),
        "JSON export, value on its own line": ("c.json", '  "name": "ct0",', f'  "value": "{TOKEN}",'),
        "the same, aligned to its longest key": ("c.json", '  "expiration": 0,', f'  "value":      "{TOKEN}",'),
        "Cookie header in a script": ("t.sh", f"curl -H 'Cookie: auth_token={TOKEN}; ct0={TOKEN}' https://x.com"),
        "environment variable": ("e.txt", f"X_AUTH_TOKEN={TOKEN}"),
        "Python dict": ("t.py", f"COOKIES = {{'auth_token': '{TOKEN}'}}"),
        # These three went through (measured):
        "camelCase name (JavaScript)": ("c.js", f'const authToken = "{TOKEN}";'),
        "kebab-case name (YAML)": ("c.yml", f"auth-token: {TOKEN}"),
        "a table with wide padding": ("t.md", "auth_token" + " " * 12 + TOKEN),
        # And these, where words stand between the name and the value, or the key "value" has no double quotes:
        "Python dict with a name and a value": ("t.py", f"c = {{'name': 'auth_token', 'value': '{TOKEN}'}}"),
        "JavaScript object": ("c.js", f'const c = {{name: "auth_token", value: "{TOKEN}"}};'),
        "keyword arguments": ("t.py", f'Cookie(name="auth_token", value="{TOKEN}")'),
        "annotated assignment": ("t.py", f'auth_token: str = "{TOKEN}"'),
        "a value on its own line, key not quoted": ("c.js", f'  value: "{TOKEN}",'),
        "written with a space in a note": ("n.md", f"Auth Token: {TOKEN}"),
        "twid cookie (the numeric X user id)": ("a.txt", "twid=u%3D" + "1234567890123456789"),
        "private key": ("k.txt", "-----BEGIN " + "OPENSSH PRIVATE KEY-----"),
    }
    NAMES = (
        "x.com_cookies.txt",
        "sub/Cookies.sqlite",
        "cookies.json",
        "settings.json",
        "logs/downloader.log",
        "download_queue.txt",
        "failed_urls.txt",
        "logs/download.log",
        "download_failed.txt",
        "list.txt",
        "failed_list.txt",
        "download_queue.txt.20270101-120000.unreadable",  # the program's rename of a list it cannot read
        "video.mp4",
        "video.mkv.part",
    )
    ORDINARY: ClassVar[dict[str, tuple[str, ...]]] = {
        "this project's own test fixtures": (
            "tests/t.py",
            '("auth_token", "AAA", ".x.com"), ("ct0", "BBB", ".x.com"),',
            'login_cookie="auth_token",',
        ),
        "a long hex that is no token": ("README.md", "sha256: " + "cd34" * 16),
        "long digits in a tweet URL": ("tests/t.py", "https://x.com/user/status/" + "9" * 40),
        "tab separated text": ("data.tsv", TAB.join(["name", "size", "date"])),
        "a source file with cookies in its name": ("inamber/cookies.py", "def export_cookies(self): pass"),
        "placeholders in documentation": (
            "docs.md",
            'auth_token: str = "<your auth_token>"',
            "{'name': 'auth_token', 'value': '...'}",
            "Cookie: auth_token=YOUR_TOKEN; ct0=YOUR_CSRF",
        ),
        "a checksum under a name that only ends in value": (
            "t.py",
            f'hash_value = "{"cd34" * 16}"',
            f'EXPECTED_VALUE = "{"cd34" * 16}"',
            f'defaultValue: "{"cd34" * 16}"',
        ),
    }

    def test_a_login_is_refused_whatever_the_file_is_called(self):
        for label, (path, *lines) in self.LOGINS.items():
            with self.subTest(label):
                result = scan_staged({path: "".join(f"{line}\n" for line in lines)})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(path, result.stderr)
                self.assertNotIn(TOKEN, result.stderr)  # the value itself is never printed

    def test_files_that_must_never_be_committed_are_refused_by_name(self):
        for name in self.NAMES:
            with self.subTest(name):
                result = scan_staged({name: "x\n"})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(name, result.stderr)

    def test_the_shared_claude_settings_may_be_committed(self):
        # The one settings.json that is not the program's own: the Claude Code permission rules every clone shares.
        result = scan_staged({".claude/settings.json": '{"permissions": {"deny": ["Read(/settings.json)"]}}\n'})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_other_settings_json_is_let_through(self):
        for path in ("settings.json", "tests/settings.json", "sub/.claude/settings.json"):
            with self.subTest(path):
                result = scan_staged({path: "{}\n"})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"  {path}: ", result.stderr)
        # A newline in a folder's name must not cut the name in two, one half being the exempt path.
        result = scan_staged({"x\n.claude/settings.json": "{}\n"})
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_the_shared_claude_settings_is_still_searched_for_logins(self):
        # Only its name is let through. The reason is asserted: a refusal for the name would prove nothing here.
        result = scan_staged({".claude/settings.json": f'  "env": {{"X_AUTH_TOKEN": "{TOKEN}"}}\n'})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(".claude/settings.json: an auth_token / ct0 value", result.stderr)
        self.assertNotIn(TOKEN, result.stderr)

    def test_a_name_that_git_puts_in_quotes_is_checked_too(self):
        # In the text of a patch git writes a name that holds ", \ or a tab C-quoted ("my \"cookies\".txt"). The name
        # rules once saw the quoted text and let every such file through (measured with the real hook).
        for name in ('my "cookies".txt', "back\\slash-cookies.txt", f"tab{TAB}cookies.txt", 'odd"dir/settings.json'):
            with self.subTest(name=name):
                result = scan_staged({name: "harmless\n"})
                self.assertEqual(result.returncode, 1, result.stderr)

    def test_names_with_spaces_and_chinese_are_checked_as_they_are(self):
        refused = {
            "my folder/settings.json": "x\n",
            "備份 資料/cookies.txt": "x\n",
            "下載 紀錄.log": "x\n",
            "備份/.claude/settings.json": "x\n",
            "我的 影片 備份.dat": BINARY,
        }
        for path, content in refused.items():
            with self.subTest(path):
                result = scan_staged({path: content})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"  {path}: ", result.stderr)
        for path, content in (("docs/images/主畫面 截圖.png", BINARY), ("筆記 說明.md", "ordinary text\n")):
            with self.subTest(path):
                result = scan_staged({path: content})
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_login_in_a_file_whose_name_holds_spaces_is_still_found(self):
        # git puts a TAB after such a name on the "+++" line. Left in the label, it shifts the columns the content
        # rules read, and only the cookie-file rule would notice this line.
        line = TAB.join([".x.com", "TRUE", "/", "FALSE", "0", "guest_id", "v1"])
        for path in ("my notes.txt", "備份 筆記.txt"):
            with self.subTest(path):
                result = scan_staged({path: line + "\n"})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"  {path}: a cookie-file line", result.stderr)

    def test_ordinary_code_is_left_alone(self):
        for label, (path, *lines) in self.ORDINARY.items():
            with self.subTest(label):
                result = scan_staged({path: "".join(f"{line}\n" for line in lines)})
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_binary_file_is_refused_unless_it_is_a_runtime_bundle_or_a_readme_screenshot(self):
        # Binary content never reaches the line checks: a browser's cookie database without "cookie" in its name
        # (Chromium calls it "Cookies") or a renamed copy went through. The only binary files are the runtime bundles
        # and the screenshots of the README: PNGs directly in docs/images/ (.gitignore opens exactly that, too).
        for path in (
            "profile/Default/Cookies",
            "backup.dat",
            "screenshot.png",
            "docs/screenshot.png",
            "docs/images/sub/x.png",
            "docs/images/Cookies",
            "docs/images/clip.mov",
        ):
            with self.subTest(path):
                result = scan_staged({path: BINARY})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(path, result.stderr)
        for path in (
            "bundled-runtime/linux-riscv64.tar.gz",
            "docs/images/main-window.png",
            "runtime/linux-x86_64.tar.gz",
        ):  # the folder's name until a925391
            with self.subTest(path):
                result = scan_staged({path: BINARY})
                self.assertEqual(result.returncode, 0, result.stderr)
        removed = scan_staged({"profile/Default/Cookies": None}, base={"profile/Default/Cookies": BINARY})
        self.assertEqual(removed.returncode, 0, removed.stderr)  # removing one is the fix

    def test_a_renamed_file_is_checked_under_its_new_name(self):
        # Without --no-renames the renamed file is still refused, but the finding names no file: git's NUL list then
        # puts the "binary" mark in a record of its own, with an empty name, ahead of the two names. This test is here
        # to require that the finding names backup.dat.
        result = scan_staged(
            {"docs/images/shot.png": None, "backup.dat": BINARY}, base={"docs/images/shot.png": BINARY}
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("  backup.dat: a binary file", result.stderr)

    def test_removing_a_leaked_file_is_not_blocked(self):
        result = scan_staged({"settings.json": None}, base={"settings.json": "{}\n"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_it_refuses_when_git_cannot_be_asked(self):
        # Nothing read must never count as nothing found, nor when it is run the old way, with a patch on stdin.
        with tempfile.TemporaryDirectory() as repo:
            subprocess.run(["git", "init", "-q", repo], env=GIT_ENV, check=True)
            self.assertEqual(check(repo, "log", "no-such-commit").returncode, 2)
            self.assertNotEqual(check(repo).returncode, 0)

    def test_a_signed_commit_hides_none_of_its_binary_files(self):
        # log.showSignature=true writes git's verdict in front of the first file in the NUL list, "binary" mark and all.
        if shutil.which("ssh-keygen") is None:
            self.skipTest("ssh-keygen is missing")
        with tempfile.TemporaryDirectory() as folder:
            key, repo = os.path.join(folder, "key"), os.path.join(folder, "repo")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
            subprocess.run(["git", "init", "-q", repo], env=GIT_ENV, check=True)
            write_files(repo, {"backup.dat": BINARY})
            for args in (
                ("config", "gpg.format", "ssh"),
                ("config", "user.signingkey", key + ".pub"),
                ("config", "log.showSignature", "true"),
                ("add", "backup.dat"),
            ):
                subprocess.run(["git", "-C", repo, *args], env=GIT_ENV, check=True)
            signed = subprocess.run(
                ["git", "-C", repo, "commit", "-q", "-S", "-m", "signed"], env=GIT_ENV, capture_output=True, check=False
            )
            if signed.returncode:
                self.skipTest("this git cannot sign with ssh")
            result = check(repo, "log", "HEAD")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("  backup.dat: a binary file", result.stderr)

    def test_the_tracked_files_hold_no_login(self):
        if git_ignores("README.md") is None:
            self.skipTest("not a git checkout")
        empty = subprocess.run(
            ["git", "-C", PROJECT, "hash-object", "-t", "tree", os.devnull], capture_output=True, text=True, check=True
        ).stdout.strip()
        result = check(PROJECT, "diff", empty, env=None)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_whole_history_can_be_pushed_to_a_new_remote(self):
        # On a first push (a new remote, a new repository) pre-push scans every commit. The runtime bundles were first
        # committed as runtime/linux-*.tar.gz; after the folder became bundled-runtime/ only the new name was allowed
        # as a binary file, so the project's own history was refused and only --no-verify could push it.
        if git_ignores("README.md") is None:
            self.skipTest("not a git checkout")
        result = check(PROJECT, "log", "HEAD", env=None)
        self.assertEqual(result.returncode, 0, result.stderr)


class TestHooks(Base):
    """A hook that silently does nothing is worse than none: run the real ones in a throw-away repository."""

    def setUp(self):
        super().setUp()
        if shutil.which("git") is None:
            self.skipTest("git is missing")
        self.repo = os.path.join(self.base, "repo")
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        os.makedirs(os.path.join(self.repo, "tools", "githooks"))
        shutil.copy2(SCRIPT, os.path.join(self.repo, "tools"))
        for hook in HOOKS:
            shutil.copy2(os.path.join(PROJECT, "tools", "githooks", hook), os.path.join(self.repo, "tools", "githooks"))
        self.git("init", "-q", "-b", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
            self.git("config", key, value)
        subprocess.run(["sh", "-c", hook_setup_commands()], cwd=self.repo, env=self.env, check=True)
        self.git("add", "tools")
        first = self.git("commit", "-q", "-m", "tools")  # a clean commit goes through the hook
        self.assertEqual(first.returncode, 0, first.stderr)

    def git(self, *args, check=True):
        """git in the throw-away repository. A step that fails stops the test with git's own message: a setup step that
        did not work must not pass for the refusal a test looks for. check=False where git saying no is the point."""
        result = subprocess.run(
            ["git", "-C", self.repo, *args], env=self.env, capture_output=True, text=True, check=False
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("check-secrets: refusing", result.stderr)  # the hook said no: git did not fail otherwise

    def write(self, name, text):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(text)

    def test_pre_commit_refuses_a_cookie_export_whatever_it_is_called(self):
        self.write("x.com_cookies.txt", cookie_export())
        self.git("add", "-f", "x.com_cookies.txt")  # .gitignore would not even let it in
        result = self.git("commit", "-q", "-m", "oops", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("x.com_cookies.txt", result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)

    def test_pre_commit_refuses_a_login_pasted_into_a_source_file(self):
        self.write("helper.py", "x = 1\n" + cookie_export())
        self.git("add", "helper.py")
        self.assert_refused(self.git("commit", "-q", "-m", "oops", check=False))

    def test_pre_commit_checks_names_that_git_puts_in_quotes(self):
        for name in ('my "cookies".txt', f"tab{TAB}cookies.txt", 'odd"dir/settings.json'):
            with self.subTest(name=name):
                path = os.path.join(self.repo, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self.write(name, "harmless\n")  # only the name gives it away
                self.git("add", "-f", "--", name)
                self.assert_refused(self.git("commit", "-q", "-m", "oops", check=False))
                self.git("reset", "-q")

    def test_pre_commit_accepts_an_ordinary_change(self):
        self.write("README.md", "hello\n")
        self.git("add", "README.md")
        result = self.git("commit", "-q", "-m", "docs")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pre_push_is_the_second_gate(self):
        remote = os.path.join(self.base, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], env=self.env, check=True)
        self.git("remote", "add", "origin", remote)
        first = self.git("push", "-q", "origin", "main")  # a clean history may leave the machine
        self.assertEqual(first.returncode, 0, first.stderr)
        self.write("my-cookies.json", f'[{{"name": "auth_token", "value": "{TOKEN}"}}]\n')
        self.git("add", "-f", "my-cookies.json")
        skipped = self.git("commit", "-q", "--no-verify", "-m", "hook skipped")
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        result = self.git("push", "origin", "main", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("my-cookies.json", result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        on_remote = subprocess.run(
            ["git", "-C", remote, "rev-parse", "main"], env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(on_remote, self.git("rev-parse", "main~1").stdout.strip())  # only the clean push got there

    def test_a_new_repository_behind_an_old_remote_name_gets_the_whole_history_checked(self):
        # The hook left out what refs/remotes/origin/* holds. After "git remote set-url" those are still the old
        # remote's, so a leak the old one had went to the new, public one unchecked (measured).
        self.add_remote()
        self.write("notes.txt", cookie_export())
        self.git("add", "notes.txt")
        self.git("commit", "-q", "--no-verify", "-m", "oops")
        self.git("rm", "-q", "notes.txt")
        self.git("commit", "-q", "-m", "remove it")
        self.git("push", "-q", "--no-verify", "origin", "main")  # the old remote has the leak
        public = os.path.join(self.base, "public.git")
        subprocess.run(["git", "init", "-q", "--bare", public], env=self.env, check=True)
        self.git("remote", "set-url", "origin", public)
        self.write("README.md", "hello\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "docs")
        pushed = self.git("push", "origin", "main", check=False)
        self.assert_refused(pushed)
        self.assertIn("  notes.txt: ", pushed.stderr)
        there = subprocess.run(
            ["git", "-C", public, "for-each-ref"], env=self.env, capture_output=True, text=True, check=True
        )
        self.assertEqual(there.stdout, "")  # nothing got there

    def test_one_push_of_several_refs_checks_what_each_of_them_adds(self):
        # One scan covers all the refs: what the remote's main has must not hide what a new branch adds to it. The
        # branch with the login is neither the first nor the last of them.
        self.add_remote()
        self.git("branch", "tail")
        self.git("switch", "-q", "-c", "side")
        self.write("notes.txt", cookie_export())
        self.git("add", "notes.txt")
        self.git("commit", "-q", "--no-verify", "-m", "oops")
        self.git("switch", "-q", "main")
        self.write("README.md", "hello\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "docs")
        pushed = self.git("push", "origin", "main", "side", "tail", check=False)
        self.assert_refused(pushed)
        self.assertIn("  notes.txt: ", pushed.stderr)
        self.git("push", "-q", "origin", "main")  # on its own the clean branch goes

    def test_a_branch_cannot_add_hooks_and_cannot_drop_the_checks(self):
        # With core.hooksPath=tools/githooks git ran whatever hooks the checked-out branch had there, and none at all on
        # a branch without tools/.
        marker = os.path.join(self.base, "ran")
        self.git("switch", "-q", "-c", "theirs")
        write_files(self.repo, {"tools/githooks/post-checkout": f"#!/bin/sh\ntouch '{marker}'\n"})
        os.chmod(os.path.join(self.repo, "tools", "githooks", "post-checkout"), 0o755)
        self.git("add", "tools")
        self.git("commit", "-q", "-m", "their hook")
        self.git("switch", "-q", "main")
        self.git("switch", "-q", "theirs")
        self.assertFalse(os.path.exists(marker))
        self.git("switch", "-q", "--orphan", "pages")  # a history of its own: tools/ is not in it
        self.write("page.html", "<p>hi</p>\n")
        self.git("add", "page.html")
        result = self.git("commit", "-q", "-m", "page", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tools/githooks/pre-commit", result.stderr)

    def add_remote(self):
        """A bare repository as "origin" that already has the clean history."""
        remote = os.path.join(self.base, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], env=self.env, check=True)
        self.git("remote", "add", "origin", remote)
        self.git("push", "-q", "origin", "main")
        return remote

    def assert_both_gates_refuse_what_is_staged(self, path):
        """pre-commit refuses to commit and names *path*; with that hook skipped, pre-push does the same."""
        committed = self.git("commit", "-q", "-m", "oops", check=False)
        self.assert_refused(committed)
        self.assertIn(f"  {path}: ", committed.stderr)
        self.git("commit", "-q", "--no-verify", "-m", "hook skipped")
        pushed = self.git("push", "origin", "main", check=False)
        self.assert_refused(pushed)
        self.assertIn(f"  {path}: ", pushed.stderr)

    def assert_both_gates_refuse(self, path, content):
        """Both gates refuse the new file *path*."""
        self.add_remote()
        write_files(self.repo, {path: content})
        self.git("add", "-f", "--", path)
        self.assert_both_gates_refuse_what_is_staged(path)

    def assert_both_gates_refuse_a_rename(self, new):
        """Both gates refuse notes.md, an ordinary text file the remote already has, once it is renamed to *new*."""
        self.write("notes.md", "shopping list\nmilk\neggs\n")
        self.git("add", "notes.md")
        self.git("commit", "-q", "-m", "notes")
        self.add_remote()
        os.makedirs(os.path.dirname(os.path.join(self.repo, new)), exist_ok=True)
        self.git("mv", "notes.md", new)
        staged = self.git("diff", "--cached", "--name-status").stdout
        self.assertEqual(staged, f"R100\tnotes.md\t{new}\n")  # a rename to git, not just a new file
        self.assert_both_gates_refuse_what_is_staged(new)

    def test_a_text_file_renamed_to_settings_json_is_refused_by_both_gates(self):
        self.assert_both_gates_refuse_a_rename("settings.json")

    def test_a_text_file_renamed_to_cookies_txt_is_refused_by_both_gates(self):
        self.assert_both_gates_refuse_a_rename("cookies.txt")

    def test_a_text_file_renamed_into_a_folder_ending_in_b_is_refused_by_both_gates(self):
        self.assert_both_gates_refuse_a_rename("x b/.claude/settings.json")

    def test_removing_a_forbidden_file_passes_both_gates_because_removing_it_is_the_fix(self):
        # The policy: removing a file that should never have been committed is the fix, so neither gate stands in its
        # way (they check what is added or changed, not what is removed).
        remote = self.add_remote()
        self.write("settings.json", "{}\n")
        self.git("add", "-f", "settings.json")
        # First, both gates are at work and refuse this very file: only then does "allowed" below mean something.
        self.assert_refused(self.git("commit", "-q", "-m", "oops", check=False))
        self.git("commit", "-q", "--no-verify", "-m", "hook skipped")
        self.assert_refused(self.git("push", "origin", "main", check=False))
        self.git("push", "-q", "--no-verify", "origin", "main")  # now the remote has the file
        self.git("rm", "-q", "settings.json")
        committed = self.git("commit", "-q", "-m", "remove it", check=False)
        self.assertEqual(committed.returncode, 0, committed.stderr)
        pushed = self.git("push", "origin", "main", check=False)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        on_remote = subprocess.run(
            ["git", "-C", remote, "rev-parse", "main"], env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(on_remote, self.git("rev-parse", "main").stdout.strip())  # the removal did arrive

    # The names were cut out of the "diff --git a/X b/X" line after its last " b/", so these two passed as
    # .claude/settings.json and as docs/images/y.png (measured with real git).
    def test_a_folder_ending_in_b_does_not_pass_as_the_shared_claude_settings(self):
        self.assert_both_gates_refuse("x b/.claude/settings.json", "{}\n")

    def test_a_folder_ending_in_b_does_not_pass_as_a_readme_screenshot(self):
        self.assert_both_gates_refuse("x b/docs/images/y.png", BINARY)

    def test_pre_push_sees_every_commit_whatever_the_users_git_settings_say(self):
        # With log.diffMerges=off "git log" shows nothing for a merge, with log.showRoot=false nothing for a first
        # commit: what only such a commit adds left the machine unchecked.
        self.add_remote()
        self.git("config", "log.diffMerges", "off")
        self.git("config", "log.showRoot", "false")
        self.git("switch", "-q", "-c", "side")
        self.git("commit", "-q", "--allow-empty", "-m", "side")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "--no-commit", "side")
        self.write("cookies.json", "{}\n")  # in no commit but the merge itself
        self.git("add", "-f", "cookies.json")
        self.git("commit", "-q", "--no-verify", "-m", "merge")
        pushed = self.git("push", "origin", "main", check=False)
        self.assert_refused(pushed)
        self.assertIn("  cookies.json: ", pushed.stderr)
        self.git("checkout", "-q", "--orphan", "other")  # keeps the files, tools/githooks among them
        self.git("rm", "-q", "--cached", "cookies.json")
        self.write("settings.json", "{}\n")
        self.git("add", "-f", "settings.json")
        self.git("commit", "-q", "--no-verify", "-m", "first commit of another history")
        pushed = self.git("push", "origin", "other", check=False)
        self.assert_refused(pushed)
        self.assertIn("  settings.json: ", pushed.stderr)

    def test_a_link_that_became_a_file_is_scanned_by_both_gates(self):
        # A type change (T: a tracked link replaced by a file) was left out by --diff-filter=ACMR: nothing checked it.
        remote = os.path.join(self.base, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], env=self.env, check=True)
        self.git("remote", "add", "origin", remote)
        os.symlink("README.md", os.path.join(self.repo, "notes.txt"))
        self.git("add", "notes.txt")
        self.assertEqual(self.git("commit", "-q", "-m", "link").returncode, 0)
        self.assertEqual(self.git("push", "-q", "origin", "main").returncode, 0)
        os.remove(os.path.join(self.repo, "notes.txt"))
        self.write("notes.txt", cookie_export())
        self.git("add", "notes.txt")
        refused = self.git("commit", "-q", "-m", "oops", check=False)  # gate 1: pre-commit
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("notes.txt", refused.stderr)
        self.assertEqual(self.git("commit", "-q", "--no-verify", "-m", "hook skipped").returncode, 0)
        pushed = self.git("push", "origin", "main", check=False)  # gate 2: pre-push
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("notes.txt", pushed.stderr)


class TestStartedByGit(unittest.TestCase):
    """git runs a hook, "rebase --exec" or "bisect run" with GIT_DIR (and more) naming its own repository, and then every
    git command started from there works on that one, in whatever folder it is started. The tests' own did: run from a
    linked worktree they left the real repository bare, with the test user and test commits (reproduced)."""

    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git is missing")
        self.folder = tempfile.mkdtemp(prefix="by_git_", dir=SANDBOX)
        theirs = os.path.join(self.folder, "theirs")  # the repository the calling git works on
        subprocess.run(["git", "init", "-q", theirs], env=GIT_ENV, check=True)
        gitdir = os.path.join(theirs, ".git")
        self.env = dict(GIT_ENV, GIT_DIR=gitdir, GIT_INDEX_FILE=os.path.join(gitdir, "index"), GIT_WORK_TREE=theirs)

    def test_the_tests_git_works_in_their_own_folders(self):
        mine = os.path.join(self.folder, "mine")
        program = "import subprocess, sys, common; subprocess.run(['git', 'init', '-q', sys.argv[1]], check=True)"
        subprocess.run([sys.executable, "-c", program, mine], cwd=os.path.dirname(__file__), env=self.env, check=True)
        self.assertTrue(os.path.isdir(os.path.join(mine, ".git")))  # not the repository GIT_DIR named

    def test_check_sh_hands_none_of_it_to_the_tests(self):
        skip_where_check_sh_cannot_run(self)
        # A project that holds check.sh and a runtime bundle whose "python" notes what it was given.
        project = os.path.join(self.folder, "project")
        os.makedirs(os.path.join(project, "tools"))
        os.makedirs(os.path.join(project, "bundled-runtime"))
        shutil.copy(os.path.join(PROJECT, "tools", "check.sh"), os.path.join(project, "tools"))
        python = os.path.join(self.folder, "python")
        with open(python, "w") as f:
            f.write('#!/bin/sh\nenv | grep "^GIT_" > given\nprintf "Ran 1 test in 0.1s\\n\\nOK\\n"\n')
        os.chmod(python, 0o755)
        bundle = os.path.join(project, "bundled-runtime", f"linux-{platform.machine()}.tar.gz")
        with tarfile.open(bundle, "w:gz") as tar:
            tar.add(python, arcname="bin/python")
        result = subprocess.run(  # --gui: no virtual display is needed; the lint steps find nothing to lint
            ["sh", os.path.join(project, "tools", "check.sh"), "--gui"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertIn("CHECK tests=1 ", result.stdout, result.stderr)  # the stand-in ran the "tests"
        with open(os.path.join(project, "given")) as f:
            given = [line.split("=")[0] for line in f]
        self.assertEqual([name for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE") if name in given], [])


class TestHookFilesAreExecutable(unittest.TestCase):
    def test_git_would_skip_a_hook_that_is_not_executable(self):
        # git then only prints a hint and carries on, so the guard would be off without anyone noticing.
        if git_ignores("README.md") is None:
            self.skipTest("not a git checkout")
        listing = subprocess.run(
            ["git", "-C", PROJECT, "ls-files", "-s", "tools/githooks"], capture_output=True, text=True, check=True
        ).stdout
        modes = {fields[3]: fields[0] for fields in (line.split() for line in listing.splitlines())}
        self.assertEqual(modes, {f"tools/githooks/{hook}": "100755" for hook in HOOKS})


class TestGitignoreIsAnAllowList(unittest.TestCase):
    """The old deny-list let `git add .` pick up every file nobody had thought of (x.com_cookies.txt, .env, token.txt,
    a screenshot ...), so a browser's cookie export that kept its default name could be published."""

    # What a browser extension, a user or a tool is likely to leave in the folder, and files of unknown kinds
    # dropped into the folders that are allowed.
    UNKNOWN = (
        "x.com_cookies.txt",
        "www.x.com_cookies.txt",
        "my-cookies.txt",
        "cookies.json",
        "cookies.sqlite",
        ".env",
        "token.txt",
        "session.json",
        "notes.txt",
        "clip.mov",
        "screenshot.png",
        ".claude/settings.local.json",
        "tests/dump.json",
        "tests/x.com_cookies.txt",
        "inamber/session.json",
        "tools/leak.txt",
        "bundled-runtime/cookies.txt",
        "docs/notes.txt",
        "docs/screenshot.png",
        "docs/images/cookies.json",
        "docs/images/clip.mov",
        "docs/images/sub/x.png",
    )
    # New files of the kinds the project already has must keep working without touching .gitignore.
    ALLOWED = (
        "tests/test_new.py",
        "inamber/new_module.py",
        "tools/new-tool.sh",
        "tools/githooks/pre-commit",
        "bundled-runtime/linux-riscv64.tar.gz",
        "LICENSE",
        "CONTRIBUTING.md",
        "docs/images/new-shot.png",
    )

    def setUp(self):
        if git_ignores("README.md") is None:
            self.skipTest("not a git checkout")

    def test_a_file_nobody_listed_is_not_picked_up(self):
        self.assertEqual([p for p in self.UNKNOWN if not git_ignores(p)], [])

    def test_the_kinds_of_file_the_project_has_are_not_ignored(self):
        self.assertEqual([p for p in self.ALLOWED if git_ignores(p)], [])

    def test_every_tracked_file_is_covered(self):
        # A tracked file the patterns would ignore is silently dropped when the project is moved to a new
        # repository (`git add -A` there): add a "!" line to .gitignore for the new kind of file.
        out = subprocess.run(
            ["git", "-C", PROJECT, "ls-files", "-ci", "--exclude-standard", "-z"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual([p for p in out.split("\0") if p], [])


class TestSharedClaudeSettings(unittest.TestCase):
    def test_it_holds_permission_rules_only(self):
        # The one settings.json Git may track (CLAUDE.md): no "env", no "hooks", nothing else that could carry a key.
        path = os.path.join(PROJECT, ".claude", "settings.json")
        if not os.path.exists(path):
            return  # nothing to check; passing, not skipping, on purpose
        with open(path, encoding="utf-8") as f:
            settings = json.load(f)
        self.assertIsInstance(settings, dict)
        self.assertEqual([key for key in settings if key != "permissions"], [])


if __name__ == "__main__":
    unittest.main()
