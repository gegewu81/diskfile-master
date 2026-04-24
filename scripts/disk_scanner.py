#!/usr/bin/env python3
"""
硬盘扫描器 v1.0
用途：逐盘扫描USB外接硬盘，生成目录清单和文件大小统计报告
运行环境：树莓派4B / Linux
用法：插上盘后运行 python3 disk_scanner.py
"""

import os
import sys
import json
import hashlib
import subprocess
from datetime import datetime
from pathlib import Path
from collections import defaultdict

# ========== 配置 ==========
REPORT_DIR = Path.home() / "disk_reports"  # 报告保存目录
MAX_DEPTH = 3              # 目录树最大深度
TOP_N = 20                 # 每层显示的最大子项数
MIN_FILE_SIZE_MB = 1       # 小于此大小的文件不单独列出（MB）
LARGE_FILE_THRESHOLD_GB = 1  # 大于此大小的文件标红警告（GB）
HASH_SAMPLE_SIZE = 1024 * 64  # 去重采样：只读前64KB算hash（加速）
DO_HASH = False            # 是否计算文件hash用于去重（慢，首次建议关）

# 排除的目录名（不扫描）
SKIP_DIRS = {
    '$RECYCLE.BIN', 'System Volume Information', '.Trashes',
    '.fseventsd', '.Spotlight-V100', 'lost+found'
}

