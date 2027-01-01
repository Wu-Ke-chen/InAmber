# InAmber

InAmber is a Linux desktop app that downloads videos in batches, at the highest available resolution, and saves
them as MP4 (or MKV) files. It was made for X (Twitter) posts, and it also downloads from every other site that
[yt-dlp](https://github.com/yt-dlp/yt-dlp), which it is built on, supports: YouTube, Vimeo, Bilibili, TikTok, Reddit and
[more than a thousand others](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md).

![The InAmber main window with three URLs in the download queue](docs/images/main-window.png)

The main window, top to bottom: the **Download Queue** (here with three example URLs) with its **Clear List** and
**Settings** buttons, and below it the execution log, one line high, with the **Download** button beside it. Every
control is explained under [Using the window](#using-the-window).

---

## Core Features

| Feature | Description |
|---|---|
| **📦 Nothing to Install** | The project brings its own Python and Tk: download it and run it. No root access, no package manager. |
| **🌐 X and Every Other yt-dlp Site** | X posts get special care (the login is found in your browser, tracking suffixes are ignored); a URL of any other site goes to yt-dlp as it is, with a browser login if you choose one. |
| **🖥️ Modern GUI** | Desktop app with a light and a dark look — paste URLs, manage your queue, and watch real-time logs without touching a terminal. |
| **🔄 Crash-proof Resume** | Unfinished tasks are atomically persisted to `.processing.list`. Even after a crash or power loss, they are put back into the queue on the next launch (press Download to continue). |
| **📋 Double Buffer Queue** | A batch reads its queue from `.processing.list` while `download_queue.txt` is released immediately, so a URL that a script appends to `download_queue.txt` during a batch is kept for the next round. `download_queue.txt` is the GUI's own saved list, though: while the window is open, edit the list in the window, not the file (see the FAQ). |
| **🔁 Smart Retry & Error Isolation** | Each URL is tried up to 3 times in total (the first try plus 2 retries, 5 s apart; change it under Settings → Advanced → Max Attempts). Errors that retrying cannot fix are not retried. If the network is down (3 URLs in a row fail that way), the batch stops and those URLs stay in the list instead of ending up in `failed_urls.txt`. It also stops, and keeps the remaining URLs, when the disk is full or over its quota, when the download folder cannot be used, or when yt-dlp cannot be run. On failure, the URL is appended to `failed_urls.txt` without blocking the remaining downloads. |
| **🔒 Single Instance Protection** | OS-level file lock (`flock`) prevents duplicate processes from corrupting files. |
| **⬆️ Auto-update yt-dlp** | Checks for yt-dlp updates once at GUI startup, in the background (Download is enabled when it finishes), to keep downloads working. |
| **🛡️ Argument Injection Protection** | The `--` separator ends yt-dlp's option parsing, so nothing in the URL list can be read as an option (for example `--exec`). |
| **💾 Atomic Writes** | Queue updates use "write-to-temp, then atomic replace" — `.processing.list` is never zeroed out mid-write. |
| **🔌 Extensible Config** | Sites, languages and download settings each have a documented extension point: see [How to extend](#how-to-extend). |

---

## Requirements

**Nothing has to be installed.** Download the project from GitHub and start it: it brings its own Python and Tk, and
needs no root access. `yt-dlp` and FFmpeg are fetched into the project folder the first time you press **Download**
(about 200 MB, once): yt-dlp from its [nightly builds](https://github.com/yt-dlp/yt-dlp-nightly-builds), FFmpeg from the
[FFmpeg-Builds](https://github.com/FFmpeg-Builds/FFmpeg-Builds) project (a GPL build of FFmpeg's master branch). Each
download is checked against the SHA-256 checksums that its project publishes next to it, and is not installed if they do
not match. The first batch with a URL of another site than X also fetches [Deno](https://deno.com), the JavaScript
runtime yt-dlp needs for YouTube: about 40 MB to download, and about 100 MB on disk once unpacked (the download is
deleted after it is installed). It is checked the same way. Without it the batch still runs; YouTube then offers fewer
formats.

- **Linux on x86_64 or aarch64** with a graphical session: X11, or Wayland with XWayland. Windows and macOS are not
  supported: the program relies on `/proc` and on Linux builds of the bundled runtime, yt-dlp and ffmpeg.
- **Chinese text** (the Traditional Chinese interface you can switch to; English is the default) needs a Chinese font
  on the system, which any desktop set up for Chinese has.
- **A project folder that can run programs**: not on a `noexec` disk (some USB sticks and shared partitions), and with
  no colon (`:`) anywhere in its path. The launch script says so when one of these is the problem; moving the project to
  your home folder fixes both.
- **Other CPUs** (32-bit x86 or ARM, RISC-V, ...) have no bundled runtime: install Python 3.10+, tkinter,
  `customtkinter` and `ffmpeg` yourself, and the same launch script uses them.

The launch script prints its messages in Traditional Chinese. For a colon in the path, a `noexec` disk or an
unsupported CPU it says "路徑含有冒號", "不允許執行程式" or "沒有內附的執行環境" respectively.

Tested in plain distribution images with only fonts added, as a normal user, through to a merged video and the full test
suite: Ubuntu 20.04, 22.04, 24.04 and 26.04, Debian 11, 12 and 13, Kali, Fedora 45, AlmaLinux 10, Rocky Linux 9,
openEuler 24.03, Mageia 9, openSUSE Tumbleweed and Leap 15.6 / 16.0, Arch, Manjaro, Void, Gentoo, Alpine and the
`nixos/nix` image. On a real Linux Mint 22 desktop, the window and the full test suite were tested, but not a download.
On aarch64 the bundle has only been run under emulation, up to the main window.

---

## Usage

### Step 1: Log into X (cookies)

This tool needs your X (Twitter) session cookie to access restricted videos. Anyone who has that cookie can use your
account: see the [Security Warning](#security-warning).

> ⚠️ **Account risk:** X's [Terms of Service](https://x.com/en/tos) forbid accessing X by automated means other than
> through X's published interfaces, and X may suspend the account of anyone who breaks them. This tool is not one of
> those interfaces, so it can get the account you log in with suspended: use an account you can afford to lose.

**Recommended:** simply log into x.com in Firefox, Chrome, Chromium, Brave, Opera, Edge or Vivaldi.
The downloader finds the browser profile that holds the login automatically (Firefox: classic, XDG
`~/.config/mozilla/firefox`, Snap and Flatpak locations are supported). A browser that is not logged into X is left
alone: without a login or a `cookies.txt`, X downloads go as a guest and yt-dlp gets no browser's cookies. The exception
is a browser whose cookie database the program cannot read or find: yt-dlp is then tried on it, and it is used, with all
of its cookies, only if yt-dlp finds the X login there.

Chrome, Chromium, Brave, Opera, Edge and Vivaldi encrypt their cookies, as a rule with a key kept in the system's
keyring. Before using one, the program checks that yt-dlp can decrypt the X login; if it cannot (on KDE, for example,
without `kwallet-query`), the log says so and `cookies.txt` is used instead.

**Alternative:** provide a `cookies.txt` in **Netscape HTTP Cookie** format (must contain `auth_token` and `ct0`).
The program never writes into the file (it only restricts it to your user): for each download yt-dlp gets a private
copy of the lines it can load. So a new export takes effect with the next download (with the next batch, where the
running one did not start from this file), and cookies the site changes during a download are not kept.

**Browser extensions for export** (examples, not endorsements):
- Chrome: [Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc)
- Firefox: [cookies.txt](https://addons.mozilla.org/en-US/firefox/addon/cookies-txt/)

Such an extension can read your browser's cookies, that is, your logins: install one only if you trust it.

Export the file, name it `cookies.txt`, and place it in the project root. Then remove the extension again.

**Other sites** (YouTube, Instagram, ...): public videos need no login. For a video that needs an account, log into the
site in your browser, then choose that browser under **Settings → Advanced → Browser for Other Sites**. Every
download from a site other than X then gets that browser's cookies (yt-dlp's `--cookies-from-browser`); X still finds
its own login by itself. The setting is off by default, because:

- An account used this way can be restricted: YouTube in particular may flag an account that downloads with yt-dlp.
- With Chrome, Chromium, Brave, Opera, Edge or Vivaldi, reading the cookies can make the system's keyring ask for its
  password.
- With Firefox, a login made in the last few minutes may not be readable yet: yt-dlp does not read the part of
  Firefox's database that is still in its write-ahead log. Try again after a while, or after closing Firefox.

When yt-dlp cannot read a single cookie of the chosen browser, the log says so and the batch downloads as a guest.

### Step 2: Launch the GUI

```bash
sh start.sh
```

The first start takes a few seconds longer while the bundled runtime is unpacked.
If the window does not appear, the script shows why (its own messages are in Traditional Chinese); the full text is
in `startup_error.log`.

### Step 3: Download

1. Paste video URLs into the queue box (one per line; right-click → **Paste URL** also works): X posts, or the pages
   of any other site yt-dlp supports. A line that starts with `#` is a note and is not downloaded. A URL pasted twice
   is downloaded once; for X posts, tracking suffixes (`?s=20`, `/video/1`, ...) do not make it a different URL.
2. Click **Download**. While it runs the same button reads **Stop**: it ends the current download and puts every
   unfinished URL back into the list. After Stop, a closed window or a failed attempt, a video that comes in segments
   (HLS or DASH, as on many sites) is downloaded from the start again; one that is a single file, as in an X post, is
   resumed.
3. Watch the log beside the button: while a video downloads, it shows the title and a progress bar. Double-click it to
   see the whole log in a window of its own.

### Step 4: View results

- **Success**: Videos saved in the download folder (the project root unless you
  [choose another one](#choosing-another-download-folder)) as `Uploader_Title_ID.mp4`, or `.mkv` if you
  [picked that container](#using-the-window) (the ID keeps names unique; where yt-dlp only has a file name to go by,
  as for a direct video link or a page it has no extractor for, an 8-character tag of the URL is added to the ID; for a
  site that names no uploader, the name starts with `[]_`). Where the download folder takes shorter file names than
  usual (an encrypted home folder), uploader and title are cut shorter; a video saved there before under its longer name
  is then downloaded once more.
- **Failure**: Failed URLs recorded in `failed_urls.txt`. Paste them back into the queue to retry.
- **Logs**: Full details in `download.log`.

### Using the window

Main window:

- Queue box: one URL per line. The header counts the valid ones ("Download Queue (N valid URL(s) entered)"): every
  `http://` or `https://` URL, except the pages of X that are not a post, a broadcast or a Space (X's home page, a
  profile page: yt-dlp cannot download them either). A URL ends at Chinese punctuation (`，`, `！`, `（`, `……` ...), so a
  comment that starts with such a mark may follow it without a space (other text only behind a post of X). A URL that
  contains such a mark itself has to be pasted percent-encoded, as a browser copies it from its address bar; only the
  name of a media file (`影片（完整版）.mp4`) may keep its marks, though never `……`. So put a space in front of a comment
  that ends like such a name (`，附上.mp3`). A line that starts with `#` is a note: it is neither counted nor downloaded
  and stays in the box, which also keeps a URL for later. Other lines without a URL stay in the box too. The queue is
  saved to `download_queue.txt` as shown, a couple of seconds after you change it (not while a download runs) and when
  you close the window, and loaded again on the next start.
- Right-click the queue box for **Paste URL** and **Clear List**; the **Clear List** button empties the box too.
- **Settings** opens the Settings window (below).
- **Download** and **Stop** are the same button (Step 3). While yt-dlp is checked for updates at startup it reads
  **Checking for Updates...** and cannot be pressed.
- The execution log beside the button shows the latest message; the mouse wheel goes back to earlier ones. While a
  video downloads, its title, a progress bar and the percentage take the place of the message (the megabytes so far
  instead of the percentage where the size is not known, as for a live stream). **Double-click** it to open the whole
  log in a window of its own (`download.log` keeps everything).
- While a download runs, the queue box, **Clear List** and **Settings** are locked. Closing the window then asks for
  confirmation, and if you confirm, the unfinished URLs come back on the next start. At other times it asks only when
  the list cannot be saved (a full disk, a read-only folder).

Settings window (changes take effect at once and are saved to `settings.json`):

- **General → Language**: English or 繁體中文. The interface and the execution log switch immediately.
- **General → Appearance**: the screen is the default, light or dark as your desktop asks for (dark if it has no
  preference); the sun is always light, the moon always dark. Rest the pointer on one to see its name.
- **General → Save Location**: see [Choosing another download folder](#choosing-another-download-folder). **Browse**
  shows the folder chooser of your desktop (through the XDG desktop portal; without one, `zenity` or `kdialog`, and a
  plain built-in chooser where there is none of these). **Open** opens the folder in your file manager (`xdg-open`);
  **Default** goes back to the project folder.
- **Advanced → Max Attempts**: 1, 2, 3 (default) or 5 tries per URL, the first try included (1 = no retry).
- **Advanced → Container Format**: `mp4` (default) or `mkv` for new downloads; the FAQ explains what happens to videos
  you already have.
- **Advanced → Browser for Other Sites**: **Off** (default: a guest) or the browser whose login the sites other than X
  use, see [Step 1](#step-1-log-into-x-cookies).
- **About**: the version, and the state of **yt-dlp Engine** and **FFmpeg Converter**: **Ready** means the `yt-dlp` or
  `ffmpeg` file is in the project folder, **Missing** that it is not (both are missing until the first download).
- A Settings window that is still open when a download starts refuses changes to **Save Location**, **Max Attempts**,
  **Container Format** and **Browser for Other Sites** with a notice; **Language** can still be changed.

![Settings window, General tab: Save Location, Language and Appearance](docs/images/settings-general.png)

The **General** tab: **Save Location** with its path box and the **Browse**, **Open** and **Default** buttons; under
**Interface**, **Language** as a drop-down list and **Appearance** as three icon buttons. The sidebar on the left lists
**General**, **Advanced** and **About**.

![Settings window, Advanced tab: Max Attempts, Container Format and Browser for Other Sites](docs/images/settings-advanced.png)

The **Advanced** tab: **Max Attempts**, **Container Format** and **Browser for Other Sites**, each a drop-down list.

### Choosing another download folder

**Settings → General → Save Location** (Browse, or type a path). A typed path is trimmed, and `~` and `$HOME`-style
variables in it are expanded like in a shell; a folder picked with Browse is taken exactly as it is.

- The folder must be writable: `/etc`, a read-only folder, a full disk and the like are refused with the reason. It is
  checked again when a batch starts and when a download fails, so a folder that became unusable (the disk filled up, the
  drive was unplugged) stops the batch once the URL being downloaded is given up, and your URLs stay in the list.
- A folder yt-dlp would not honor is refused too: when you pick one whose own name contains `$VARIABLE` text or ends
  with a space, or whose name is not valid UTF-8 (typically garbled names from Windows archives; rename the folder).
- A folder that does not exist yet is created when you press **Enter**, close the Settings window, switch tabs or
  start a download; merely clicking elsewhere only shows a hint.
- If the saved folder is missing at startup (external drive not connected), the project folder is used for this run and
  your choice is kept in `settings.json` until you pick another folder.
- The project folder itself (the default) is saved as an empty `download_dir`, not as a path: a copied, moved or renamed
  project folder keeps downloading into itself.

---

## Security Warning

> ⚠️ **`cookies.txt` contains your X account session token. Anyone with this file can access your account.**

- **NEVER** upload `cookies.txt` to GitHub or any public platform.
- **NEVER** share this file with anyone.
- `.gitignore` is an **allow-list**: only the project's own files can be added to Git, so a cookie export under any name
  (`x.com_cookies.txt`, `my-cookies.json`, ...) is ignored, and so is everything else nobody listed.
- A second guard looks at the **content**: `tools/check-secrets.sh` refuses a commit or a push that contains a cookie
  export, an `auth_token` / `ct0` value or a private key, whatever the file is called. It also catches `git add -f` and
  a login pasted into a source file. Binary files are refused as well (a browser's cookie database is one), except the
  runtime bundles `bundled-runtime/linux-*.tar.gz` and the screenshots in `docs/images/*.png`. Enable it once per clone,
  before your first commit, from the project folder:

  ```bash
  git config --unset core.hooksPath  # only to undo the setting that earlier versions of this file asked for
  for hook in pre-commit pre-push; do
      printf '#!/bin/sh\nexec "$(git rev-parse --show-toplevel)/tools/githooks/${0##*/}" "$@"\n' > ".git/hooks/$hook"
      chmod +x ".git/hooks/$hook"
  done
  ```

  The two small hooks this writes into `.git/hooks` run those of `tools/githooks`. Do not point `core.hooksPath` at that
  folder instead: git would then run whatever hooks the checked-out branch has there, so that looking at a stranger's
  branch could run their program. What remains: a commit or push made while on such a branch runs its version of the two
  hooks; on a branch without `tools/` both are refused; and a `core.hooksPath` of your own (`git config --global`) keeps
  them from running.

  The tests (`tests/test_secret_guard.py`) run the same check on every tracked file and run both hooks in a throwaway
  repository. Skipping the hooks on purpose takes `--no-verify`, and GitHub's web upload never runs them.
- **Short links** (`https://t.co/...`) can lead to any website, not only to X: yt-dlp follows them as they are. When the
  cookies come from Chrome, Chromium, Brave, Opera, Edge or Vivaldi, yt-dlp holds all of that browser's cookies, so on
  that website it is logged in as you, as your browser would be (each cookie still goes only to its own website). From
  Firefox it gets X's cookies only: the program copies them for each download into a private temporary folder (in
  `$XDG_RUNTIME_DIR`, or in the temporary folder where that is not set or full) and deletes the copy when the download
  ends.
  A `cookies.txt` is copied the same way, but whole: cookies of other sites that it holds go to yt-dlp too. (A Firefox
  whose database the program cannot read is the exception, see
  [Step 1](#step-1-log-into-x-cookies).)
  Paste short links only from sources you trust; when in doubt, open the link in the browser first and paste the X
  address it leads to.
- **Browser for Other Sites** (off by default): yt-dlp then reads all cookies of that browser for every download from a
  site other than X, and sends each cookie only to its own website. The program itself keeps no copy of them.

---

## FAQ

**Q: "InAmber is already running"?**

Check for leftover processes of the program (`pgrep -af inamber`). A stale `downloader.lock` file alone does not
block startup.

**Q: "Cannot use the lock file" or "Cannot use the log file"?**

`downloader.lock` or `download.log` is owned by another user, or the folder is read-only. The usual cause is starting
the app once with `sudo`, which leaves files owned by root. Give the folder back to yourself with
`sudo chown -R "$USER" .` (run it in the project folder), or delete the two files
(`sudo rm downloader.lock download.log`).

**Q: I updated the program. Where is `start_gui.sh`?**

It is now `start.sh`, and the startup log it writes is `startup_error.log` instead of `gui_startup.log` (the first start
deletes the old log). A shortcut or menu entry of your own that runs `start_gui.sh` has to be changed to `start.sh`. If
you updated by copying the new files over the old folder, delete the `start_gui.sh` that is left there.

**Q: I updated the program. Where are my list and log files?**

Some have new names:

| Earlier name | Name now |
|---|---|
| `list.txt` | `download_queue.txt` |
| `download_failed.txt`, before that `failed_list.txt` | `failed_urls.txt` |
| `downloader.log` | `download.log` |

The first start after the update renames them, so your queue, your failed URLs and your log are kept. A file that
already has the new name is never replaced: the earlier one is then left as it is and is not read (for the two lists the
log says so), so move over what you still need and delete it. A script of your own that uses an earlier name has to be
changed to use the current one.

**Q: I updated the program. Why were lines of my list downloaded that used to stay in it?**

Up to this version only X URLs were downloaded, and every other line stayed in the list as a note, a link to another
site included. Now every `http://` or `https://` URL is downloaded, and its line leaves the list afterwards like any
URL. To keep a line as a note, start it with `#`. That rule is new as well: a line that starts with `#` (`#1 https://...`,
a pasted text that begins with a hashtag) is no longer downloaded, even with an X URL in it.

**Q: Why did a line disappear when I edited `download_queue.txt` while the window was open?**

The window owns `download_queue.txt`: it loads the file once at start and writes its list back shortly after you change
it, on **Download** and on close. A line that was added to the file but is not in the window at one of those moments is
dropped, and a line appended in the few milliseconds while the file is rewritten (start and end of a batch) can be lost.
Add URLs in the window; appending to the file from a script is only reliable in the middle of a batch.

**Q: Why do URLs end up in `failed_urls.txt`?**

The reason is in `download.log` (and the log panel), on the lines marked `yt-dlp:`. Common causes:

1. Log into x.com again in your browser (or re-export `cookies.txt`) — your session may have expired.
2. The post was deleted or has no video (open it in a browser to check).
3. For X, confirm the URL is a post, a broadcast or a Space on `https://x.com/` or `https://twitter.com/`, or a
   `https://t.co/` link.
4. Some accounts restrict video access by privacy settings.
5. `Unsupported URL`: yt-dlp cannot download from that page (a site it does not support, or a page without a video).
6. On another site, a video that needs an account: choose a browser under **Settings → Advanced → Browser for Other
   Sites** (see [Step 1](#step-1-log-into-x-cookies)). DRM-protected and region-locked videos cannot be downloaded.
7. `Postprocessing:`: the video was downloaded, but FFmpeg could not put it together or read it (a damaged file, for
   one). Trying again would not help. What was downloaded stays in the download folder.

**Q: A URL stays in the list after every batch, and the log blames the network?**

A URL whose host does not exist (mistyped, or a site that is gone) fails the way a network that is down does: it stays
in the list instead of going to `failed_urls.txt`, and three such URLs in a row stop the batch. Check the address
and remove it from the list.

**Q: What is a file ending in `.unreadable` in the project folder?**

A list file (`download_queue.txt` or `.processing.list`) that could not be read at startup. It is renamed so that nothing
overwrites it, and a message says so. Open it (if its permissions are the reason, correct them first), copy what you
still need into the queue box, then delete it.

**Q: Why did a playlist or channel URL download so many videos?**

A URL of a video that is also in a playlist (`watch?v=...&list=...`) downloads just the video, and the log says that
the URL has more (another part of a Bilibili video has its own URL, with `?p=2` and so on). The URL of a playlist or
channel itself downloads all of its videos, one after another, and a live stream is recorded until it ends. **Stop**
ends it; the videos already downloaded stay.

A playlist, channel or feed URL is one entry of the list. When one of its videos fails with an error worth retrying,
the URL is tried again for the videos that are missing: those already saved are not downloaded a second time (on many
sites their pages are not even fetched again). With one still missing after the last attempt, the URL counts as failed
although the others are there: it goes to `failed_urls.txt`, or, after a network error, stays in the list.

Of an X post every video is downloaded, those of a post it quotes too. Where a link in a post (`https://t.co/...`) leads
to a playlist on another site, at most its first 8 videos are (a channel's page counts as several lists, one for its
videos, shorts and live streams each).

Every recording of a live stream is a file of its own, named with the time it started. After **Stop**, or when the
recording fails, what was recorded is in a file ending in `.mp4.part`: remove the `.part` to play it.

**Q: YouTube offers only low resolutions, or the log says "No supported JavaScript runtime"?**

yt-dlp needs a JavaScript runtime for YouTube. The program fetches Deno for that with the first batch that has a URL of
another site than X; when that failed (offline, or a CPU without a Deno build), the log says so, and the next such
batch tries again. If that download fails, a `deno` on your PATH is used instead. Deno is not updated by itself: delete the `deno`
file in the project folder, and the next batch with a URL of another site fetches the current one.

**Q: Why won't the GUI start?**

```bash
sh start.sh   # then read startup_error.log
# or manually:
.runtime/$(uname -m)/bin/python -m inamber
```

The usual cause is a session without an X server: Tk needs X11 or XWayland (GNOME and KDE start XWayland by themselves;
a few Wayland compositors need it switched on).

**Q: Why does my yt-dlp configuration file (`~/.config/yt-dlp/config`, `yt-dlp.conf`) have no effect?**

On purpose: the program starts yt-dlp with `--ignore-config`. Otherwise yt-dlp would also read a `yt-dlp.conf` that sits
in the download folder, and a folder that other people can write to (a shared drive, a synced folder) could change what
yt-dlp does. Put options in `Config` (`config.py`) instead.

**Q: Why are downloads slow?**

Speed depends on your connection, and sites (X, YouTube, ...) may rate-limit requests. The built-in retry mechanism handles transient
failures automatically. Downloads are one at a time, so a long list simply takes longer; a failing URL never blocks
the ones after it.

**Q: I switched the [container format](#using-the-window) (mp4 ↔ mkv). What happens to videos I already have?**

The switch only affects new downloads; it is lossless (the video and audio streams are copied, not re-encoded). A video
that the container cannot hold (WMV or VP8 in `mp4`, for example) therefore stays in the format it was downloaded in,
and the log says so (a video and its audio that come as two files and cannot be put together stay two files, and the
URL counts as failed). For a video whose file already exists in the *other* format, yt-dlp currently behaves differently
depending on the direction:

- mp4 → mkv: nothing is downloaded again; the existing `.mp4` is converted to `.mkv` and the `.mp4` is removed.
- mkv → mp4: the video is downloaded again and both the `.mkv` and the new `.mp4` stay in the folder.

That is the usual case, a single video file. A video that yt-dlp has to assemble from separate video and audio streams
is downloaded again in both directions, and both files stay.

---

## Project Structure

```
InAmber/
├── inamber/            # The program (python3 -m inamber); each module is described under Architecture
│   ├── __init__.py
│   ├── __main__.py
│   ├── config.py
│   ├── sites.py
│   ├── file_utils.py
│   ├── system.py
│   ├── cookies.py
│   ├── dependencies.py
│   ├── downloader.py
│   ├── translations.py
│   ├── chooser.py
│   └── gui.py
├── start.sh            # Linux launch script (installs nothing)
├── bundled-runtime/    # The bundled Python and Tk, one archive per CPU (see bundled-runtime/README.md)
├── tools/              # build-runtime.sh rebuilds those archives; check-secrets.sh and githooks/ keep logins out of Git
├── requirements.txt    # Python packages that go into the bundled runtime
├── pyproject.toml      # Developer tools (Ruff) and their settings; the program itself needs no installation
├── .gitignore          # An allow-list: only the listed kinds of file can be added to Git
├── tests/              # Offline test suite (backend + GUI), see "Testing"
├── docs/               # The screenshots shown in this README (docs/images/)
├── LICENSE             # GNU General Public License, version 3
├── cookies.txt         # Optional: X login cookies (only needed if no browser is logged in)
├── download_queue.txt  # URLs to download
├── yt-dlp              # yt-dlp binary (auto-downloaded on first run)
├── ffmpeg              # FFmpeg binary (auto-downloaded on first run)
├── deno                # Deno, for YouTube (auto-downloaded with the first batch that has a URL of another site)
└── README.md           # This document
```

Auto-generated at runtime:

```
├── .runtime/           # The unpacked runtime (written by the launch script on the first start)
├── settings.json       # Persistent user settings (download_dir, max_retries, merge_format, language, style, other_sites_browser)
├── .processing.list    # Active download queue (internal)
├── downloader.lock     # Empty file of the single-instance lock (stays; only a running program holds the lock)
├── download.log        # Full execution log (with tracebacks)
├── failed_urls.txt     # Failed URLs (one per line)
└── startup_error.log   # GUI startup errors (written by the launch script)
```

---

## Architecture

Dependencies only point downwards:
`gui → (downloader, translations) → (cookies, dependencies) → (sites, system) → config → file_utils`.
The backend never imports the GUI, so it can be driven or tested without a display.

The program runs on the bundled runtime, not on the system's Python: `bundled-runtime/README.md` explains what is in it
and how to rebuild it. It carries its own C library, so yt-dlp, ffmpeg and the other programs it starts are the only
link to the host; they must never inherit a plain `LD_LIBRARY_PATH` (see `_LOADER_SCRIPT` in `dependencies.py`), nor
the bundle's CA list and Tcl/Tk paths that `bin/python` exports for itself (`system.host_env()` removes them).

| Module | Responsibility |
|---|---|
| `chooser.py` | The folder chooser of **Browse**, a program of its own that asks the desktop portal over D-Bus, else zenity or kdialog. Imports nothing of the package. |
| `file_utils.py` | `atomic_write_text()` (temp file + fsync + replace), `remove_stale_temp_files()` (deletes what a killed write left behind), `folder_problem()` (why a folder cannot be the download folder: unusable name, or nothing can be written in it). No dependency on the rest of the package. |
| `config.py` | `Config`: paths, retries, timeouts, language, look, yt-dlp format/output template, tool URLs, `settings.json` persistence. |
| `sites.py` | `Site` (URL prefixes, cookie domains, login cookie, non-retryable errors, yt-dlp format), `X`, `GENERIC` (every other site), `find_site()`, `extract_urls()`, `normalize_url()`. |
| `system.py` | `ProcessManager` (tracks/kills child process groups), `LockManager` (flock single instance), `QueueManager` (`.processing.list` resume), `atomic_write_lines()`, `rename_old_data_files()` (renames the data files of earlier versions), `setup_logger()` (renames the log of earlier versions), `desktop_prefers_light()`. |
| `cookies.py` | `BrowserCookieManager`: finds the browser profile logged into a site (or a valid cookies file) and picks one cookie source for the whole batch; for a site without a login cookie of its own, the browser chosen in Settings. |
| `dependencies.py` | `EnvManager`: detects `yt-dlp` / `ffmpeg` (and Deno, for a batch with another site than X), auto-downloads if missing, updates yt-dlp; where the system cannot start them (Alpine, NixOS), runs them through the bundled dynamic loader. |
| `downloader.py` | `DownloaderCore` (yt-dlp call, its progress, retries) and `DownloadThread` (queue → dependencies → cookies → download loop). |
| `translations.py` | `TRANSLATIONS` (UI), `LOG_TRANSLATIONS` / `LOG_ARG_TRANSLATIONS` (one table per language), `t()`, `format_log_entry()`. |
| `gui.py` | CustomTkinter GUI: `App`, `SettingsDialog`, `CustomMessageBox` (dialogs share `_Dialog`), `GUILogHandler`, `DownloadLine` (the progress over the log), `OptionMenu` (with its list, `OptionList`), `StyleSwitch`, `Popup` (the rounded box of the option lists, of the style names and of the right-click menu), `Theme` (fonts, and each color for the light and the dark look). |

### How to extend

- **Add a site**: a site that is not listed is downloaded already, as one of `GENERIC` in `sites.py`. A site of its
  own is worth adding when it needs more than that: its login found in the browsers, its URLs normalized, its own
  "retrying cannot help" errors or yt-dlp format. Append a `Site(...)` to `SITES` in `sites.py` (see `X` as the
  template); the URLs on its hosts are then its alone. URL filtering, normalizing, cookie detection and "retrying
  cannot help" errors are all driven by its fields. Give each site its own `cookies_name` (the file in the project
  folder that holds its cookies; X keeps `cookies.txt`). Optional fields: `canonical_url` (the part of a URL to keep;
  when set, it also decides which of the site's URLs count: X's profile pages do not) and `ytdlp_format` (yt-dlp's
  `-f`; `Config.FORMAT` when not set).
  Add the site's `login_hint` to `LOG_ARG_TRANSLATIONS` in `translations.py` as well
  (`tests/test_translations.py` fails until you do).
- **Add a language**: add it to `Config.SUPPORTED_LANGUAGES`, then add its entries to `LANGUAGE_OPTIONS`,
  `TRANSLATIONS`, `LOG_TRANSLATIONS` and `LOG_ARG_TRANSLATIONS` in `translations.py` (data only, no code).
  `tests/test_translations.py` checks that every UI string and log message is covered.
- **Add a log message**: write it in English and add its translation to
  `LOG_TRANSLATIONS_ZH` (the same test enforces it).
- **Change quality / file names / retries / timeouts**: edit `Config` in `config.py` (`FORMAT_SORT` caps nothing by
  default; use e.g. `res:720,proto:https` to limit the resolution, without `quality`, which would still pick a site's
  original file of any size; keep `.NB` byte limits in `OUTPUT_TEMPLATE`, see the comment there).
- **Change the look**: edit `Theme` in `gui.py`.
- **Add a browser**: add it to `Config.SUPPORTED_BROWSERS` (+ `_CHROMIUM_DIRS` and, for its Flatpak,
  `_CHROMIUM_FLATPAK_IDS` in `cookies.py` for Chromium-based ones).
- **Add a kind of file to the repository** (a new folder or file type): add a `!` line for it to `.gitignore`. It is an
  allow-list, so a file nobody listed is never picked up by `git add .`; `tests/test_secret_guard.py` fails when a
  tracked file is not covered.

### How to debug

Everything is logged to `download.log` (and the GUI log panel). Run the backend pieces directly, e.g.:

```bash
.runtime/$(uname -m)/bin/python -c "from inamber.sites import normalize_url; print(normalize_url('https://x.com/u/status/1/video/1'))"
```

---

## Testing

The suite runs fully offline: it uses a fake `yt-dlp`, a throwaway `HOME` and temp directories,
so your real browsers, `cookies.txt`, `download_queue.txt` and logs are never touched.

```bash
.runtime/$(uname -m)/bin/python -m unittest discover -s tests -v
```

`.runtime/` appears after the first start of the launch script. GUI tests need a display and are skipped automatically
without one. Tests that use the real `yt-dlp` binary (e.g. output-template length) are skipped when `./yt-dlp` is
missing. The fake `yt-dlp` of the test suite is a bash script, so the tests need bash even though the program does not.
The tests of `.gitignore` and of the commit guard need `git`; without it they are skipped, and most of them are also
skipped in a copy that has no `.git` folder. A single file runs from inside `tests/`:
`cd tests && ../.runtime/$(uname -m)/bin/python -m unittest test_translations`.

`tests/test_translations.py` and `tests/test_extension_points.py` double as executable documentation of the
extension points above.

---

## License

Copyright (C) 2026 Wu-Ke-chen

InAmber is free software: you can redistribute it and/or modify it under the terms of the GNU General Public
License as published by the Free Software Foundation, version 3 of the License.

InAmber is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
You should have received a copy of it in [LICENSE](LICENSE); if not, see <https://www.gnu.org/licenses/>.

This covers everything original in this repository (the code, the documentation and the screenshots), including files
that carry no license notice of their own. The bundled runtime in `bundled-runtime/` redistributes third-party software
under its own licenses (see `bundled-runtime/README.md`); `yt-dlp`, FFmpeg and Deno are downloaded on first use and
keep theirs.

## Disclaimer

InAmber is intended for personal, educational and technical-research use. That is a statement of intent, not a
condition of its license, which is the GNU GPL version 3 alone (see [License](#license)). This project has no official
affiliation with X Corp. or with any other site it downloads from. X and Twitter are trademarks of X Corp. All media
content downloaded through this tool remains the intellectual property of its respective creators and must not be used
for commercial purposes or unauthorized distribution. Users are solely responsible for complying with applicable local
laws and the terms of service of the sites they download from. To the
extent permitted by applicable law, the user assumes full responsibility for any legal liabilities or account risks
resulting from the use of this tool, and the developer disclaims all liability. Sections 15 through 17 of the GNU GPL
version 3 (see [LICENSE](LICENSE)), on warranty and liability, apply as well.
