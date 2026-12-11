"""
updater.py — обновляет бота с GitHub.
Запуск вручную: update.bat (или python updater.py). Из Telegram: команда /update.
Твои файлы не трогаются: settings.env, jobs, output, сессия бота.
"""
import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
VERSION_FILE = BASE / "VERSION"
PROTECTED = {"settings.env", "VERSION", "jobs", "output", "bot_session.session",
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


def _headers():
    h = {"Accept": "application/vnd.github+json", "User-Agent": "shorts-bot-updater"}
    token = env("GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def repo():
    return env("UPDATE_REPO", "amre10btc/shorts-bot"), env("UPDATE_BRANCH", "main")


def local_version():
    return VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.exists() else ""


def latest():
    name, branch = repo()
    r = requests.get(f"https://api.github.com/repos/{name}/commits/{branch}", headers=_headers(), timeout=30)
    if r.status_code == 404:
        raise RuntimeError(f"Репозиторий {name} не найден (или он приватный и не указан GITHUB_TOKEN).")
    r.raise_for_status()
    d = r.json()
    return d["sha"], d["commit"]["message"].strip(), d["commit"]["committer"]["date"]


def update(force=False):
    """Возвращает (обновилось ли, текст для пользователя)."""
    _load_settings()
    sha, msg, date = latest()
    if sha == local_version() and not force:
        return False, f"Уже последняя версия ({sha[:7]}).\nПоследнее изменение: {msg}"

    name, branch = repo()
    r = requests.get(f"https://api.github.com/repos/{name}/zipball/{sha}", headers=_headers(), timeout=120)
    r.raise_for_status()
    old_req = (BASE / "requirements.txt").read_text(encoding="utf-8") if (BASE / "requirements.txt").exists() else ""

    changed = []
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for info in z.infolist():
            parts = info.filename.split("/", 1)  # первая папка — имя архива GitHub
            if len(parts) < 2 or not parts[1] or info.is_dir():
                continue
            rel = parts[1]
            if rel.split("/")[0] in PROTECTED:
                continue
            target = BASE / rel
            data = z.read(info)
            if target.exists() and target.read_bytes() == data:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".new")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            changed.append(rel)

    new_req = (BASE / "requirements.txt").read_text(encoding="utf-8") if (BASE / "requirements.txt").exists() else ""
    if new_req != old_req:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(BASE / "requirements.txt")])

    VERSION_FILE.write_text(sha, encoding="utf-8")
    files = ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else "") if changed else "нет"
    return True, f"Обновлено до версии {sha[:7]} от {date[:10]}.\nЧто нового: {msg}\nИзменённые файлы: {files}"


if __name__ == "__main__":
    try:
        ok, text = update(force="--force" in sys.argv)
        print(text)
        if ok:
            print("\nПерезапусти бота: закрой окно бота и снова открой start_bot.bat.")
    except Exception as ex:
        print("Ошибка обновления:", ex)