# 文件扩展名分类
EXT_CATEGORIES = {
    '照片': {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.tif', '.raw', '.cr2', '.nef', '.heic', '.webp'},
    '视频': {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.rmvb', '.ts', '.m4v', '.3gp'},
    '音乐': {'.mp3', '.flac', '.wav', '.aac', '.ogg', '.wma', '.m4a', '.ape'},
    '文档': {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.md', '.csv', '.rtf'},
    '压缩包': {'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz'},
    '程序': {'.exe', '.msi', '.dmg', '.deb', '.rpm', '.apk'},
    '代码': {'.py', '.js', '.ts', '.java', '.c', '.cpp', '.h', '.go', '.rs', '.sh', '.html', '.css'},
    '镜像': {'.iso', '.img', '.gho', '.vhd', '.vmdk'},
    '数据库': {'.db', '.sqlite', '.sql', '.mdb'},
}


def human_size(size_bytes):
    """字节数转可读格式"""
    if size_bytes < 0:
        return "0 B"
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    i = 0
    size = float(size_bytes)
    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1
    return f"{size:.1f} {units[i]}"


def get_disk_info(mount_point):
    """获取磁盘挂载信息"""
    try:
        stat = os.statvfs(mount_point)
        total = stat.f_blocks * stat.f_frsize
        free = stat.f_bavail * stat.f_frsize
        used = total - free
        return {
            'total': total,
            'used': used,
            'free': free,
            'usage_pct': (used / total * 100) if total > 0 else 0
        }
    except Exception:
        return None


def get_disk_serial(device):
    """尝试获取磁盘序列号和型号"""
    info = {'model': 'unknown', 'serial': 'unknown', 'size': 'unknown'}
    try:
        # 用lsblk获取信息
        result = subprocess.run(
            ['lsblk', '-ndo', 'MODEL,SERIAL,SIZE', device],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            parts = result.stdout.strip().split()
            if len(parts) >= 1:
                info['model'] = parts[0] if parts[0] != '' else 'unknown'
            if len(parts) >= 2:
                info['serial'] = parts[1]
            if len(parts) >= 3:
                info['size'] = parts[2]
    except Exception:
        pass
    return info


def scan_directory(path, depth=0, stats=None):
    """
    递归扫描目录，返回目录树和统计信息
    stats: 累计统计字典
    """
    if stats is None:
        stats = {
            'total_files': 0,
            'total_dirs': 0,
            'total_size': 0,
            'categories': defaultdict(lambda: {'count': 0, 'size': 0}),
            'large_files': [],       # (path, size)
            'dup_candidates': [],    # (hash, path, size) - 需DO_HASH=True
            'extensions': defaultdict(lambda: {'count': 0, 'size': 0}),
            'year_dist': defaultdict(lambda: {'count': 0, 'size': 0}),
        }

    if depth > MAX_DEPTH:
        return "..."

    try:
        entries = list(Path(path).iterdir())
    except PermissionError:
        return "[无权限]"
    except FileNotFoundError:
        return "[已消失]"

    dirs = sorted([e for e in entries if e.is_dir() and e.name not in SKIP_DIRS],
                  key=lambda e: e.name.lower())
    files = sorted([e for e in entries if e.is_file()], key=lambda e: e.name.lower())

    # 限制显示数量
    dirs_display = dirs[:TOP_N]
    files_display = [f for f in files if f.stat().st_size >= MIN_FILE_SIZE_MB * 1024 * 1024][:TOP_N]

    tree_lines = []
    for d in dirs_display:
        try:
            d_size = get_dir_size(d)
            d_file_count = count_files(d)
            stats['total_dirs'] += 1
            marker = ""
            if d_size > LARGE_FILE_THRESHOLD_GB * 1024**3:
                marker = " [大目录!]"
            tree_lines.append(f"{'  ' * depth}├── {d.name}/ ({human_size(d_size)}, {d_file_count}文件){marker}")
            subtree = scan_directory(d, depth + 1, stats)
            if isinstance(subtree, str):
                tree_lines.append(f"{'  ' * (depth+1)}{subtree}")
        except (PermissionError, FileNotFoundError):
            tree_lines.append(f"{'  ' * depth}├── {d.name}/ [无权限]")

    if len(dirs) > TOP_N:
        tree_lines.append(f"{'  ' * depth}├── ... 还有{len(dirs) - TOP_N}个子目录")

    for f in files_display:
        try:
            f_size = f.stat().st_size
            f_mtime = datetime.fromtimestamp(f.stat().st_mtime)
            stats['total_files'] += 1
            stats['total_size'] += f_size

            # 分类统计
            ext = f.suffix.lower()
            categorized = False
            for cat, exts in EXT_CATEGORIES.items():
                if ext in exts:
                    stats['categories'][cat]['count'] += 1
                    stats['categories'][cat]['size'] += f_size
                    categorized = True
                    break
            if not categorized:
                stats['categories']['其他']['count'] += 1
                stats['categories']['其他']['size'] += f_size

            # 扩展名统计
            stats['extensions'][ext]['count'] += 1
            stats['extensions'][ext]['size'] += f_size

            # 年份分布
            year = str(f_mtime.year)
            stats['year_dist'][year]['count'] += 1
            stats['year_dist'][year]['size'] += f_size

            # 大文件警告
            if f_size > LARGE_FILE_THRESHOLD_GB * 1024**3:
                stats['large_files'].append((str(f.relative_to(path)), f_size))

            marker = ""
            if f_size > LARGE_FILE_THRESHOLD_GB * 1024**3:
                marker = " [>1GB]"

            tree_lines.append(
                f"{'  ' * depth}├── {f.name} ({human_size(f_size)}, {f_mtime.strftime('%Y-%m-%d')}){marker}"
            )

            # 去重采样hash（可选，较慢）
            if DO_HASH and f_size > 0:
                try:
                    h = hashlib.md5()
                    with open(f, 'rb') as fh:
                        h.update(fh.read(HASH_SAMPLE_SIZE))
                    h.update(str(f_size).encode())  # 加上文件大小区分
                    stats['dup_candidates'].append((h.hexdigest(), str(f), f_size))
                except Exception:
                    pass

        except (PermissionError, FileNotFoundError, OSError):
            pass

    # 未显示的小文件统计数量
    small_files = [f for f in files if f.stat().st_size < MIN_FILE_SIZE_MB * 1024 * 1024]
    hidden_files = files[len(files_display):] if len(files) > TOP_N else []
    extra_count = len(small_files)
    if extra_count > 0:
        extra_size = sum(f.stat().st_size for f in small_files
                        if f.is_file() and not f.name.startswith('.'))
        tree_lines.append(f"{'  ' * depth}└── [{extra_count}个小文件(<{MIN_FILE_SIZE_MB}MB), 合计{human_size(extra_size)}]")

    return tree_lines


def get_dir_size(path):
    """快速获取目录大小（用du命令，比纯Python快）"""
    try:
        result = subprocess.run(
            ['du', '-sb', str(path)],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode == 0:
            return int(result.stdout.split()[0])
    except Exception:
        pass
    # fallback: 慢速Python遍历
    total = 0
    try:
        for entry in os.scandir(path):
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
            elif entry.is_dir(follow_symlinks=False):
                total += get_dir_size(entry.path)
    except (PermissionError, FileNotFoundError):
        pass
    return total


def count_files(path):
    """统计目录下文件总数"""
    count = 0
    try:
        for entry in os.scandir(path):
            if entry.is_file():
                count += 1
            elif entry.is_dir() and entry.name not in SKIP_DIRS:
                count += count_files(entry.path)
    except (PermissionError, FileNotFoundError):
        pass
    return count


def find_usb_disks():
    """自动发现USB外接磁盘"""
    usb_disks = []
    try:
        # 用lsblk找可移动设备
        result = subprocess.run(
            ['lsblk', '-Jdo', 'NAME,SIZE,MOUNTPOINT,MODEL,SERIAL,ROTA'],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            for dev in data.get('blockdevices', []):
                name = dev.get('name', '')
                mountpoint = dev.get('mountpoint')
                # 只关注有挂载点的设备
                if mountpoint and name:
                    usb_disks.append({
                        'device': f'/dev/{name}',
                        'mount': mountpoint,
                        'size': dev.get('size', '?'),
                        'model': dev.get('model', 'unknown'),
                        'serial': dev.get('serial', 'unknown'),
                    })
                # 检查子分区
                for child in dev.get('children', []):
                    mp = child.get('mountpoint')
                    if mp:
                        usb_disks.append({
                            'device': f'/dev/{child.get("name", name)}',
                            'mount': mp,
                            'size': child.get('size', dev.get('size', '?')),
                            'model': dev.get('model', 'unknown'),
                            'serial': dev.get('serial', 'unknown'),
                        })
    except Exception as e:
        print(f"检测磁盘时出错: {e}")

    return usb_disks


def generate_report(disk_info, tree_lines, stats, mount_point):
    """生成Markdown格式报告"""
    now = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    disk_space = get_disk_info(mount_point) or {}

    # 报告文件名用型号+时间
    model = disk_info.get('model', 'unknown').replace(' ', '_')
    report_file = REPORT_DIR / f"scan_{model}_{now}.md"

    lines = []
    lines.append(f"# 硬盘扫描报告")
    lines.append(f"")
    lines.append(f"- 扫描时间: {now}")
    lines.append(f"- 设备: {disk_info.get('device', '?')}")
    lines.append(f"- 型号: {disk_info.get('model', 'unknown')}")
    lines.append(f"- 序列号: {disk_info.get('serial', 'unknown')}")
    lines.append(f"- 标称容量: {disk_info.get('size', '?')}")
    lines.append(f"- 挂载点: {mount_point}")
    lines.append(f"")

    # 空间概览
    if disk_space:
        lines.append(f"## 空间概览")
        lines.append(f"")
        lines.append(f"| 项目 | 大小 |")
        lines.append(f"|---|---|")
        lines.append(f"| 总容量 | {human_size(disk_space['total'])} |")
        lines.append(f"| 已使用 | {human_size(disk_space['used'])} ({disk_space['usage_pct']:.1f}%) |")
        lines.append(f"| 可用 | {human_size(disk_space['free'])} |")
        lines.append(f"")

    # 扫描统计
    lines.append(f"## 扫描统计")
    lines.append(f"")
    lines.append(f"- 文件总数: {stats['total_files']}")
    lines.append(f"- 目录总数: {stats['total_dirs']}")
    lines.append(f"- 扫描到文件总大小: {human_size(stats['total_size'])}")
    lines.append(f"")

    # 分类统计
    lines.append(f"## 文件分类统计")
    lines.append(f"")
    lines.append(f"| 类别 | 文件数 | 大小 | 占比 |")
    lines.append(f"|---|---|---|---|")
    total_size = stats['total_size'] if stats['total_size'] > 0 else 1
    for cat in ['照片', '视频', '音乐', '文档', '压缩包', '程序', '代码', '镜像', '数据库', '其他']:
        c = stats['categories'].get(cat, {'count': 0, 'size': 0})
        if c['count'] > 0:
            pct = c['size'] / total_size * 100
            lines.append(f"| {cat} | {c['count']} | {human_size(c['size'])} | {pct:.1f}% |")
    lines.append(f"")

    # 年份分布
    if stats['year_dist']:
        lines.append(f"## 年份分布")
        lines.append(f"")
        lines.append(f"| 年份 | 文件数 | 大小 |")
        lines.append(f"|---|---|---|")
        for year in sorted(stats['year_dist'].keys()):
            y = stats['year_dist'][year]
            lines.append(f"| {year} | {y['count']} | {human_size(y['size'])} |")
        lines.append(f"")

    # 大文件TOP10
    if stats['large_files']:
        lines.append(f"## 大文件 (>1GB)")
        lines.append(f"")
        stats['large_files'].sort(key=lambda x: x[1], reverse=True)
        for path, size in stats['large_files'][:10]:
            lines.append(f"- {path} — {human_size(size)}")
        lines.append(f"")

    # 扩展名TOP15
    lines.append(f"## 扩展名TOP15")
    lines.append(f"")
    lines.append(f"| 扩展名 | 文件数 | 大小 |")
    lines.append(f"|---|---|---|")
    ext_sorted = sorted(stats['extensions'].items(), key=lambda x: x[1]['size'], reverse=True)
    for ext, info in ext_sorted[:15]:
        lines.append(f"| {ext or '(无扩展名)'} | {info['count']} | {human_size(info['size'])} |")
    lines.append(f"")

    # 目录树
    lines.append(f"## 目录树")
    lines.append(f"")
    lines.append(f"```")
    if isinstance(tree_lines, list):
        for line in tree_lines:
            lines.append(line)
    else:
        lines.append(str(tree_lines))
    lines.append(f"```")
    lines.append(f"")

    # 去重提示
    if DO_HASH and stats['dup_candidates']:
        hash_groups = defaultdict(list)
        for h, p, s in stats['dup_candidates']:
            hash_groups[h].append((p, s))
        dups = {h: items for h, items in hash_groups.items() if len(items) > 1}
        if dups:
            lines.append(f"## 疑似重复文件")
            lines.append(f"")
            dup_size = 0
            for h, items in dups.items():
                lines.append(f"### Hash: {h}")
                for p, s in items:
                    lines.append(f"- {p} ({human_size(s)})")
                dup_size += items[0][1]
            lines.append(f"")
            lines.append(f"疑似重复占用: {human_size(dup_size)}")
            lines.append(f"")

    # 写入报告
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_file.write_text('\n'.join(lines), encoding='utf-8')
    print(f"\n报告已保存: {report_file}")
    return report_file


def main():
    print("=" * 50)
    print("  硬盘扫描器 v1.0")
    print("=" * 50)

    # 自动发现USB磁盘
    disks = find_usb_disks()

    # 过滤掉根文件系统（SD卡）
    disks = [d for d in disks if d['mount'] != '/']

    if not disks:
        print("\n未检测到USB外接磁盘。请插入硬盘后重试。")
        print("如果盘已插入但未挂载，可尝试:")
        print("  sudo mkdir -p /mnt/usb1")
        print("  sudo mount /dev/sda1 /mnt/usb1")
        sys.exit(1)

    print(f"\n检测到 {len(disks)} 个外接磁盘:\n")
    for i, d in enumerate(disks):
        print(f"  [{i+1}] {d['device']} — {d['model']} ({d['size']})")
        print(f"      挂载点: {d['mount']}")
        print()

    # 选择要扫描的盘
    if len(disks) == 1:
        choice = 0
    else:
        try:
            choice = int(input("选择要扫描的盘编号: ")) - 1
            if choice < 0 or choice >= len(disks):
                print("无效选择")
                sys.exit(1)
        except (ValueError, EOFError):
            # 非交互模式下扫描全部
            choice = None

    disks_to_scan = [disks[choice]] if choice is not None else disks

    for disk in disks_to_scan:
        mount = disk['mount']
        print(f"\n{'='*50}")
        print(f"正在扫描: {disk['model']} ({disk['size']}) @ {mount}")
        print(f"{'='*50}")
        print("(大目录可能需要几分钟，请耐心等待...)\n")

        stats = {
            'total_files': 0,
            'total_dirs': 0,
            'total_size': 0,
            'categories': defaultdict(lambda: {'count': 0, 'size': 0}),
            'large_files': [],
            'dup_candidates': [],
            'extensions': defaultdict(lambda: {'count': 0, 'size': 0}),
            'year_dist': defaultdict(lambda: {'count': 0, 'size': 0}),
        }

        tree_lines = scan_directory(mount, depth=0, stats=stats)

        # 生成报告
        generate_report(disk, tree_lines, stats, mount)

    print(f"\n{'='*50}")
    print("全部扫描完成！")
    print(f"报告目录: {REPORT_DIR}")
    print(f"可用 cat 或 less 查看报告内容")
    print(f"{'='*50}")


if __name__ == '__main__':
    main()
