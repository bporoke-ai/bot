"""Linux container memory limits (no third-party dependencies)."""
from pathlib import Path
import os

MIB = 1024 * 1024


def _read_number(path):
    try:
        value = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return value if 0 <= value < 2**60 else None


def memory_budget(proc=Path('/proc/self'), root=Path('/')):
    """Return (usage, limit) for the visible cgroup with least headroom."""
    try:
        groups = [line.split(':', 2) for line in (proc / 'cgroup').read_text().splitlines()]
        mounts = (proc / 'mountinfo').read_text().splitlines()
    except OSError:
        return None
    candidates = []
    for line in mounts:
        left, sep, right = line.partition(' - ')
        fields, fs = left.split(), right.split()
        if not sep or len(fields) < 5 or len(fs) < 3:
            continue
        if fs[0] == 'cgroup2':
            group = next((p for _, c, p in groups if not c), None)
            usage_name, limit_name = 'memory.current', 'memory.max'
        elif fs[0] == 'cgroup' and 'memory' in fs[2].split(','):
            group = next((p for _, c, p in groups if 'memory' in c.split(',')), None)
            usage_name, limit_name = 'memory.usage_in_bytes', 'memory.limit_in_bytes'
        else:
            continue
        if group is None:
            continue
        mount = root / fields[4].lstrip('/')
        mount_root = fields[3].rstrip('/')
        if group == mount_root or group.startswith(mount_root + '/'):
            current = mount / group[len(mount_root):].lstrip('/')
        elif group == '/':
            current = mount  # cgroup namespace exposes its root as /
        else:
            continue
        while True:
            used, limit = _read_number(current / usage_name), _read_number(current / limit_name)
            if used is not None and limit is not None and limit > 0:
                candidates.append((used, limit))
            if current == mount:
                break
            current = current.parent
    if candidates:
        return min(candidates, key=lambda pair: pair[1] - pair[0])

    # Fallback for hosts without a visible cgroup memory controller. An explicit
    # limit is preferred because host MemAvailable may include memory outside a container.
    try:
        configured_mib = int(os.environ.get("BOT_MEMORY_LIMIT_MIB", "0"))
    except ValueError:
        configured_mib = 0
    if configured_mib > 0:
        limit = configured_mib * MIB
        try:
            available = None
            for line in (root / "proc" / "meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                    break
            if available is not None:
                return max(0, limit - min(limit, available)), limit
        except (OSError, ValueError, IndexError):
            pass
    return None


def launch_headroom(budget, rss_kib):
    """Conservative estimate, not a guarantee of peak memory usage."""
    used, limit = budget
    reserve = max(64 * MIB, limit // 5)
    per_client = max(48 * MIB, max(rss_kib, default=0) * 1024 * 5 // 4)
    return reserve, per_client, max(0, (limit - used - reserve) // per_client)
