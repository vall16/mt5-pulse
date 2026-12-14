"""Confronta i file backend locali con quelli sul server."""
import os, re, sys
import paramiko

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
doc = os.path.join(ROOT, "LANCIO_REMOTO.md")
pw = re.search(r"vibe` / `([^`]+)`", open(doc, encoding="utf-8").read()).group(1)

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("192.168.1.183", username="vibe", password=pw, timeout=20)

cmd = (
    "find /home/vibe/code/mt5-pulse/backend -type f "
    "! -path '*/venv/*' ! -path '*/__pycache__/*' "
    "! -name '*.pyc' ! -name '*.log' ! -name '.env' "
    "! -name 'fxscript.log' ! -name 'server_log.txt' ! -name 'auto_discover_log.txt' "
    "! -path '*/mt5_api/*' "
    "| sed 's|/home/vibe/code/mt5-pulse/backend/||'"
)
_, stdout, _ = c.exec_command(cmd)
remote_files = set(stdout.read().decode().strip().split("\n"))

local_files = set()
for r, d, files in os.walk(os.path.join(ROOT, "backend")):
    rel_dir = os.path.relpath(r, os.path.join(ROOT, "backend"))
    if "venv" in rel_dir.split(os.sep) or "__pycache__" in rel_dir.split(os.sep) or "mt5_api" in rel_dir.split(os.sep):
        continue
    for f in files:
        if f.endswith((".pyc", ".log")) or f in (".env", "fxscript.log", "server_log.txt", "auto_discover_log.txt"):
            continue
        local_files.add(os.path.normpath(os.path.join(rel_dir, f)) if rel_dir != "." else f)

# normalize remote to same format
remote_files = {f.replace("/", os.sep) for f in remote_files}

only_local = local_files - remote_files
only_remote = remote_files - local_files

print("=== SOLO LOCALE (non sul server) ===")
for f in sorted(only_local):
    print(f"  {f}")
if not only_local:
    print("  (nessuno)")

print("\n=== SOLO SERVER (non in locale) ===")
for f in sorted(only_remote):
    print(f"  {f}")
if not only_remote:
    print("  (nessuno)")

print(f"\nTotale: locale={len(local_files)}  server={len(remote_files)}  comuni={len(local_files & remote_files)}")

c.close()
