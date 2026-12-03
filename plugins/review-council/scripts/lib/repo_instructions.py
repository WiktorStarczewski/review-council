"""Shared repository instruction discovery, symlink safety and per-directory deduplication."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat


def instruction_directories(paths):
    directories = {Path('.')}
    for path in paths:
        parent = Path(path).parent
        directories.update(
            directory for directory in (*reversed(parent.parents), parent)
            if not directory.is_absolute() and '..' not in directory.parts)
    return sorted(directories, key=lambda directory: (len(directory.parts), directory.as_posix()))


def instruction_owner_and_rank(rel_path):
    if rel_path == '.claude/CLAUDE.md':
        return Path('.'), 'claude_dot', 2
    path = Path(rel_path)
    if path.name in ('AGENTS.override.md', 'AGENTS.md'):
        return path.parent, 'agents', 0
    return path.parent, 'claude', 1


def directory_instruction_slots(directory):
    slots = [((directory / 'AGENTS.override.md').as_posix(),
              (directory / 'AGENTS.md').as_posix())]
    claude = (directory / 'CLAUDE.md').as_posix()
    if claude != '.claude/CLAUDE.md':
        slots.append((claude,))
    if directory.as_posix() == '.':
        slots.append(('.claude/CLAUDE.md',))
    return slots


def allowed_instruction_paths(paths):
    allowed = set()
    for directory in instruction_directories(paths):
        for slot in directory_instruction_slots(directory):
            allowed.update(slot)
    return allowed


def selected_instruction_paths(paths, exists):
    selected = []
    for directory in instruction_directories(paths):
        for candidates in directory_instruction_slots(directory):
            for candidate in candidates:
                if exists(candidate):
                    selected.append(candidate)
                    break
    return selected


def has_worktree_symlinked_ancestor(root, rel_path):
    current = root
    for part in Path(rel_path).parts[:-1]:
        current = current / part
        if current.is_symlink():
            return True
    return False


def has_snapshot_symlinked_ancestor(entries, rel_path):
    prefix = ''
    for part in Path(rel_path).parts[:-1]:
        prefix = f'{prefix}/{part}' if prefix else part
        if entries.get(prefix, (None,))[0] == '120000':
            return True
    return False


def resolve_relative_symlink_target(current, target, check_dir, error_message):
    if not target or target.startswith('/') or target.endswith('/'):
        raise ValueError(error_message)
    raw_segments = target.split('/')
    if raw_segments[-1] == '.' or any(seg == '' for seg in raw_segments):
        raise ValueError(error_message)
    parts = list(PurePosixPath(current).parent.parts)
    segments = [seg for seg in raw_segments if seg != '.']
    for idx, seg in enumerate(segments):
        if seg == '..':
            if not parts:
                raise ValueError(error_message)
            parts.pop()
            continue
        parts.append(seg)
        # Validate every traversed directory before a trailing '..' can pop it away.
        if idx + 1 < len(segments):
            check_dir('/'.join(parts))
    if not parts:
        raise ValueError(error_message)
    return '/'.join(parts)


def decode_instruction_bytes(raw, error_message):
    if b'\0' in raw:
        raise ValueError(error_message)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ValueError(error_message) from error


def read_worktree_instruction(root, name, max_bytes=2_000_000,
                              ancestor_prefix='redirected repository instruction ancestor: ',
                              invalid_prefix='applicable instruction file is not safe regular text: ',
                              error_label=None):
    label = error_label or name
    ancestor_error = ancestor_prefix + label
    invalid_error = invalid_prefix + label

    def check_dir(rel):
        directory = root / rel
        if directory.is_symlink():
            raise ValueError(ancestor_error)
        if not directory.is_dir():
            raise ValueError(invalid_error)

    current = name
    seen = set()
    for _ in range(16):
        if has_worktree_symlinked_ancestor(root, current):
            raise ValueError(ancestor_error)
        path = root / current
        if not os.path.lexists(path):
            if current == name:
                return None
            raise ValueError(invalid_error)
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            seen.add(current)
            current = resolve_relative_symlink_target(
                current, os.readlink(path), check_dir, invalid_error)
            if current in seen:
                raise ValueError(invalid_error)
            continue
        if not stat.S_ISREG(mode) or path.stat().st_size > max_bytes:
            raise ValueError(invalid_error)
        return path.read_bytes()
    raise ValueError(invalid_error)


def collect_worktree_instructions(root, paths):
    for name in paths:
        relative = PurePosixPath(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('changed path escapes repository: ' + name)
    wanted = selected_instruction_paths(paths, lambda name: os.path.lexists(root / name))
    collected = []
    seen_by_owner = set()
    for name in wanted:
        label = str(root / name)
        invalid_error = 'repository instruction is not a regular file: ' + label
        raw = read_worktree_instruction(
            root, name,
            invalid_prefix='repository instruction is not a regular file: ',
            error_label=label)
        if raw is None:
            continue
        text = decode_instruction_bytes(raw, invalid_error)
        sha = hashlib.sha256(raw).hexdigest()
        owner, _, _ = instruction_owner_and_rank(name)
        owner_key = (owner.as_posix(), sha)
        if owner_key in seen_by_owner:
            continue
        seen_by_owner.add(owner_key)
        collected.append((name, text))
    return collected
