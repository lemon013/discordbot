"""Safely keep a Git checkout's Discord GameBot process current.

This supervisor deliberately updates only when tracked source files are clean,
using ``git pull --ff-only``. It never resets, stashes, or overwrites local work.
The Minecraft Bridge remains owned by main.py and is not restarted for a
GameBot-only source update.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
GAMEBOT_DIR = ROOT / 'Discord-GameBot'
REMOTE = os.getenv('AUTO_UPDATE_REMOTE', 'origin')
BRANCH = os.getenv('AUTO_UPDATE_BRANCH', 'main')
INTERVAL = max(60, int(os.getenv('AUTO_UPDATE_INTERVAL_SECONDS', '300')))


def say(message: str) -> None:
    print(f'[AUTO-UPDATE] {message}', flush=True)


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(['git', *args], cwd=ROOT, text=True, encoding='utf-8',
                          errors='replace', capture_output=True, check=False, timeout=30)


def git_checkout_ready() -> bool:
    return run_git('rev-parse', '--is-inside-work-tree').returncode == 0


def working_tree_clean() -> bool:
    # Runtime caches and package-manager lock files may be created locally.
    # They are untracked and cannot be overwritten by a fast-forward pull; Git
    # still rejects the pull safely if a future revision would collide with one.
    result = run_git('status', '--porcelain', '--untracked-files=no')
    return result.returncode == 0 and not result.stdout.strip()


def update_available() -> bool:
    """Fetch and return whether the remote branch can fast-forward HEAD."""
    fetched = run_git('fetch', '--quiet', REMOTE, BRANCH)
    if fetched.returncode:
        say('GitHubの更新確認に失敗しました。現在のBotを継続します。')
        return False
    remote_ref = f'{REMOTE}/{BRANCH}'
    head = run_git('rev-parse', 'HEAD')
    remote = run_git('rev-parse', remote_ref)
    if head.returncode or remote.returncode or head.stdout.strip() == remote.stdout.strip():
        return False
    # Do not replace a local branch which has its own commits.
    ancestor = run_git('merge-base', '--is-ancestor', 'HEAD', remote_ref)
    if ancestor.returncode:
        say('ローカルの履歴がGitHubと分岐しているため、自動更新を見送りました。')
        return False
    return True


def apply_update() -> bool:
    if not working_tree_clean():
        say('未コミットのローカル変更があるため、自動更新を見送りました。')
        return False
    pulled = run_git('pull', '--ff-only', REMOTE, BRANCH)
    if pulled.returncode:
        say('安全な自動更新に失敗しました。現在のBotを継続します。')
        return False
    say('GitHubの更新を適用しました。ライブラリを確認します。')
    requirements = GAMEBOT_DIR / 'requirements.txt'
    installed = subprocess.run([sys.executable, '-m', 'pip', 'install', '-r', str(requirements)],
                               cwd=GAMEBOT_DIR, check=False)
    if installed.returncode:
        say('ライブラリ更新に失敗したため、Botを再起動しません。')
        return False
    return True


def start_bot() -> subprocess.Popen[str]:
    creationflags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) if os.name == 'nt' else 0
    return subprocess.Popen([sys.executable, '-u', 'bot.py'], cwd=GAMEBOT_DIR,
                            stdin=subprocess.DEVNULL, creationflags=creationflags)


def stop_bot(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == 'nt':
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait(timeout=5)


def main() -> int:
    if not git_checkout_ready():
        say('このフォルダはGitHubのGit作業コピーではないため、自動更新を無効にして起動します。')
    elif update_available():
        apply_update()
    process = start_bot()
    next_check = time.monotonic() + INTERVAL
    try:
        while process.poll() is None:
            time.sleep(1)
            if not git_checkout_ready() or time.monotonic() < next_check:
                continue
            next_check = time.monotonic() + INTERVAL
            if not update_available() or not working_tree_clean():
                continue
            say('更新を検出しました。GameBotだけを再起動します。')
            stop_bot(process)
            if apply_update():
                process = start_bot()
            else:
                # Keep the previous source running when a safe update was impossible.
                process = start_bot()
    except KeyboardInterrupt:
        say('終了要求を受け取りました。')
        stop_bot(process)
        return 0
    return process.returncode or 0


if __name__ == '__main__':
    raise SystemExit(main())


