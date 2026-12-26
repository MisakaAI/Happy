import unittest
from datetime import datetime
from unittest.mock import patch

from cron import SMART
from tools.exmail import looks_like_html


class TestSmartReport(unittest.TestCase):
    def test_prompt_constant(self) -> None:
        self.assertIn("整体结论", SMART.SMART_ANALYSIS_PROMPT)
        self.assertIn("逐盘评估", SMART.SMART_ANALYSIS_PROMPT)
        self.assertIn("风险与建议", SMART.SMART_ANALYSIS_PROMPT)

    def test_parse_nvme_healthy(self) -> None:
        payload = {
            "device": {"name": "/dev/nvme0n1", "type": "nvme", "protocol": "NVMe"},
            "model_name": "Samsung SSD 980 PRO 1TB",
            "serial_number": "S5GXNX0R123456",
            "user_capacity": {"bytes": 1_000_204_886_016},
            "temperature": {"current": 41},
            "power_on_time": {"hours": 3200},
            "smart_status": {"passed": True},
            "nvme_smart_health_information_log": {
                "critical_warning": 0,
                "percentage_used": 6,
                "available_spare": 100,
                "available_spare_threshold": 10,
                "data_units_written": 25_000_000,
                "data_units_read": 40_000_000,
                "media_errors": 0,
            },
        }
        report = SMART.parse_smartctl_json(
            payload, SMART.DiskTarget("/dev/nvme0n1", "nvme"), exit_code=0
        )
        self.assertEqual(report.disk_type, "NVMe")
        self.assertEqual(report.status, "ok")
        self.assertTrue(report.smart_passed)
        self.assertEqual(report.temperature_c, 41)
        self.assertEqual(report.warnings, [])
        metric_names = {m.name_en for m in report.metrics}
        self.assertIn("percentage_used", metric_names)
        self.assertIn("data_units_written", metric_names)

    def test_parse_sata_ssd_zero_lba_no_replace_bug(self) -> None:
        payload = {
            "device": {"name": "/dev/sda", "type": "sat", "protocol": "ATA"},
            "model_name": "Intel SSDSC2KB480G8",
            "serial_number": "PHYF0001",
            "rotation_rate": 0,
            "logical_block_size": 512,
            "user_capacity": {"bytes": 480_103_981_056},
            "temperature": {"current": 34},
            "power_on_time": {"hours": 1000},
            "smart_status": {"passed": True},
            "ata_smart_attributes": {
                "table": [
                    {
                        "id": 233,
                        "name": "Media_Wearout_Indicator",
                        "value": 99,
                        "worst": 99,
                        "thresh": 10,
                        "raw": {"value": 0, "string": "0"},
                    },
                    {
                        "id": 241,
                        "name": "Total_LBAs_Written",
                        "value": 100,
                        "worst": 100,
                        "thresh": 0,
                        "raw": {"value": 0, "string": "0"},
                    },
                ]
            },
        }
        report = SMART.parse_smartctl_json(payload, SMART.DiskTarget("/dev/sda"))
        self.assertEqual(report.disk_type, "SATA SSD")
        self.assertEqual(report.status, "ok")
        lba_metric = next(m for m in report.metrics if m.attr_id == 241)
        self.assertEqual(lba_metric.value, 100)
        self.assertIn("0.00 GiB", lba_metric.display_value)

    def test_parse_hdd_bad_sectors_critical(self) -> None:
        payload = {
            "device": {"name": "/dev/sdb", "type": "sat", "protocol": "ATA"},
            "model_name": "WDC WD40EFAX",
            "serial_number": "WD-1234",
            "rotation_rate": 5400,
            "temperature": {"current": 57},
            "power_on_time": {"hours": 18000},
            "smart_status": {"passed": True},
            "ata_smart_attributes": {
                "table": [
                    {
                        "id": 5,
                        "name": "Reallocated_Sector_Ct",
                        "value": 200,
                        "worst": 200,
                        "thresh": 140,
                        "raw": {"value": 2, "string": "2"},
                    },
                    {
                        "id": 197,
                        "name": "Current_Pending_Sector",
                        "value": 200,
                        "worst": 200,
                        "thresh": 0,
                        "raw": {"value": 1, "string": "1"},
                    },
                ]
            },
        }
        report = SMART.parse_smartctl_json(
            payload, SMART.DiskTarget("/dev/sdb"), exit_code=64
        )
        self.assertEqual(report.disk_type, "HDD")
        self.assertEqual(report.status, "critical")
        self.assertTrue(any("待处理的坏道" in w for w in report.warnings))
        self.assertTrue(any("温度偏高" in w for w in report.warnings))
        self.assertTrue(any("错误日志" in w for w in report.warnings))

    def test_analyze_with_llm_success_and_fallback(self) -> None:
        report = SMART.DiskReport(
            device="/dev/nvme0n1",
            disk_type="NVMe",
            model="Test NVMe",
            smart_passed=True,
        )
        now = datetime(2026, 12, 26, 17, 30, 0)

        with patch(
            "cron.SMART.chat", return_value="整体结论\n全部硬盘状态正常。"
        ) as mock_chat:
            text, elapsed, err = SMART.analyze_with_llm([report], "nas-host", now)
            self.assertIsNone(err)
            self.assertIn("全部硬盘状态正常", text)
            self.assertGreaterEqual(elapsed, 0.0)
            mock_chat.assert_called_once()
            self.assertIn("/dev/nvme0n1", mock_chat.call_args.args[0])

        with patch("cron.SMART.chat", side_effect=RuntimeError("API timeout")):
            text, _, err = SMART.analyze_with_llm([report], "nas-host", now)
            self.assertEqual(text, "")
            self.assertEqual(err, "API timeout")

    def test_render_html_report_and_main(self) -> None:
        nvme = SMART.DiskReport(
            device="/dev/nvme0n1",
            disk_type="NVMe",
            model="Samsung <980> PRO",
            capacity_bytes=1_000_000_000_000,
            temperature_c=40,
            power_on_hours=1200,
            smart_passed=True,
            status="ok",
            metrics=[
                SMART.DiskMetric(
                    name_zh="寿命使用百分比",
                    name_en="percentage_used",
                    display_value="5%",
                )
            ],
        )
        now = datetime(2026, 12, 26, 17, 30, 0)
        html_doc = SMART.render_html_report(
            reports=[nvme],
            llm_analysis="整体结论\n本次共检测 1 块硬盘，状态健康。\n\n风险与建议\n保持每月巡检。",
            llm_elapsed=1.23,
            llm_error=None,
            hostname="home-server",
            generated_at=now,
        )
        self.assertTrue(looks_like_html(html_doc))
        self.assertIn("AI 智能分析报告", html_doc)
        self.assertIn("Samsung &lt;980&gt; PRO", html_doc)
        self.assertIn("本次共检测 1 块硬盘，状态健康。", html_doc)
        self.assertNotIn("临界值", html_doc)  # NVMe 卡片不应出现 ATA 表头

        with (
            patch("cron.SMART.collect_all_disks", return_value=[nvme]),
            patch("cron.SMART.chat", return_value="整体结论\n状态正常。"),
            patch("cron.SMART.send_mail") as mock_send,
        ):
            SMART.main()
            mock_send.assert_called_once()
            subject, body = mock_send.call_args.args
            self.assertIn("硬盘状态月报", subject)
            self.assertIn("健康", subject)
            self.assertTrue(looks_like_html(body))


if __name__ == "__main__":
    unittest.main()
