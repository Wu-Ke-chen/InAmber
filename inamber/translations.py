"""Localization (i18n) tables and helpers for GUI labels and execution logs."""

from .config import Config

LANGUAGE_OPTIONS: dict[str, str] = {
    "English": "en",
    "繁體中文": "zh_TW",
}
LANGUAGE_LABELS: dict[str, str] = {v: k for k, v in LANGUAGE_OPTIONS.items()}

TRANSLATIONS: dict[str, dict[str, str]] = {
    "en": {
        "btn_yes": "Yes",
        "btn_no": "No",
        "btn_ok": "OK",
        "dlg_notice": "Notice",
        "dlg_error": "Error",
        "dlg_warning": "Warning",
        "dlg_startup_failed": "Startup Failed",
        "msg_already_running": "InAmber is already running.",
        "msg_lock_failed": "Cannot use the lock file. Check its permissions.\n{error}",
        "msg_log_failed": "Cannot use the log file. Check its permissions.\n{error}",
        "msg_dir_change_busy": "Cannot change the folder while downloading.",
        "msg_dir_create_failed": "Failed to create folder:\n{error}",
        "msg_dir_not_writable": "Cannot write to this folder. Choose another one.\n{error}",
        "msg_dir_bad_name": "This path has unsupported characters. Choose another folder.\n{path}",
        "msg_settings_busy": "Cannot change settings while downloading.",
        "msg_force_close": "Exiting now may damage the file being downloaded.\nExit anyway?",
        "msg_close_unsaved": "The list could not be saved: changes to it will be lost.\nExit anyway?",
        "msg_list_unreadable": "A list file could not be read and was renamed.\nWhat it holds is not in the list:\n{files}",
        "msg_no_valid_url": "Paste a URL to download first.",
        "settings_title": "Settings",
        "settings_sidebar_header": "SETTINGS",
        "tab_general": "General",
        "tab_advanced": "Advanced",
        "tab_about": "About",
        "section_interface": "Interface",
        "label_language": "Language",
        "label_style": "Appearance",
        "style_default": "System Default",
        "style_light": "Light",
        "style_dark": "Dark",
        "section_storage": "Storage",
        "label_download_dir": "Save Location",
        "btn_browse": "Browse",
        "btn_open": "Open",
        "btn_default": "Default",
        "status_autosaved": "✓ Auto-saved",
        "status_save_failed": "! Could not save settings.json. Changes last only until the app is closed.",
        "status_folder_pending": "This folder does not exist yet. Press Enter to create and use it.",
        "dlg_select_dir": "Select Download Folder",
        "section_network": "Network & Retries",
        "label_max_retries": "Max Attempts",
        "desc_max_retries": "How many times a URL is tried if downloads keep failing (the first try included; 1 = no retry).",
        "section_media": "Media Format",
        "label_container_format": "Container Format",
        "desc_container_format": "Preferred output container format for merged audio and video.",
        "section_login": "Sign-in",
        "label_other_sites_browser": "Browser for Other Sites",
        "desc_other_sites_browser": "Sites other than X use this browser's login, for videos that need an account. Off: as a guest.",
        "opt_off": "Off",
        "section_env": "Environment & Dependencies",
        "about_version_title": "Version",
        "about_ytdlp_title": "yt-dlp Engine",
        "about_ffmpeg_title": "FFmpeg Converter",
        "about_env_title": "Execution Environment",
        "badge_ready": "Ready",
        "badge_missing": "Missing",
        "queue_count": "Download Queue ({count} valid URL(s) entered)",
        "btn_clear_list": "Clear List",
        "btn_settings": "Settings",
        "menu_paste_url": "Paste URL",
        "placeholder_urls": "Paste links, one per line",
        "btn_download": "Download",
        "btn_stop": "Stop",
        "btn_checking_updates": "Checking for Updates...",
        "progress_one": "Downloading: {title}",
        "progress_batch": "Downloading ({number}/{count}): {title}",
        "log_expanded_title": "Execution Log (Expanded)",
    },
    "zh_TW": {
        "btn_yes": "是",
        "btn_no": "否",
        "btn_ok": "確定",
        "dlg_notice": "提示",
        "dlg_error": "錯誤",
        "dlg_warning": "警告",
        "dlg_startup_failed": "啟動失敗",
        "msg_already_running": "InAmber 已在執行中。",
        "msg_lock_failed": "無法使用鎖定檔，請檢查檔案權限。\n{error}",
        "msg_log_failed": "無法使用日誌檔，請檢查檔案權限。\n{error}",
        "msg_dir_change_busy": "下載中，無法變更資料夾。",
        "msg_dir_create_failed": "無法建立資料夾：\n{error}",
        "msg_dir_not_writable": "無法寫入此資料夾，請改選其他資料夾。\n{error}",
        "msg_dir_bad_name": "路徑含有不支援的字元，請改選其他資料夾。\n{path}",
        "msg_settings_busy": "下載中，無法變更設定。",
        "msg_force_close": "現在離開可能損毀下載中的檔案。\n確定要離開嗎？",
        "msg_close_unsaved": "清單沒有存到，尚未存檔的變更會遺失。\n確定要離開嗎？",
        "msg_list_unreadable": "清單檔無法讀取，已改名保留。\n裡面的內容沒有放進清單：\n{files}",
        "msg_no_valid_url": "請先貼上要下載的網址。",
        "settings_title": "設定",
        "settings_sidebar_header": "設定",
        "tab_general": "一般",
        "tab_advanced": "進階",
        "tab_about": "關於",
        "section_interface": "介面",
        "label_language": "介面語言",
        "label_style": "介面風格",
        "style_default": "系統預設",
        "style_light": "淺色",
        "style_dark": "深色",
        "section_storage": "儲存",
        "label_download_dir": "儲存位置",
        "btn_browse": "瀏覽",
        "btn_open": "開啟",
        "btn_default": "預設",
        "status_autosaved": "✓ 已自動儲存",
        "status_save_failed": "! 無法儲存 settings.json，變更只在本次執行期間有效。",
        "status_folder_pending": "此資料夾尚未建立，按 Enter 即可建立並使用。",
        "dlg_select_dir": "選擇下載資料夾",
        "section_network": "網路與重試",
        "label_max_retries": "最大嘗試次數",
        "desc_max_retries": "單一網址持續下載失敗時，最多嘗試幾次（含第一次，1 = 不重試）。",
        "section_media": "媒體格式",
        "label_container_format": "封裝格式",
        "desc_container_format": "合併音訊與視訊時偏好的輸出封裝格式。",
        "section_login": "登入",
        "label_other_sites_browser": "其他網站的登入瀏覽器",
        "desc_other_sites_browser": "X 以外的網站改用這個瀏覽器的登入狀態，下載需要帳號的影片。關閉：以訪客身分下載。",
        "opt_off": "關閉",
        "section_env": "環境與相依套件",
        "about_version_title": "版本",
        "about_ytdlp_title": "yt-dlp 引擎",
        "about_ffmpeg_title": "FFmpeg 轉檔器",
        "about_env_title": "執行環境",
        "badge_ready": "已就緒",
        "badge_missing": "缺少",
        "queue_count": "下載佇列（已輸入 {count} 個有效網址）",
        "btn_clear_list": "清空清單",
        "btn_settings": "設定",
        "menu_paste_url": "貼上網址",
        "placeholder_urls": "貼上連結，一行一個",
        "btn_download": "開始下載",
        "btn_stop": "停止下載",
        "btn_checking_updates": "正在檢查更新...",
        "progress_one": "正在下載：{title}",
        "progress_batch": "正在下載（{number}/{count}）：{title}",
        "log_expanded_title": "執行日誌（展開）",
    },
}

