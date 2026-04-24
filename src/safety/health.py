"""磁盘健康检查 — SMART 读取 + badblocks 坏道扫描"""

import json
import re
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class HealthStatus(Enum):
    """磁盘健康状态"""
    GOOD = "good"           # 健康
    WARNING = "warning"     # 有警告但可用
    RISKY = "risky"         # 有坏道或SMART预警
    CRITICAL = "critical"   # 即将故障，数据有风险
    UNKNOWN = "unknown"     # 无法检测


@dataclass
class SmartInfo:
    """SMART 健康信息"""
    available: bool = False
    status: str = "unknown"         # PASSED / FAILED / unknown
    temperature: int | None = None
    powered_on_hours: int | None = None
    power_cycle_count: int | None = None
    reallocated_sectors: int | None = None   # 重分配扇区数
    pending_sectors: int | None = None       # 待映射扇区数
    uncorrectable_errors: int | None = None  # 不可修正错误
    serial: str | None = None
    model: str | None = None
    firmware: str | None = None
    user_capacity: str | None = None
    raw_output: str = ""


@dataclass
class BadBlocksResult:
    """badblocks 扫描结果"""
    checked: bool = False
    total_blocks: int = 0
    bad_blocks: int = 0
    bad_block_list: list[int] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    raw_output: str = ""


@dataclass
class HealthReport:
    """磁盘健康报告"""
    device: str = ""
    model: str = ""
    serial: str = ""
    status: HealthStatus = HealthStatus.UNKNOWN
    smart: SmartInfo = field(default_factory=SmartInfo)
    badblocks: BadBlocksResult = field(default_factory=BadBlocksResult)
    summary: str = ""


def _parse_int(text: str | None) -> int | None:
    """安全解析整数"""
    if not text:
        return None
    try:
        return int(text.replace(",", ""))
    except (ValueError, TypeError):
        return None


def _parse_hours(text: str) -> int | None:
    """解析 SMART 通电时间（支持 '12345h' / '12345 hours' 格式）"""
    if not text:
        return None
    m = re.search(r"(\d[\d,]*)\s*[hH]", text)
    if m:
        return _parse_int(m.group(1))
    return _parse_int(text)


