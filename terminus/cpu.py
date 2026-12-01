import os
from pathlib import Path

CGROUP_ROOT = Path('/sys/fs/cgroup')
CPUS_ROOT = Path('/sys/devices/system/cpu')


def cgroup_cpu_quota(root: Path = CGROUP_ROOT) -> int | None:
    try:
        quota, period = (root / 'cpu.max').read_text().split()[:2]
        if quota != 'max':
            return max(1, int(quota) // int(period))
        return None
    except (OSError, ValueError):
        pass
    try:
        quota = int((root / 'cpu' / 'cpu.cfs_quota_us').read_text())
        period = int((root / 'cpu' / 'cpu.cfs_period_us').read_text())
        if quota > 0 and period > 0:
            return max(1, quota // period)
    except (OSError, ValueError):
        pass
    return None


def affinity_cpus() -> int | None:
    if not hasattr(os, 'sched_getaffinity'):
        return None
    allowed = len(os.sched_getaffinity(0))
    return allowed if allowed < (os.cpu_count() or allowed) else None


def allowed_cpu_ids() -> set[int] | None:
    return set(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None


def physical_cores(cpus_root: Path = CPUS_ROOT, allowed: set[int] | None = None) -> int | None:
    cores = set()
    try:
        for cpu in cpus_root.glob('cpu[0-9]*'):
            if allowed is not None and int(cpu.name[3:]) not in allowed:
                continue
            for name in ('core_cpus_list', 'thread_siblings_list'):
                path = cpu / 'topology' / name
                if path.is_file():
                    cores.add(path.read_text().strip())
                    break
    except (OSError, ValueError):
        return None
    return len(cores) or None


def thread_limit(root: Path = CGROUP_ROOT, cpus_root: Path = CPUS_ROOT, allowed: set[int] | None = None) -> int | None:
    limits = [n for n in (cgroup_cpu_quota(root), affinity_cpus()) if n]
    if not limits:
        return None
    cores = physical_cores(cpus_root, allowed if allowed is not None else allowed_cpu_ids())
    return min(limits + [cores]) if cores else min(limits)