LOG_TRANSLATIONS_ZH: dict[str, str] = {
    # gui.py
    "InAmber GUI started.": "InAmber GUI 已啟動。",
    "CustomTkinter %s has no window_dpi_scaling_dict: closed windows stay in memory.": (
        "CustomTkinter %s 沒有 window_dpi_scaling_dict：關閉的視窗會一直留在記憶體。"
    ),
    "Download folder: %s": "下載資料夾：%s",
    "Saved download folder not found (drive not connected?): %s": "找不到已儲存的下載資料夾（磁碟未連接？）：%s",
    "Download folder set to: %s": "下載資料夾已設定為：%s",
    "Cannot save %s: the change lasts only until the app is closed.": "無法儲存 %s：此變更只在本次執行期間有效。",
    "Max attempts set to: %d": "最大嘗試次數已設定為：%d",
    "Merge format set to: %s": "封裝格式已設定為：%s",
    "Browser for other sites set to: %s": "其他網站的登入瀏覽器已設定為：%s",
    "Language set to: %s": "介面語言已設定為：%s",
    "Appearance set to: %s": "介面風格已設定為：%s",
    "UI callback failed": "介面回呼執行失敗",
    "yt-dlp update check failed.": "yt-dlp 更新檢查失敗。",
    "Failed to load initial list: %s": "載入初始清單失敗：%s",
    "%s could not be read and is kept as %s. What it holds is not in the list.": (
        "%s 無法讀取，已改名為 %s 保留，裡面的內容沒有放進清單。"
    ),
    "Loaded %d unfinished URL(s) from %s.": "已載入 %d 個未完成的網址（來源：%s）。",
    "Cannot save download_queue.txt: %s": "無法儲存 download_queue.txt：%s",
    "Cannot start the download: %s": "無法開始下載：%s",
    "User forced termination. Cleaning up background processes...": "使用者強制終止程式，正在清理背景程序...",
    "Received signal %d, closing.": "收到訊號 %d，正在關閉。",
    "Application closed.": "應用程式已關閉。",
    "Starting download task for %d URL(s).": "開始執行下載任務，共 %d 個網址。",
    "Cannot use %s (%s): the default settings apply, and the next change of a setting replaces the file.": (
        "無法使用 %s（%s）：改用預設設定，下次變更設定時會覆寫此檔案。"
    ),
    "Cannot create the download folder %s: %s": "無法建立下載資料夾 %s：%s",
    "Cannot start xdg-open: %s": "無法啟動 xdg-open：%s",
    "xdg-open could not open %s (exit code %d)": "xdg-open 無法開啟 %s（結束碼 %d）",
    "Cannot start the folder chooser of the desktop: %s": "無法啟動桌面的資料夾選擇器：%s",
    "Cannot use the folder chooser of the desktop (exit code %d): using Tk's own.": (
        "無法使用桌面的資料夾選擇器（結束碼 %d），改用 Tk 內建的。"
    ),
    # dependencies.py
    "✗ %s is not executable: %s": "✗ %s 無法執行：%s",
    "✓ %s is ready": "✓ %s 已就緒",
    "Missing or corrupted %s detected, attempting to download automatically...": "偵測到 %s 缺失或損毀，正在嘗試自動下載...",
    "This system cannot start %s by itself; using the bundled dynamic loader.": "此系統無法直接啟動 %s，改用內附的動態載入器。",
    "✓ yt-dlp download complete": "✓ yt-dlp 下載完成",
    "✗ yt-dlp download failed: %s": "✗ yt-dlp 下載失敗：%s",
    "  Please download manually: %s": "  請手動下載：%s",
    "✗ Cannot auto-download FFmpeg for this architecture (%s). Please install ffmpeg with your system's package manager.": (
        "✗ 無法為此系統架構（%s）自動下載 FFmpeg，請用系統的套件管理工具安裝 ffmpeg。"
    ),
    "Extracting ffmpeg...": "正在解壓縮 ffmpeg...",
    "✗ ffmpeg not found in tar.xz": "✗ 在 tar.xz 壓縮檔中找不到 ffmpeg",
    "✓ ffmpeg extraction complete": "✓ ffmpeg 解壓縮完成",
    "✓ Using the system ffmpeg: %s": "✓ 改用系統的 ffmpeg：%s",
    "✗ ffmpeg download or extraction failed: %s": "✗ ffmpeg 下載或解壓縮失敗：%s",
    "  Please download manually: https://ffmpeg.org/download.html": "  請手動下載：https://ffmpeg.org/download.html",
    "! No Deno build for this architecture (%s): YouTube may offer fewer formats.": (
        "! 此系統架構（%s）沒有 Deno 可用：YouTube 可能缺少部分畫質。"
    ),
    "✓ Deno download complete": "✓ Deno 下載完成",
    "! Deno download failed (%s): YouTube may offer fewer formats.": "! Deno 下載失敗（%s）：YouTube 可能缺少部分畫質。",
    "Checking for yt-dlp updates...": "正在檢查 yt-dlp 更新...",
    "Could not find %s, skipping update.": "找不到 %s，略過更新。",
    "✓ yt-dlp update check complete": "✓ yt-dlp 更新檢查完成",
    "yt-dlp update failed, continuing execution.\n%s": "yt-dlp 更新失敗，繼續執行。\n%s",
    "yt-dlp update timed out, continuing execution.": "yt-dlp 更新逾時，繼續執行。",
    "Cannot run %s (%s), skipping update.": "無法執行 %s（%s），略過更新。",
    # downloader.py
    "! No valid %s authentication detected. Attempting download anyway (success rate may be low).": (
        "! 未偵測到有效的 %s 登入驗證，仍將嘗試下載（成功率可能較低）。"
    ),
    "✗ Unsupported site, skipping: %s": "✗ 不支援的網站，略過：%s",
    "URL normalized: %s → %s": "網址已標準化：%s → %s",
    "[%d/%d] Preparing download: %s": "[%d/%d] 準備下載：%s",
    "✓ Download successful": "✓ 下載成功",
    "! Only one video was downloaded, this URL has more (yt-dlp: %s)": (
        "! 只下載了 1 支影片，這個網址還有其他影片（yt-dlp：%s）"
    ),
    "! At most %d video(s) of a list are downloaded (yt-dlp: %s)": "! 清單最多只下載 %d 支影片（yt-dlp：%s）",
    "! Cannot delete %s (%s): delete it before downloading this video again, or it may come out damaged.": (
        "! 無法刪除 %s（%s）：再次下載這支影片前請先刪掉它，否則影片可能損壞。"
    ),
    "! Deleted the unfinished conversion %s; what it was made from is kept: %s": (
        "! 已刪除未完成的轉檔 %s；轉檔用的原始檔保留在：%s"
    ),
    "! %s cannot hold this kind of video: the file stays as it was downloaded, nothing is re-encoded.": (
        "! %s 裝不下這種影片格式：保留下載到的原始檔，沒有重新壓縮。"
    ),
    "✗ Cannot execute yt-dlp: %s": "✗ 無法執行 yt-dlp：%s",
    "✗ Download failed (attempt %d/%d): return code %d": "✗ 下載失敗（第 %d/%d 次嘗試）：返回碼 %d",
    "Hint: This error usually means you are not logged into %s.": "提示：此錯誤通常表示您尚未登入 %s。",
    "! Unrecoverable error detected, skipping retries: %s": "! 偵測到無法恢復的錯誤，略過重試：%s",
    "Waiting %d second(s) before retrying...": "等待 %d 秒後重試...",
    "! Reached the maximum number of attempts, giving up on download: %s": "! 已達最大嘗試次數，放棄下載：%s",
    "Queue is empty, nothing to do.": "佇列為空，無須執行任何操作。",
    "Cannot reset download_queue.txt: %s": "無法重置 download_queue.txt：%s",
    "Dependencies missing, download aborted.": "缺少必要相依套件，下載已中止。",
    "Cannot use the download folder %s: %s": "無法使用下載資料夾 %s：%s",
    "The next URLs would fail the same way; stopping. %d URL(s) stay in the list.": (
        "後面的網址也會遇到同樣的問題，已停止；%d 個網址保留在清單中。"
    ),
    "Processing [%d/%d]: %s": "正在處理 [%d/%d]：%s",
    "Task complete! Successfully downloaded %d / %d video(s).": "任務完成！成功下載 %d / %d 部影片。",
    "Some URLs failed to download. Check failed_urls.txt for details.": (
        "部分網址下載失敗，請查看 failed_urls.txt 了解詳情。"
    ),
    "Download interrupted by shutdown; %d URL(s) kept in .processing.list for resume.": (
        "下載因程式關閉而中斷；已保留 %d 個網址於 .processing.list 供下次續傳。"
    ),
    "Download cancelled; %d URL(s) stay in the list.": "下載已取消；%d 個網址保留在清單中。",
    "Download stopped by the user.": "使用者已停止下載。",
    "Stopped %d leftover yt-dlp process group(s) from an earlier run.": "已結束上次執行遺留的 %d 組 yt-dlp 行程。",
    "Unexpected fatal error in background thread.": "背景執行緒發生未預期的嚴重錯誤。",
    "Unexpected error while downloading %s": "下載 %s 時發生未預期的錯誤",
    "Cannot record the failed URL in failed_urls.txt (%s): %s": ("無法把失敗的網址記入 failed_urls.txt（%s）：%s"),
    "The network seems to be down (%d failure(s) in a row); stopping. %d URL(s) stay in the list.": (
        "網路似乎已中斷（連續 %d 次失敗），已停止；%d 個網址保留在清單中。"
    ),
    "Cannot update download_queue.txt: %s": "無法更新 download_queue.txt：%s",
    # cookies.py
    "Cannot inspect %s: %s": "無法檢查 %s：%s",
    "Detected browser logged into %s: %s (%s)": "偵測到已登入 %s 的瀏覽器：%s（%s）",
    "! No browser logged into %s was detected.": "! 未偵測到已登入 %s 的瀏覽器。",
    "Failed to read Firefox cookies: %s": "讀取 Firefox cookies 失敗：%s",
    "! Cannot write %s: %s": "! 無法寫入 %s：%s",
    "! Cannot copy %s for yt-dlp: %s": "! 無法為 yt-dlp 複製 %s：%s",
    "! %s: %d line(s) are not in the Netscape format and are left out, the first is line %d.": (
        "! %s：有 %d 行不是 Netscape 格式，已略過，第一個在第 %d 行。"
    ),
    "✓ Browser cookies available (%s), will be used automatically": "✓ 瀏覽器 cookies 可用（%s），將自動使用",
    "! Could not read any cookies from %s (Settings → Advanced): other sites are downloaded as a guest.": (
        "! 無法從 %s 讀到任何 cookies（設定 → 進階）：其他網站將以訪客身分下載。"
    ),
    "! yt-dlp did not get the %s login from %s, trying fallback...": (
        "! yt-dlp 取不到 %s 的登入（瀏覽器：%s），正在嘗試備用方案..."
    ),
    "! Cannot acquire cookies, will attempt download as guest (success rate is extremely low).": (
        "! 無法取得 cookies，將以訪客身分嘗試下載（成功率極低）。"
    ),
    "   It is recommended to log into %s in your browser and try again.": "   建議先在瀏覽器中登入 %s 後再試一次。",
    "Cookie extraction test failed for %s: %s": "%s 的 cookie 擷取測試失敗：%s",
    "! %s not found, will attempt download as guest.": "! 找不到 %s，將以訪客身分嘗試下載。",
    "! Cannot read %s: %s": "! 無法讀取 %s：%s",
    "! Cannot restrict %s to your user (mode 0600): %s": "! 無法將 %s 限制為僅本人可讀寫（權限 0600）：%s",
    "! %s is missing key login cookies: %s": "! %s 缺少關鍵登入 cookies：%s",
    "   %s restricts media access for guests. Most videos will fail to download.": (
        "   %s 限制訪客存取媒體，大多數影片將無法下載。"
    ),
    "   Please log into the site in your browser first; the downloader will automatically read the browser cookies.": (
        "   請先在瀏覽器中登入該網站，下載器會自動讀取瀏覽器 cookies。"
    ),
    "✓ %s authentication is valid (%s)": "✓ %s 驗證有效（%s）",
    # system.py
    "Another instance is running. Failed to acquire lock.": "另一個實例正在執行中，無法取得鎖定。",
    "Cannot use the lock file %s: %s": "無法使用鎖定檔 %s：%s",
    "Detected %d unfinished download task(s); restored to the queue.": "偵測到 %d 個未完成的下載任務，已還原到佇列。",
    "Updated .processing.list (%d item(s))": "已更新 .processing.list（%d 個項目）",
    "Renamed %s to %s.": "已把 %s 改名為 %s。",
    "Cannot rename %s to %s: %s": "無法把 %s 改名為 %s：%s",
    "%s is no longer used (this version uses %s). Move over what you still need, then delete it.": (
        "%s 已不再使用（此版本改用 %s）。請把還需要的內容移過去，再刪除它。"
    ),
}