def check_smart(device: str) -> SmartInfo:
    """
    读取磁盘 SMART 信息（只读操作）

    Args:
        device: 块设备路径，如 /dev/sda

    Returns:
        SmartInfo 对象
    """
    info = SmartInfo()

    # 检查 smartctl 是否可用
    try:
        subprocess.run(["smartctl", "--version"], capture_output=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return info

    # SMART 需要对裸设备操作，自动去掉分区号
    raw_device = re.sub(r"p?\d+$", "", device)
    # 尝试读取 SMART（-a 全量信息，-d sat 自动检测 USB-SAT 桥接）
    # 需要 root 权限访问块设备
    try:
        result = subprocess.run(
            ["sudo", "smartctl", "-a", "-d", "sat", raw_device],
            capture_output=True, text=True, timeout=30
        )
        output = result.stdout + result.stderr
        info.raw_output = output
    except subprocess.TimeoutExpired:
        info.raw_output = "smartctl timeout"
        return info

    if "SMART overall-health" not in output and "SMART Health Status" not in output:
        # 可能不支持 SMART 或 USB 桥接不透传
        return info

    info.available = True

    # 解析关键字段
    for line in output.splitlines():
        line_stripped = line.strip()

        # 整体状态
        if "SMART overall-health self-assessment" in line or "SMART Health Status" in line:
            if "PASSED" in line:
                info.status = "PASSED"
            elif "FAILED" in line:
                info.status = "FAILED"

        # 型号/序列号
        if line_stripped.startswith("Device Model:") or line_stripped.startswith("Model Family:"):
            info.model = line_stripped.split(":", 1)[1].strip() or info.model
        if line_stripped.startswith("Serial Number:"):
            info.serial = line_stripped.split(":", 1)[1].strip()
        if line_stripped.startswith("Firmware Version:"):
            info.firmware = line_stripped.split(":", 1)[1].strip()
        if line_stripped.startswith("User Capacity:"):
            info.user_capacity = line_stripped.split(":", 1)[1].strip()

        # 温度
        if "Temperature_Celsius" in line or "Airflow_Temperature_Cel" in line:
            # 格式: "34 (Min/Max 18/47)" — 取括号前的数字
            m = re.search(r"(-?\d+)\s*\(", line_stripped)
            if m:
                info.temperature = _parse_int(m.group(1))

        # 通电时间
        if "Power_On_Hours" in line:
            parts = line_stripped.split()
            if len(parts) >= 10:
                info.powered_on_hours = _parse_hours(parts[9])

        # 电源周期
        if "Power_Cycle_Count" in line:
            parts = line_stripped.split()
            if len(parts) >= 10:
                info.power_cycle_count = _parse_int(parts[9])

        # 重分配扇区 (ID 5)
        if "Reallocated_Sector_Ct" in line:
            parts = line_stripped.split()
            if len(parts) >= 10:
                info.reallocated_sectors = _parse_int(parts[9])

        # 待映射扇区 (ID 197)
        if "Current_Pending_Sector" in line:
            parts = line_stripped.split()
            if len(parts) >= 10:
                info.pending_sectors = _parse_int(parts[9])

        # 不可修正错误 (ID 187)
        if "Offline_Uncorrectable" in line:
            parts = line_stripped.split()
            if len(parts) >= 10:
                info.uncorrectable_errors = _parse_int(parts[9])

    return info


def check_badblocks(device: str, read_only: bool = True,
                    block_size: int = 4096, progress_callback=None) -> BadBlocksResult:
    """
    坏道扫描（默认只读，不破坏数据）

    Args:
        device: 块设备路径（不带分区号），如 /dev/sda
        read_only: 只读模式（默认 True）
        block_size: 块大小（默认 4096）
        progress_callback: 进度回调 fn(checked, total)

    Returns:
        BadBlocksResult
    """
    result = BadBlocksResult()
    cmd = ["sudo", "badblocks", "-sv" if read_only else "-wsv",
           "-b", str(block_size), device]

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1
        )
    except FileNotFoundError:
        result.raw_output = "badblocks not found"
        return result

    import time
    start = time.time()
    bad_list = []
    total_pattern = re.compile(r"checking for bad blocks")
    progress_pattern = re.compile(r"(\d+)/\s*(\d+)")

    checked = 0
    total = 0

    for line in proc.stdout:
        result.raw_output += line

        # 提取总数
        m_total = total_pattern.search(line)
        if m_total:
            # badblocks 输出 "Checking for bad blocks (read-only test): ..."
            # 下一行通常是块范围信息
            continue

        # 提取进度
        m_prog = progress_pattern.search(line)
        if m_prog:
            checked = _parse_int(m_prog.group(1)) or 0
            total = _parse_int(m_prog.group(2)) or 0
            if progress_callback and total > 0:
                progress_callback(checked, total)

    proc.wait(timeout=86400)  # 最长等 24 小时
    result.elapsed_seconds = time.time() - start
    result.checked = True

    # 解析坏道列表（badblocks 直接输出坏块号，每行一个）
    for line in result.raw_output.splitlines():
        line = line.strip()
        if line and line.isdigit():
            bad_list.append(int(line))

    result.total_blocks = total
    result.bad_blocks = len(bad_list)
    result.bad_block_list = bad_list

    return result


def check_health(device: str, scan_badblocks: bool = False,
                 progress_callback=None) -> HealthReport:
    """
    综合磁盘健康检查

    Args:
        device: 块设备路径，如 /dev/sda
        scan_badblocks: 是否执行坏道扫描（耗时较长）
        progress_callback: 进度回调 fn(checked, total)

    Returns:
        HealthReport
    """
    report = HealthReport(device=device)
    report.smart = check_smart(device)

    if report.smart.available:
        report.model = report.smart.model or ""
        report.serial = report.smart.serial or ""

    # 坏道扫描（可选）
    if scan_badblocks:
        # 确保用裸设备（不带分区号）
        raw_dev = re.sub(r"p?\d+$", "", device)
        report.badblocks = check_badblocks(
            raw_dev, read_only=True,
            progress_callback=progress_callback
        )

    # 综合评估状态
    report.status = _evaluate_health(report.smart, report.badblocks)
    report.summary = _generate_summary(report)

    return report


