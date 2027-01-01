#!/bin/sh
# Refuses anything that looks like a login. Checks what "git diff" or "git log" selects and exits 1 when a file that
# is added or changed has a name that must never be committed, is binary (only the runtime bundles and the README
# screenshots may be), or an added line looks like a cookie export, an auth_token / ct0 value or a private key.
# Prints "path: reason", never the value. It exits 2, which refuses too, when git cannot be asked.
#
#   sh tools/check-secrets.sh diff --cached     (tools/githooks/pre-commit: what is staged)
#   sh tools/check-secrets.sh log <range>       (tools/githooks/pre-push: every commit in the range)
#
# It looks at the CONTENT, so it does not matter what a file is called (x.com_cookies.txt, notes.txt ...).
# Plain sh, git and the basic tools (awk, grep, tr, cut, sort, mktemp): no Python, like the launch script.
set -u
LC_ALL=C; export LC_ALL
T=$(printf '\t')
cmd=${1:?usage: check-secrets.sh diff|log <what to check>}; shift
[ "$cmd" != log ] || set -- -m --format= "$@"                     # each parent of a merge, no commit headers
dir=$(mktemp -d "${TMPDIR:-/tmp}/check-secrets.XXXXXX") || exit 2
trap 'rm -rf "$dir"' EXIT
rec=$dir/lines

# T (type change) too: a tracked link replaced by a file is new content. The -c settings beat the user's: with
# log.diffMerges=off or log.showRoot=false "git log" leaves changes out, and log.showSignature=true writes its verdict
# into the list of names.
changes() {
  git -c core.quotepath=off -c log.diffMerges=separate -c log.showRoot=true -c log.showSignature=false \
      "$cmd" --no-color --no-ext-diff --diff-filter=ACMRT "$@"
}

# Which files are added or changed, and which are binary, comes from git's NUL separated list, never from the text of
# a patch: "added<TAB>deleted<TAB>name", "-<TAB>-<TAB>name" for a binary file. --no-renames lists a rename as the new
# file it makes. A newline in a name becomes \001, so that one name stays one line.
changes --numstat -z --no-renames "$@" > "$dir/numstat" || exit 2
tr '\n\000' '\001\n' < "$dir/numstat" > "$dir/files" || exit 2

# The added lines: L<TAB>label<TAB>text. The label, from the "+++" line, only says where a finding is: no rule decides
# by it. git puts a TAB after a name that holds a space; left there, it would shift the columns the rules read.
changes -p -U0 --no-prefix "$@" > "$dir/patch" || exit 2
awk -v T="$T" '
  /^diff --git / { hdr = 1; label = ""; next }
  /^@@/          { hdr = 0; next }
  hdr            { if (/^\+\+\+ /) { label = substr($0, 5); sub(/\t$/, "", label) } next }
  /^\+/          { print "L" T label T substr($0, 2) }
' "$dir/patch" > "$rec" || exit 2

say()   { sort -u | while IFS= read -r p; do printf '  %s: %s\n' "$p" "$1"; done; }
paths() { cut -f3- "$dir/files"; }
lines() { grep -i -E "^L${T}[^$T]*$T$1" "$rec" | cut -f2; }

out=$(
  # Names that must never be committed: cookie files, the program's own data, logs, downloads.
  # Exempt: the tracked Claude Code permission rules. -x -F: this path only; another settings.json may hold user data.
  paths | grep -v -x -F '.claude/settings.json' \
        | grep -i -E '(^|/)settings\.json$|(^|/)(download_(queue|failed)|failed_urls|(failed_)?list)\.txt$|\.log(\.[0-9]+)?$|cookie[^/]*\.(txt|json|sqlite|db|jar)$|\.(mp4|mkv|webm|m4a|part|ytdl|unreadable)$' \
        | say 'a file that holds login data, personal data or a download'
  # Binary content never reaches the line checks below (a browser's cookie database, whatever it is called). The
  # exceptions: the runtime bundles, and the PNG screenshots of the README directly in docs/images/ (as .gitignore).
  # The bundles were runtime/linux-*.tar.gz until a925391: pre-push sees that name in the history on a first push.
  grep "^-$T-$T" "$dir/files" | cut -f3- \
    | grep -v -E '^((bundled-)?runtime/linux-[^/]+\.tar\.gz|docs/images/[^/]+\.png)$' \
        | say 'a binary file (a browser database? a download?); only bundled-runtime/linux-*.tar.gz and docs/images/*.png may be binary'
  # A Netscape cookie file (curl and yt-dlp mark HttpOnly cookies with a "#HttpOnly_" prefix).
  lines "(#HttpOnly_)?[A-Za-z0-9._*-]+$T(TRUE|FALSE)${T}[^$T]*$T(TRUE|FALSE)${T}[0-9]+${T}[^$T]+($T|\$)" \
        | say 'a cookie-file line (Netscape format)'
  # The values themselves, in the other shapes an export or a pasted header takes.
  # (grep -i: authToken, AUTH-TOKEN, "Auth Token" ... too. Up to 40 characters of any kind between: a padded table, a
  # quoted assignment, a type annotation, or a 'value' key after the name, as in {'name': 'auth_token', 'value': ...}.)
  lines ".*(auth[_ -]?token|ct0).{1,40}[0-9a-f]{32,}"       | say 'an auth_token / ct0 value'
  # A cookie object on several lines, in any language: a key that is just "value", quoted or not (not hash_value ...).
  lines "(.*[^A-Za-z0-9_])?value[^A-Za-z0-9]{1,9}[0-9a-f]{32,}" | say 'a cookie export (long hex "value")'
  lines ".*twid[^A-Za-z0-9]{1,8}u(%3D|=)[0-9]{6,}"          | say 'a twid cookie (your numeric X user id)'
  lines ".*BEGIN [A-Z ]*PRIVATE KEY"                        | say 'a private key'
)

if [ -n "$out" ]; then
  {
    echo "check-secrets: refusing. These look like login data or personal data:"
    printf '%s\n' "$out"
    echo "  (the values are not shown. Unstage a file: git restore --staged <path>. Skipping this check on purpose: --no-verify)"
  } >&2
  exit 1
fi
