"""
updater.py — обновляет бота с GitHub.
Запуск вручную: update.bat (или python updater.py). Из Telegram: команда /update.
Твои файлы не трогаются: settings.env, jobs, output, сессия бота.

Скачивает обычный ZIP-архив репозитория (без GitHub API, у которого жёсткий лимит
запросов), сравнивает файлы и заменяет только изменившиеся.
"""
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
VERSION_FILE = BASE / "VERSION"
PROTECTED = {"settings.env", "VERSION", "jobs", "output", "music", "dictionary.txt", "profiles.txt", "prefs.json", "templates.json", "broll", "broll_cache", "bot_session.session",
             "bot_session.session-journal", "__pycache__"}


def env(name, default=""):
    return os.environ.get(name, default).strip()


def _load_settings():
    p = BASE / "settings.env"
    if p.exists():
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def repo():
    return env("UPDATE_REPO", "amre10btc/shorts-bot"), env("UPDATE_BRANCH", "main")


def local_version():
    if VERSION_FILE.exists():
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    rel = BASE / "release.json"
    if rel.exists():
        try:
            return json.loads(rel.read_text(encoding="utf-8")).get("version", "")
        except Exception:
            pass
    return ""


def download_zip():
    name, branch = repo()
    token = env("GITHUB_TOKEN")
    if token:  # приватный репозиторий
        urls = [f"https://api.github.com/repos/{name}/zipball/{branch}"]
        headers = {"Authorization": f"Bearer {token}"}
    else:
        urls = [f"https://codeload.github.com/{name}/zip/refs/heads/{branch}",
                f"https://github.com/{name}/archive/refs/heads/{branch}.zip"]
        headers = {}
    headers["User-Agent"] = "shorts-bot-updater"
    errors = []
    for attempt in range(3):
        for url in urls:
            try:
                r = requests.get(url, headers=headers, timeout=120, params={"t": int(time.time())})
                if r.status_code == 200 and r.content[:2] == b"PK":
                    return r.content
                errors.append(f"{url.split('/')[2]}: {r.status_code}")
            except Exception as ex:
                errors.append(f"{url.split('/')[2]}: {ex}")
        time.sleep(3)
    if any("404" in e for e in errors):
        raise RuntimeError(f"Репозиторий {name} не найден (или он приватный и не указан GITHUB_TOKEN).")
    raise RuntimeError("GitHub не отдал архив: " + "; ".join(errors[-4:]))


def update(force=False):
    """Возвращает (обновилось ли, текст для пользователя)."""
    _load_settings()
    data = download_zip()
    old_req = (BASE / "requirements.txt").read_text(encoding="utf-8") if (BASE / "requirements.txt").exists() else ""

    changed, release = [], {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            parts = info.filename.split("/", 1)  # первая папка — имя архива GitHub
            if len(parts) < 2 or not parts[1] or info.is_dir():
                continue
            rel = parts[1]
            if rel.split("/")[0] in PROTECTED:
                continue
            content = z.read(info)
            if rel == "release.json":
                try:
                    release = json.loads(content.decode("utf-8"))
                except Exception:
                    pass
            target = BASE / rel
            if target.exists() and target.read_bytes() == content and not force:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".new")
            tmp.write_bytes(content)
            os.replace(tmp, target)
            changed.append(rel)

    version = release.get("version", "")
    notes = release.get("notes", "")
    if version:
        VERSION_FILE.write_text(version, encoding="utf-8")
    if not changed:
        return False, f"Уже последняя версия ({version or local_version() or '—'})."

    new_req = (BASE / "requirements.txt").read_text(encoding="utf-8") if (BASE / "requirements.txt").exists() else ""
    if new_req != old_req:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(BASE / "requirements.txt")])

    files = ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else "")
    text = f"Обновлено до версии {version or '—'}."
    if notes:
        text += f"\nЧто нового: {notes}"
    return True, text + f"\nИзменённые файлы: {files}"


if __name__ == "__main__":
    try:
        ok, text = update(force="--force" in sys.argv)
        print(text)
        if ok:
            print("\nПерезапусти бота: закрой окно бота и снова открой start_bot.bat.")
    except Exception as ex:
        print("Ошибка обновления:", ex)
