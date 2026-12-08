"""Cloud entry point: Discord only; no Minecraft listener or Bun required."""
import os
import runpy
import subprocess
from pathlib import Path


def acquire_windows_instance(token: str):
    """Keep a per-bot mutex alive across Windows login sessions."""
    import ctypes
    from ctypes import wintypes
    from hashlib import sha256

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    mutex_name = 'Global\\DiscordGameBot-' + sha256(token.encode()).hexdigest()
    ctypes.set_last_error(0)
    handle = create_mutex(None, False, mutex_name)
    error = ctypes.get_last_error()

    if error == 183:  # ERROR_ALREADY_EXISTS
        if handle:
            close_handle(handle)
        return None
    if not handle:
        raise ctypes.WinError(error)
    return handle


ROOT = Path(__file__).resolve().parent
os.environ['CLOUD_MODE'] = '1'
import sys
sys.path.insert(0, str(ROOT / 'Discord-GameBot'))
os.chdir(ROOT / 'Discord-GameBot')
from dotenv import load_dotenv
load_dotenv(ROOT / 'Discord-GameBot' / '.env')
import asyncio
import logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s:%(name)s:%(message)s')
if os.name == 'nt':
    token = os.getenv('DISCORD_BOT_TOKEN')
    if not token:
        raise RuntimeError('DISCORD_BOT_TOKEN が設定されていません。.env を確認してください。')

    # Windows closes this handle when the process exits, including after a crash.
    instance_handle = acquire_windows_instance(token)
    if instance_handle is None:
        logging.getLogger('deployment').info('GameBot already running; skipping duplicate start')
        sys.exit(0)

from runtime_probe import install
probe = install()
try:
    revision = subprocess.run(
        ['git', 'rev-parse', '--short', 'HEAD'], cwd=ROOT, capture_output=True,
        text=True, check=True, timeout=3, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    ).stdout.strip()
except (OSError, subprocess.SubprocessError):
    revision = 'unavailable'
logging.getLogger('deployment').info('GameBot revision: %s', revision)
try:
    from player_backup import bootstrap
    asyncio.run(bootstrap())
    runpy.run_path(str(ROOT / 'Discord-GameBot' / 'bot.py'), run_name='__main__')
except BaseException as exc:
    logging.getLogger('runtime_probe').error('Cloud entry exited (boot=%s, error_type=%s)', probe.boot, type(exc).__name__)
    raise
else:
    logging.getLogger('runtime_probe').warning('Cloud entry returned normally (boot=%s)', probe.boot)
finally:
    probe.stop_event.set()