LOG_ARG_TRANSLATIONS_ZH: dict[str, str] = {
    ".processing.list (crash-resume) + download_queue.txt": ".processing.list（異常中斷續傳）+ download_queue.txt",
    "Please log into x.com in your browser, then restart the downloader.": "請先在瀏覽器中登入 x.com，然後重新啟動下載器。",
    "larger than 64 KiB": "超過 64 KiB",
    "not a JSON object": "不是 JSON 物件",
    "off": "關閉",
    "default": "系統預設",
    "light": "淺色",
    "dark": "深色",
    "this site": "此網站",
    "Log into the site in your browser, then choose that browser under Settings → Advanced.": (
        "請先在瀏覽器中登入該網站，再到「設定 → 進階」選擇那個瀏覽器。"
    ),
}

# Log messages are written in English (the source language). To add a language, give it an entry here
# (plus TRANSLATIONS, LANGUAGE_OPTIONS and Config.SUPPORTED_LANGUAGES); tests/test_translations.py checks the coverage.
LOG_TRANSLATIONS: dict[str, dict[str, str]] = {"zh_TW": LOG_TRANSLATIONS_ZH}  # message template -> text
LOG_ARG_TRANSLATIONS: dict[str, dict[str, str]] = {"zh_TW": LOG_ARG_TRANSLATIONS_ZH}  # string argument -> text


