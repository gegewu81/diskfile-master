"""磁盘健康检查测试 — mock smartctl/badblocks，不依赖真实硬件"""

import subprocess
from io import StringIO
from unittest.mock import patch, MagicMock
import pytest

from src.safety.health import (
    HealthStatus, SmartInfo, BadBlocksResult, HealthReport,
    check_smart, check_badblocks, check_health,
    _evaluate_health, _generate_summary, _parse_int, _parse_hours,
)


# ==================== 辅助解析函数 ====================

class TestParseHelpers:
    def test_parse_int_normal(self):
        assert _parse_int("123") == 123

    def test_parse_int_with_comma(self):
        assert _parse_int("1,234") == 1234

    def test_parse_int_none(self):
        assert _parse_int(None) is None

    def test_parse_int_empty(self):
        assert _parse_int("") is None

    def test_parse_int_garbage(self):
        assert _parse_int("abc") is None

    def test_parse_hours_with_h(self):
        assert _parse_hours("12345h") == 12345

    def test_parse_hours_hours_text(self):
        assert _parse_hours("12345 hours") == 12345

    def test_parse_hours_none(self):
        assert _parse_hours(None) is None


# ==================== SMART 检测 ====================

class TestCheckSmart:
    SMART_PASSED = """SMART overall-health self-assessment test result: PASSED

Device Model:     WDC WD6400AAKS-75A7B2
Serial Number:    WD-WMAV2U123456
Firmware Version: 01.03B01
User Capacity:    640,132,648,960 bytes [640 GB]
190 Power_On_Hours        0x0032   098   098   000    Old_age   Always       -       45678
193 Load_Cycle_Count       0x0032   098   098   000    Old_age   Always       -       1234
5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       0
197 Current_Pending_Sector 0x0032   100   100   000    Old_age   Always       -       0
194 Temperature_Celsius     0x0022   068   058   000    Old_age   Always       -       34 (Min/Max 18/47)
187 Reported_Uncorrectable_Errors 0x0032  100  100  000  Old_age   Always       -       0
"""

    SMART_FAILED = """SMART overall-health self-assessment test result: FAILED

Device Model:     ST500DM002-1BD142
Serial Number:    WXYZ987654
5 Reallocated_Sector_Ct   0x0033   050   050   010    Pre-fail  Always       -       256
197 Current_Pending_Sector 0x0032   090   090   000    Old_age   Always       -       5
"""

    SMART_WITH_WARNINGS = """SMART overall-health self-assessment test result: PASSED

Device Model:     SAMSUNG HM500JI
Serial Number:    S1234567890
5 Reallocated_Sector_Ct   0x0033   100   095   010    Pre-fail  Always       -       50
194 Temperature_Celsius     0x0022   068   000   000    Old_age   Always       -       58 (Min/Max 22/60)
"""

    @patch("subprocess.run")
    def test_smart_passed(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=self.SMART_PASSED, stderr="", returncode=0
        )
        info = check_smart("/dev/sda")
        assert info.available is True
        assert info.status == "PASSED"
        assert info.temperature == 34
        assert info.powered_on_hours == 45678
        assert info.model == "WDC WD6400AAKS-75A7B2"
        assert info.serial == "WD-WMAV2U123456"
        assert info.reallocated_sectors == 0

    @patch("subprocess.run")
    def test_smart_failed(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=self.SMART_FAILED, stderr="", returncode=0
        )
        info = check_smart("/dev/sda")
        assert info.status == "FAILED"
        assert info.reallocated_sectors == 256
        assert info.pending_sectors == 5

    @patch("subprocess.run")
    def test_smart_warnings(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=self.SMART_WITH_WARNINGS, stderr="", returncode=0
        )
        info = check_smart("/dev/sda")
        assert info.status == "PASSED"
        assert info.reallocated_sectors == 50
        assert info.temperature == 58

    @patch("subprocess.run")
    def test_smart_not_available(self, mock_run):
        """smartctl 输出不含 SMART 信息（USB 不透传）"""
        mock_run.return_value = MagicMock(
            stdout="some generic output", stderr="", returncode=0
        )
        info = check_smart("/dev/sda")
        assert info.available is False

    @patch("subprocess.run", side_effect=FileNotFoundError)
    def test_smartctl_not_installed(self, mock_run):
        info = check_smart("/dev/sda")
        assert info.available is False


# ==================== 坏道扫描 ====================

