#!/usr/bin/env python3
"""Copy ClaudeAsk conversations and the encrypted chat map into a tenant."""
import argparse
import base64
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil

from cryptography.fernet import Fernet

INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.digest()


def run(args):
    if not INSTANCE_RE.fullmatch(args.instance) or args.instance == "_state":
        raise ValueError("invalid instance name")
    if not re.fullmatch(r"[0-9]{5,15}", args.tenant_id):
        raise ValueError("invalid tenant id")
    account = pwd.getpwnam("t" + args.tenant_id)
    if args.execute and os.geteuid() != 0:
        raise PermissionError("--execute requires root")
    source_dir = Path(args.old_config_dir) / "projects" / "-tmp"
    target_dir = Path(account.pw_dir) / ".claude-bridge" / "projects" / "-tmp"
    old_sessions = Path(args.old_sessions_dir)
    target_sessions = Path(args.relay_root) / args.instance / "ask_result"
    map_name = f"ask_sessions_{args.instance}.enc"
    key_name = f".session_key_{args.instance}"
    key_source = old_sessions / key_name
    map_source = old_sessions / map_name
    if not key_source.is_file() or not map_source.is_file() or not target_sessions.is_dir():
        raise FileNotFoundError("session map/key or target ask_result missing")
    sessions = json.loads(Fernet(key_source.read_bytes().strip()).decrypt(
        base64.urlsafe_b64encode(map_source.read_bytes())))
    if not isinstance(sessions, dict) or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9-]+", v) for v in sessions.values()):
        raise ValueError("invalid decrypted session map")

    pairs = []
    if source_dir.is_dir():
        for item in source_dir.iterdir():
            if item.is_symlink():
                raise ValueError("symlink in source projects")
            if item.is_file() and item.suffix == ".jsonl":
                pairs.append((item, target_dir / item.name))
                companion = source_dir / item.stem
                if companion.is_dir():
                    for child in companion.rglob("*"):
                        if child.is_symlink():
                            raise ValueError("symlink in session companion")
                        if child.is_file():
                            pairs.append((child, target_dir / child.relative_to(source_dir)))
    source_ids = {src.stem for src, _ in pairs if src.parent == source_dir and src.suffix == ".jsonl"}
    # Claude Code removes old sessions on its own, so a mapped session without a file is normal: the worker
    # retries such a chat as a fresh conversation. Copy everything that exists and report the rest.
    stale = sorted(set(sessions.values()) - source_ids)
    pairs.extend(((map_source, target_sessions / map_name), (key_source, target_sessions / key_name)))
    old_persona_dir = getattr(args, "old_persona_dir", None)
    target_personas = Path(args.relay_root) / args.instance / "personas"
    persona_sources = []
    if old_persona_dir:
        if not target_personas.is_dir() or target_personas.is_symlink():
            raise FileNotFoundError("target personas directory missing or linked")
        old_personas = Path(old_persona_dir)
        if old_personas.is_symlink() or (old_personas / ".lang").is_symlink() or (target_personas / ".lang").is_symlink():
            raise ValueError("linked persona directory")
        persona_sources = [(old_personas / f"{args.instance}.md", target_personas / f"{args.instance}.md")]
        persona_sources += [(src, target_personas / ".lang" / src.name)
                            for src in sorted((old_personas / ".lang").glob(f"{args.instance}.*"))]
        for src, dst in persona_sources:
            if src.is_symlink():
                raise ValueError("symlink in source personas")
            if src.is_file():
                pairs.append((src, dst))
    collisions = [str(dst) for _, dst in pairs if dst.exists()]
    if collisions:
        print("Existing targets: " + ", ".join(collisions))
    if collisions and not args.force:
        raise FileExistsError(f"{len(collisions)} target file(s) exist; use --force")
    total = sum(src.stat().st_size for src, _ in pairs)
    print(f"{'EXECUTE' if args.execute else 'DRY RUN'}: {len(source_ids)} conversations, {len(pairs)} files, {total} bytes")
    print("Skipped files: none")
    print(f"Stale mapped sessions without a source file (the worker starts them fresh): {len(stale)}")
    if not args.execute:
        return
    relay_gid = grp.getgrnam("telegram-relay").gr_gid
    if any(dst.parent == target_personas / ".lang" for _, dst in pairs):
        lang_dir = target_personas / ".lang"
        if lang_dir.exists():
            os.chown(lang_dir, account.pw_uid, relay_gid)
            os.chmod(lang_dir, 0o2770)
    for src, dst in pairs:
        if dst.parent != target_sessions:
            current = dst.parent
            absent = []
            while not current.exists():
                absent.append(current)
                current = current.parent
            for directory in reversed(absent):
                persona_lang = directory == target_personas / ".lang"
                directory.mkdir(mode=0o2770 if persona_lang else 0o700)
                os.chown(directory, account.pw_uid, relay_gid if persona_lang else account.pw_gid)
                if persona_lang:
                    os.chmod(directory, 0o2770)
        if dst.is_symlink():
            raise ValueError("symlink at target")
        shutil.copyfile(src, dst)
        if src.stat().st_size != dst.stat().st_size or digest(src) != digest(dst):
            raise IOError(f"copy verification failed: {dst}")
        shared = dst.parent == target_sessions or dst.parent == target_personas or dst.parent == target_personas / ".lang"
        os.chown(dst, account.pw_uid, relay_gid if shared else account.pw_gid)
        os.chmod(dst, 0o660 if shared else 0o600)
    new_ids = {p.stem for p in target_dir.glob("*.jsonl")}
    if not (set(sessions.values()) - set(stale)) <= new_ids:
        raise ValueError("mapped session missing from target")
    print("Verified copied size, SHA-256 and mapped session files")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--old-config-dir", required=True)
    parser.add_argument("--old-sessions-dir", required=True)
    parser.add_argument("--relay-root", required=True)
    parser.add_argument("--old-persona-dir", help="copy this instance's editable persona and language record")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        run(args)
    except Exception as exc:
        parser.exit(1, f"Migration failed: {exc}\n")


if __name__ == "__main__":
    main()
