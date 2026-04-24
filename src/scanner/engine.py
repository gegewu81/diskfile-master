"""
diskfile-master 扫描引擎
逐盘扫描USB外接磁盘，文件信息存入SQLite
"""
from __future__ import annotations
import os
import subprocess
import json
from datetime import datetime
from pathlib import Path
from typing import Optional
from dataclasses import asdict

from ..models import (
    DiskInfo, FileEntry, FileCategory, ScanReport,
    classify_file, DiskInterface, DiskFormFactor,
    EXT_CATEGORY_MAP,
)
from ..db import DiskFileDB

# 扫描时排除的目录
SKIP_DIRS = {
    '$RECYCLE.BIN', 'System Volume Information', '.Trashes',
    '.fseventsd', '.Spotlight-V100', 'lost+found',
    '.git', '.svn', '.hg', 'node_modules', '__pycache__',
}


def find_usb_disks() -> list[DiskInfo]:
    """自动发现USB外接磁盘"""
    disks = []
    try:
        result = subprocess.run(
            ['lsblk', '-Jo', 'NAME,SIZE,MOUNTPOINT,MODEL,SERIAL,ROTA,TRAN,FSTYPE,MOUNTPOINTS'],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            return disks

        data = json.loads(result.stdout)
        for dev in data.get('blockdevices', []):
            _process_block_device(dev, disks)
    except Exception as e:
        print(f"[WARN] 检测磁盘时出错: {e}")
    return disks


def _process_block_device(dev: dict, disks: list, parent_info: dict = None):
    """递归处理块设备（含分区）"""
    name = dev.get('name', '')
    # lsblk 新版返回 mountpoints（列表），旧版返回 mountpoint（字符串）
    mountpoint = dev.get('mountpoint')
    if not mountpoint:
        mountpoints = dev.get('mountpoints')
        if mountpoints:
            mountpoint = mountpoints[0] if mountpoints else None
    model = dev.get('model') or (parent_info.get('model') if parent_info else None) or 'unknown'
    serial = dev.get('serial') or (parent_info.get('serial') if parent_info else None) or 'unknown'
    size_str = dev.get('size', '?')
    tran = dev.get('tran', '') or ''
    fstype = dev.get('fstype', 'unknown')
    rota = dev.get('rota')

    info = {
        'model': model,
        'serial': serial,
    }

    if mountpoint and mountpoint != '/':
        # 推断接口类型
        interface = DiskInterface.UNKNOWN
        if tran == 'usb':
            interface = DiskInterface.USB
        elif tran in ('sata',):
            interface = DiskInterface.SATA
        elif tran == 'nvme':
            interface = DiskInterface.NVME

        # 推断形态
        form_factor = DiskFormFactor.UNKNOWN
        if rota == 1:
            form_factor = DiskFormFactor.HDD_35
        elif rota == 0:
            form_factor = DiskFormFactor.SSD_25

        # 获取空间信息
        size_bytes = used_bytes = free_bytes = 0
        try:
            stat = os.statvfs(mountpoint)
            size_bytes = stat.f_blocks * stat.f_frsize
            free_bytes = stat.f_bavail * stat.f_frsize
            used_bytes = size_bytes - free_bytes
        except Exception:
            pass

        # 尝试读取SMART
        smart_status = 'unknown'
        temperature = None
        device_path = f'/dev/{name}'
        try:
            smart_result = subprocess.run(
                ['smartctl', '-A', '-H', '-j', device_path],
                capture_output=True, text=True, timeout=5
            )
            if smart_result.returncode == 0:
                smart_data = json.loads(smart_result.stdout)
                smart_status = smart_data.get('smart_status', {}).get('passed', False)
                smart_status = 'ok' if smart_status else 'warn'
                # 提取温度
                for attr in smart_data.get('ata_smart_attributes', {}).get('table', []):
                    if attr.get('id') == 194 or 'Temperature' in attr.get('name', ''):
                        temperature = attr.get('raw', {}).get('value')
                        break
        except Exception:
            pass

        disks.append(DiskInfo(
            device=device_path,
            mount_point=mountpoint,
            model=model.strip() if model else 'unknown',
            serial=serial.strip() if serial else 'unknown',
            size_bytes=size_bytes,
            used_bytes=used_bytes,
            free_bytes=free_bytes,
            filesystem=fstype or 'unknown',
            interface=interface,
            form_factor=form_factor,
            temperature=temperature,
            smart_status=smart_status,
            scan_time=datetime.now().isoformat(),
        ))

    # 递归处理子设备（分区）
    for child in dev.get('children', []):
        _process_block_device(child, disks, info)


def scan_disk(mount_point: str, db: DiskFileDB,
              max_depth: int = 5,
              min_size: int = 0,
              compute_hash: bool = False,
              hash_sample_size: int = 64 * 1024,
              progress_callback=None) -> ScanReport:
    """
    扫描指定挂载点的磁盘

    Args:
        mount_point: 挂载点路径
        db: 数据库实例
        max_depth: 最大扫描深度
        min_size: 最小文件大小（字节），小于此的文件跳过hash计算
        compute_hash: 是否计算文件hash
        hash_sample_size: hash采样大小
        progress_callback: 进度回调 fn(current, total, current_path)
    """
    import xxhash

    # 查找或创建磁盘记录
    usb_disks = find_usb_disks()
    disk_info = None
    for d in usb_disks:
        if d.mount_point == mount_point:
            disk_info = d
            break

    if not disk_info:
        # 手动构造
        disk_info = DiskInfo(
            device="unknown",
            mount_point=mount_point,
            scan_time=datetime.now().isoformat(),
        )

    disk_id = db.upsert_disk(disk_info)
    disk_row = db.get_disk(disk_id)
    # 用返回字段更新（排除 id，enum 字段需要转换）
    for k in ('device', 'mount_point', 'model', 'serial', 'size_bytes',
              'used_bytes', 'free_bytes', 'filesystem', 'temperature',
              'smart_status', 'scan_time'):
        if k in disk_row:
            setattr(disk_info, k, disk_row[k])
    # enum 字段：从字符串转回 enum
    if 'interface' in disk_row:
        disk_info.interface = DiskInterface(disk_row['interface'])
    if 'form_factor' in disk_row:
        disk_info.form_factor = DiskFormFactor(disk_row['form_factor'])

    # 开始扫描
    total_files = 0
    total_dirs = 0
    total_size = 0
    categories: dict[str, dict] = {}  # category -> {count, size}
    year_dist: dict[str, dict] = {}
    extensions: dict[str, dict] = {}
    large_files: list[tuple[str, int]] = []
    file_batch: list[FileEntry] = []
    BATCH_SIZE = 500

    root = Path(mount_point)
    # 先计数总文件数（用于进度）
    total_estimate = 0
    try:
        for _ in _walk_files(root, max_depth):
            total_estimate += 1
    except Exception:
        total_estimate = 0

    # 第二遍：实际扫描
    current = 0
    tree_lines = []

    for dirpath, dirnames, filenames in _walk_dir(root, max_depth):
        # 过滤掉排除目录
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        total_dirs += 1

        rel_dir = Path(dirpath).relative_to(root)
        depth = len(rel_dir.parts)

        for fname in filenames:
            fpath = Path(dirpath) / fname
            current += 1

            try:
                stat = fpath.stat()
            except (PermissionError, FileNotFoundError, OSError):
                continue

            fsize = stat.st_size
            try:
                fmtime = datetime.fromtimestamp(stat.st_mtime)
            except (ValueError, OSError, OverflowError):
                fmtime = datetime(2000, 1, 1)  # NTFS 异常时间戳兜底
            fext = fpath.suffix.lower()
            fcat = classify_file(fext)

            total_files += 1
            total_size += fsize

            # 分类统计
            cat_name = fcat.value
            if cat_name not in categories:
                categories[cat_name] = {'count': 0, 'size': 0}
            categories[cat_name]['count'] += 1
            categories[cat_name]['size'] += fsize

            # 年份分布
            year = str(fmtime.year)
            if year not in year_dist:
                year_dist[year] = {'count': 0, 'size': 0}
            year_dist[year]['count'] += 1
            year_dist[year]['size'] += fsize

            # 扩展名统计
            if fext not in extensions:
                extensions[fext] = {'count': 0, 'size': 0}
            extensions[fext]['count'] += 1
            extensions[fext]['size'] += fsize

            # 大文件
            if fsize > 1024 * 1024 * 1024:  # >1GB
                large_files.append((str(fpath.relative_to(root)), fsize))

            # 计算hash
            hash_xxh = ""
            if compute_hash and fsize >= min_size:
                try:
                    h = xxhash.xxh128()
                    with open(fpath, 'rb') as fh:
                        h.update(fh.read(hash_sample_size))
                    h.update(str(fsize).encode())
                    hash_xxh = h.hexdigest()
                except Exception:
                    pass

            # 构建文件条目
            entry = FileEntry(
                path=str(fpath),
                name=fname,
                ext=fext,
                size=fsize,
                mtime=fmtime.isoformat(),
                category=fcat,
                hash_xxh=hash_xxh,
                disk_id=disk_id,
            )
            file_batch.append(entry)

            # 批量写入
            if len(file_batch) >= BATCH_SIZE:
                db.insert_files_batch(file_batch)
                file_batch = []

            # 进度回调
            if progress_callback and current % 100 == 0:
                progress_callback(current, total_estimate, str(fpath))

    # 写入剩余
    if file_batch:
        db.insert_files_batch(file_batch)

    # 排序
    top_extensions = sorted(extensions.items(), key=lambda x: x[1]['size'], reverse=True)[:20]
    large_files.sort(key=lambda x: x[1], reverse=True)

    report = ScanReport(
        disk=disk_info,
        total_files=total_files,
        total_dirs=total_dirs,
        total_size=total_size,
        categories=categories,
        year_dist=year_dist,
        top_extensions=[(ext, info['count'], info['size']) for ext, info in top_extensions],
        large_files=large_files[:20],
    )

    return report


def _walk_files(root: Path, max_depth: int):
    """快速文件计数迭代器"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        depth = Path(dirpath).relative_to(root).parts
        if len(depth) > max_depth:
            dirnames.clear()
            continue
        yield from filenames


def _walk_dir(root: Path, max_depth: int):
    """带深度限制的目录遍历"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        depth = Path(dirpath).relative_to(root).parts
        if len(depth) > max_depth:
            dirnames.clear()
            continue
        yield dirpath, dirnames, filenames