class TestCheckBadBlocks:
    @patch("subprocess.Popen")
    def test_no_bad_blocks(self, mock_popen):
        mock_proc = MagicMock()
        mock_proc.stdout = StringIO(
            "Checking for bad blocks in read-only mode\n"
            "Pass completed, 0 bad blocks found. (0/0/0 errors)\n"
        )
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        result = check_badblocks("/dev/sda")
        assert result.checked is True
        assert result.bad_blocks == 0

    @patch("subprocess.Popen")
    def test_with_bad_blocks(self, mock_popen):
        mock_proc = MagicMock()
        mock_proc.stdout = StringIO(
            "Checking for bad blocks in read-only mode\n"
            "12345\n12346\n54321\n"
        )
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        result = check_badblocks("/dev/sda")
        assert result.checked is True
        assert result.bad_blocks == 3
        assert result.bad_block_list == [12345, 12346, 54321]

    @patch("subprocess.Popen", side_effect=FileNotFoundError)
    def test_badblocks_not_installed(self, mock_popen):
        result = check_badblocks("/dev/sda")
        assert result.checked is False
        assert "not found" in result.raw_output


# ==================== 健康评估 ====================

class TestEvaluateHealth:

    def test_smart_passed(self):
        smart = SmartInfo(available=True, status="PASSED")
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.GOOD

    def test_smart_failed(self):
        smart = SmartInfo(available=True, status="FAILED")
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.CRITICAL

    def test_many_reallocated_sectors(self):
        smart = SmartInfo(available=True, status="PASSED", reallocated_sectors=200)
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.CRITICAL

    def test_few_reallocated_sectors(self):
        smart = SmartInfo(available=True, status="PASSED", reallocated_sectors=50)
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.WARNING

    def test_pending_sectors(self):
        smart = SmartInfo(available=True, status="PASSED", pending_sectors=3)
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.CRITICAL

    def test_high_temperature(self):
        smart = SmartInfo(available=True, status="PASSED", temperature=60)
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.WARNING

    def test_badblocks_many_bad(self):
        smart = SmartInfo()
        bb = BadBlocksResult(checked=True, bad_blocks=20)
        assert _evaluate_health(smart, bb) == HealthStatus.CRITICAL

    def test_badblocks_few_bad(self):
        smart = SmartInfo()
        bb = BadBlocksResult(checked=True, bad_blocks=3)
        assert _evaluate_health(smart, bb) == HealthStatus.RISKY

    def test_badblocks_clean(self):
        smart = SmartInfo()  # SMART 不可用
        bb = BadBlocksResult(checked=True, bad_blocks=0)
        assert _evaluate_health(smart, bb) == HealthStatus.GOOD

    def test_all_unknown(self):
        smart = SmartInfo()
        bb = BadBlocksResult()
        assert _evaluate_health(smart, bb) == HealthStatus.UNKNOWN


# ==================== 综合报告 ====================

class TestCheckHealth:
    @patch("src.safety.health.check_badblocks")
    @patch("src.safety.health.check_smart")
    def test_health_check_smart_only(self, mock_smart, mock_bb):
        mock_smart.return_value = SmartInfo(
            available=True, status="PASSED", temperature=35,
            model="WD Test", serial="WD123"
        )
        report = check_health("/dev/sda", scan_badblocks=False)
        assert report.status == HealthStatus.GOOD
        assert report.model == "WD Test"
        assert report.serial == "WD123"
        mock_bb.assert_not_called()

    @patch("src.safety.health.check_badblocks")
    @patch("src.safety.health.check_smart")
    def test_health_check_with_badblocks(self, mock_smart, mock_bb):
        mock_smart.return_value = SmartInfo(available=False)
        mock_bb.return_value = BadBlocksResult(
            checked=True, bad_blocks=0, elapsed_seconds=120
        )
        report = check_health("/dev/sda", scan_badblocks=True)
        assert report.status == HealthStatus.GOOD
        assert report.badblocks.checked is True
        mock_bb.assert_called_once()


# ==================== 报告生成 ====================

class TestGenerateSummary:

    def test_good_summary(self):
        report = HealthReport(
            device="/dev/sda",
            status=HealthStatus.GOOD,
            smart=SmartInfo(available=True, status="PASSED", temperature=33),
        )
        text = _generate_summary(report)
        assert "✅" in text
        assert "PASSED" in text
        assert "33°C" in text

    def test_critical_summary(self):
        report = HealthReport(
            device="/dev/sda",
            status=HealthStatus.CRITICAL,
            smart=SmartInfo(available=True, status="FAILED"),
        )
        text = _generate_summary(report)
        assert "❌" in text
        assert "ddrescue" in text

    def test_unknown_summary(self):
        report = HealthReport(
            device="/dev/sda",
            status=HealthStatus.UNKNOWN,
            smart=SmartInfo(),
        )
        text = _generate_summary(report)
        assert "❓" in text
        assert "USB桥接" in text

    def test_badblocks_in_summary(self):
        report = HealthReport(
            device="/dev/sda",
            status=HealthStatus.RISKY,
            smart=SmartInfo(),
            badblocks=BadBlocksResult(
                checked=True, bad_blocks=2,
                bad_block_list=[100, 200], elapsed_seconds=300
            ),
        )
        text = _generate_summary(report)
        assert "2 个" in text
        assert "100" in text