def t(key: str, **kwargs) -> str:
    """Returns the localized UI string for *key* in the active Config.LANGUAGE."""
    lang_map = TRANSLATIONS.get(Config.LANGUAGE) or TRANSLATIONS["en"]
    template = lang_map.get(key) or TRANSLATIONS["en"].get(key, key)
    return template.format(**kwargs) if kwargs else template


def _percent_format(template: str, args) -> str | None:
    """template % args, or None when the arguments do not fit the template.

    Only the errors of the % operator itself are taken: TypeError (too few or too many arguments, a value the
    conversion cannot take), ValueError (an unknown conversion), KeyError (a missing %(name)s), OverflowError (a %c or
    %d out of range). Anything else comes from the __str__ of an argument, a bug of the code that logged it, and is
    not hidden here.
    """
    try:
        return template % args
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def format_log_entry(msg, args, exc_text: str | None) -> str:
    """Formats a log record's message and arguments in the active Config.LANGUAGE.

    A log line is always shown: a translation that does not fit the arguments is replaced by the English message,
    a message that does not fit its own arguments is shown as written.
    """
    raw_msg = str(msg)
    template = LOG_TRANSLATIONS.get(Config.LANGUAGE, {}).get(raw_msg, raw_msg)
    arg_map = LOG_ARG_TRANSLATIONS.get(Config.LANGUAGE, {})
    if isinstance(args, tuple):
        fmt_args = tuple(arg_map.get(a, a) if isinstance(a, str) else a for a in args)
    else:
        fmt_args = args

    text = template  # like logging, a record without arguments is not %-formatted
    if fmt_args:
        text = _percent_format(template, fmt_args)
        if text is None:  # the translation does not fit: the English message, arguments as logged
            text = _percent_format(raw_msg, args)
        if text is None:  # the call does not fit its own message
            text = raw_msg

    if exc_text:
        text = f"{text}\n{exc_text}" if text else exc_text
    return text