def _evaluate_health(smart: SmartInfo, badblocks: BadBlocksResult) -> HealthStatus:
    """综合评估磁盘健康状态"""
    # SMART 失败 → CRITICAL
    if smart.available and smart.status == "FAILED":
        return HealthStatus.CRITICAL

    # SMART 关键指标异常
    if smart.available:
        if (smart.reallocated_sectors and smart.reallocated_sectors > 100) or \
           (smart.pending_sectors and smart.pending_sectors > 0) or \
           (smart.uncorrectable_errors and smart.uncorrectable_errors > 0):
            return HealthStatus.CRITICAL

        # 少量重分配 → WARNING
        if smart.reallocated_sectors and 0 < smart.reallocated_sectors <= 100:
            return HealthStatus.WARNING

        # 高温 → WARNING
        if smart.temperature and smart.temperature > 55:
            return HealthStatus.WARNING

    # 坏道扫描有坏块
    if badblocks.checked:
        if badblocks.bad_blocks > 10:
            return HealthStatus.CRITICAL
        elif badblocks.bad_blocks > 0:
            return HealthStatus.RISKY

    # SMART 不可用但坏道扫描正常 → 基本健康
    if badblocks.checked and badblocks.bad_blocks == 0:
        return HealthStatus.GOOD

    # SMART 正常
    if smart.available and smart.status == "PASSED":
        return HealthStatus.GOOD

    # 都不可用
    if not smart.available and not badblocks.checked:
        return HealthStatus.UNKNOWN

    return HealthStatus.GOOD


def _generate_summary(report: HealthReport) -> str:
    """生成健康摘要文本"""
    lines = []

    status_icon = {
        HealthStatus.GOOD: "✅",
        HealthStatus.WARNING: "⚠️",
        HealthStatus.RISKY: "🔶",
        HealthStatus.CRITICAL: "❌",
        HealthStatus.UNKNOWN: "❓",
    }

    icon = status_icon.get(report.status, "❓")
    lines.append(f"{icon} 状态: {report.status.value}")

    # SMART 摘要
    s = report.smart
    if s.available:
        lines.append(f"  SMART: {s.status}")
        if s.temperature is not None:
            lines.append(f"  温度: {s.temperature}°C")
        if s.powered_on_hours is not None:
            hours = s.powered_on_hours
            if hours > 87600:
                lines.append(f"  通电: {_parse_int(str(hours // 87600))} 年 {hours % 87600 // 365} 天")
            elif hours > 24:
                lines.append(f"  通电: {hours // 24} 天")
            else:
                lines.append(f"  通电: {hours} 小时")
        if s.reallocated_sectors is not None:
            lines.append(f"  重分配扇区: {s.reallocated_sectors}")
        if s.pending_sectors is not None:
            lines.append(f"  待映射扇区: {s.pending_sectors}")
        if s.uncorrectable_errors is not None:
            lines.append(f"  不可修正错误: {s.uncorrectable_errors}")
    else:
        lines.append("  SMART: 不可用（USB桥接可能不透传）")

    # 坏道扫描摘要
    b = report.badblocks
    if b.checked:
        mins = b.elapsed_seconds / 60
        if b.bad_blocks > 0:
            lines.append(f"  坏道: {b.bad_blocks} 个（耗时 {mins:.0f} 分钟）")
            if b.bad_block_list:
                show = b.bad_block_list[:10]
                lines.append(f"  坏块列表: {show}" +
                             (f" ... 共 {b.bad_blocks} 个" if b.bad_blocks > 10 else ""))
        else:
            lines.append(f"  坏道: 无（耗时 {mins:.0f} 分钟）")

    # 建议
    if report.status == HealthStatus.CRITICAL:
        lines.append("")
        lines.append("  ⚠️ 建议: 立即用 ddrescue 抢救数据！此盘有严重故障风险。")
    elif report.status == HealthStatus.RISKY:
        lines.append("")
        lines.append("  ⚠️ 建议: 有少量坏道，尽快备份重要数据，避免写入新数据。")
    elif report.status == HealthStatus.WARNING:
        lines.append("")
        lines.append("  📌 建议: 有轻微警告，可以继续使用但建议定期检查。")
    elif report.status == HealthStatus.UNKNOWN:
        lines.append("")
        lines.append("  📌 建议: SMART不可用，建议运行坏道扫描确认 (--health --scan)。")

    return "\n".join(lines)
