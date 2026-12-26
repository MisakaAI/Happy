#!/usr/bin/env python3
"""硬盘 SMART 健康状态巡检、LLM 智能分析与 HTML 邮件报表。

用法:
    python -m cron.SMART
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from dotenv import load_dotenv

from tools.exmail import send_failure_mail, send_mail
from tools.llm import DEFAULT_MODEL, chat

load_dotenv()

SUBPROCESS_TIMEOUT = 30

SMART_ANALYSIS_PROMPT = """
你是熟悉 Linux 服务器与存储硬件运维的硬盘健康分析助手。请根据提供的物理硬盘 SMART 结构化检测数据，撰写一份简洁、专业、可直接指导运维决策的自然语言分析报告。

【分析要求】
- 严格基于给定数据作答，不编造未提供的指标或数值；若某块硬盘采集失败或缺少关键字段，直接说明可能原因（如权限不足、USB 桥接、设备不支持 SMART）并给出排查建议。
- 重点关注：健康自评结果、NVMe 已用寿命百分比/可用备用空间/介质错误/累计写入量、SATA SSD 磨损与写入量、HDD 坏道三项（05 重新分配扇区、C5 待处理坏道、C6 无法修复坏道）以及 UDMA CRC 错误、异常温度（如 >55℃）和通电时长。
- 若所有硬盘均正常，简明确认即可，不夸大风险。

【输出格式】
只输出纯文本，不使用 Markdown 语法（不要使用 #、**、列表符号、代码块或表格），以便直接嵌入邮件 HTML 模板。
严格分为以下三个段落，段落之间空一行，语言沉稳利落：

整体结论
一两句话给出本次体检的总体状态评级（正常 / 需关注 / 高风险）与核心概况（共检测几块盘、各类型数量、是否存在告警或采集异常）。

逐盘评估
按设备路径逐一简评每块硬盘的健康度、关键指标表现（寿命/坏道/写入量/温度/通电时长），每个设备用一到两句话说清重点。

风险与建议
列出需要立即处理或持续跟踪的隐患及可执行建议（如数据备份优先级、换盘时机、检查线缆或散热、修复 root 权限）；若全部健康，简短给出常规巡检建议即可。
""".strip()

# smartctl 返回码位掩码说明（见 man smartctl）
SMARTCTL_EXIT_BITS: dict[int, str] = {
    1 << 0: "命令行参数解析错误",
    1 << 1: "设备打开失败（可能权限不足、设备不存在或不支持 SMART）",
    1 << 2: "部分 SMART 或 ATA/NVMe 指令执行失败",
    1 << 3: "磁盘健康状态为 FAILING（存在故障风险）",
    1 << 4: "存在前置故障属性低于或等于阈值",
    1 << 5: "历史记录中曾有属性低于或等于阈值",
    1 << 6: "设备错误日志中存在错误记录",
    1 << 7: "设备自检日志中存在失败记录",
}

# 过滤非物理磁盘的虚拟/逻辑设备前缀
IGNORED_DEVICE_PREFIXES = (
    "/dev/loop",
    "/dev/ram",
    "/dev/zram",
    "/dev/dm-",
    "/dev/mapper/",
    "/dev/md",
    "/dev/sr",
    "/dev/fd",
    "/dev/nbd",
)

# ATA 关键属性定义：ID -> 中文名
ATA_KEY_ATTRIBUTES: dict[int, str] = {
    5: "重新分配扇区计数",
    177: "磨损均衡计数",
    187: "报告的不可纠正错误",
    196: "重新分配事件计数",
    197: "待处理的坏道",
    198: "无法修复的坏道",
    199: "UDMA CRC 传输错误",
    202: "剩余寿命百分比",
    231: "SSD 剩余寿命",
    233: "介质磨损指标",
    241: "写入总逻辑块数",
}

# 坏道类核心指标（非 0 即告警）
CRITICAL_BAD_SECTOR_IDS = {197, 198}
WARNING_ERROR_IDS = {5, 187, 196, 199}
WEAR_PERCENT_IDS = {177, 202, 231, 233}

STATUS_LABELS: dict[str, tuple[str, str, str]] = {
    # status -> (中文标签, 文字色, 背景色)
    "ok": ("健康", "#166534", "#dcfce7"),
    "warning": ("需关注", "#92400e", "#fef3c7"),
    "critical": ("高风险", "#991b1b", "#fee2e2"),
    "error": ("采集异常", "#475569", "#e2e8f0"),
}

STATUS_PRIORITY = {"ok": 0, "error": 1, "warning": 2, "critical": 3}


@dataclass(frozen=True)
class DiskTarget:
    """待检测的磁盘设备目标。"""

    device: str
    device_type: str | None = None


@dataclass
class DiskMetric:
    """单条格式化后的 SMART 指标。"""

    name_zh: str
    name_en: str
    display_value: str
    status: str = "ok"  # ok / warning / critical
    attr_id: int | None = None
    value: int | None = None
    worst: int | None = None
    thresh: int | None = None
    raw_value: int | None = None


@dataclass
class DiskReport:
    """单块硬盘的结构化巡检报告。"""

    device: str
    disk_type: str = "Unknown"  # NVMe / SATA SSD / HDD / Unknown
    model: str = "未知型号"
    serial: str = "-"
    capacity_bytes: int | None = None
    temperature_c: int | None = None
    power_on_hours: int | None = None
    smart_passed: bool | None = None
    status: str = "ok"  # ok / warning / critical / error
    exit_code: int = 0
    warnings: list[str] = field(default_factory=list)
    metrics: list[DiskMetric] = field(default_factory=list)

    def to_llm_dict(self) -> dict[str, Any]:
        """转换为适合传入大模型的精简结构化字典。"""
        data = asdict(self)
        data["capacity_human"] = format_bytes(self.capacity_bytes)
        data["power_on_human"] = format_hours(self.power_on_hours)
        return data


def _c_locale_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for path in extra_paths:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _is_physical_disk(device: str) -> bool:
    return bool(device) and not device.startswith(IGNORED_DEVICE_PREFIXES)


def decode_smartctl_exit_code(exit_code: int) -> list[str]:
    """按位解析 smartctl 退出码。"""
    if exit_code <= 0:
        return []
    return [msg for bit, msg in SMARTCTL_EXIT_BITS.items() if exit_code & bit]


def format_bytes(num_bytes: int | None) -> str:
    """将字节数格式化为易读容量（十进制单位，与硬盘标称一致）。"""
    if num_bytes is None or num_bytes < 0:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(num_bytes)
    for unit in units:
        if value < 1000 or unit == units[-1]:
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1000
    return f"{num_bytes} B"


def format_tib(num_bytes: int) -> str:
    """将字节数格式化为 TiB / GiB（适合写入量统计）。"""
    tib = num_bytes / (1024**4)
    if tib >= 1:
        return f"{tib:.2f} TiB"
    gib = num_bytes / (1024**3)
    return f"{gib:.2f} GiB"


def format_hours(hours: int | None) -> str:
    if hours is None or hours < 0:
        return "-"
    days = hours / 24
    if days >= 365:
        return f"{hours:,} h（约 {days / 365:.1f} 年）"
    if days >= 1:
        return f"{hours:,} h（约 {days:.0f} 天）"
    return f"{hours:,} h"


def _upgrade_status(current: str, candidate: str) -> str:
    if STATUS_PRIORITY.get(candidate, 0) > STATUS_PRIORITY.get(current, 0):
        return candidate
    return current


def discover_disks(smartctl_bin: str) -> list[DiskTarget]:
    """发现系统中的物理硬盘设备，优先 smartctl --scan-open，回退至 lsblk。"""
    targets: list[DiskTarget] = []
    seen: set[str] = set()

    # 1. 优先使用 smartctl --scan-open -j，能保留设备类型参数（如 sat/nvme）
    try:
        scan = subprocess.run(
            [smartctl_bin, "--scan-open", "-j"],
            capture_output=True,
            text=True,
            env=_c_locale_env(),
            timeout=SUBPROCESS_TIMEOUT,
        )
        if scan.stdout.strip():
            payload = json.loads(scan.stdout)
            for item in payload.get("devices", []):
                name = str(item.get("name", "")).strip()
                dev_type = item.get("type")
                if name and _is_physical_disk(name) and name not in seen:
                    seen.add(name)
                    targets.append(
                        DiskTarget(
                            device=name,
                            device_type=str(dev_type) if dev_type else None,
                        )
                    )
    except (OSError, json.JSONDecodeError, subprocess.SubprocessError):  # fmt: skip
        pass

    if targets:
        return targets

    # 2. 回退到 lsblk（稳定、不依赖语言环境、仅取物理 disk）
    lsblk_bin = _find_binary("lsblk", ("/usr/bin/lsblk", "/bin/lsblk"))
    if not lsblk_bin:
        return targets

    try:
        res = subprocess.run(
            [lsblk_bin, "-dn", "-o", "PATH,TYPE"],
            capture_output=True,
            text=True,
            env=_c_locale_env(),
            timeout=SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return targets

    if res.returncode != 0:
        return targets

    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        dev_path, dev_type = parts[0], parts[1]
        if dev_type == "disk" and _is_physical_disk(dev_path) and dev_path not in seen:
            seen.add(dev_path)
            targets.append(DiskTarget(device=dev_path))

    return targets


def _detect_disk_type(data: dict[str, Any], target: DiskTarget) -> str:
    protocol = str(data.get("device", {}).get("protocol", "")).upper()
    dev_type = str(
        data.get("device", {}).get("type", "") or target.device_type or ""
    ).lower()
    if (
        protocol == "NVME"
        or "nvme" in dev_type
        or "nvme_smart_health_information_log" in data
    ):
        return "NVMe"

    rotation_rate = data.get("rotation_rate")
    if rotation_rate == 0:
        return "SATA SSD"
    if isinstance(rotation_rate, int) and rotation_rate > 0:
        return "HDD"

    model = str(data.get("model_name", "")).upper()
    if "SSD" in model or "SOLID" in model:
        return "SATA SSD"
    if "ata_smart_attributes" in data:
        return "HDD"
    return "Unknown"


def _parse_nvme_metrics(
    nvme_log: dict[str, Any],
    report: DiskReport,
) -> None:
    critical_warning = nvme_log.get("critical_warning")
    if isinstance(critical_warning, int):
        status = "critical" if critical_warning > 0 else "ok"
        suffix = "（存在告警）" if critical_warning else "（正常）"
        report.metrics.append(
            DiskMetric(
                name_zh="严重告警标志",
                name_en="critical_warning",
                display_value=f"0x{critical_warning:02x}{suffix}",
                status=status,
                raw_value=critical_warning,
            )
        )
        if critical_warning > 0:
            report.warnings.append(
                f"NVMe critical_warning 非零 (0x{critical_warning:02x})"
            )
            report.status = _upgrade_status(report.status, "critical")

    percentage_used = nvme_log.get("percentage_used")
    if isinstance(percentage_used, int):
        status = "ok"
        if percentage_used >= 95:
            status = "critical"
            report.warnings.append(
                f"NVMe 寿命已用 {percentage_used}%，接近或达到设计上限"
            )
        elif percentage_used >= 80:
            status = "warning"
            report.warnings.append(
                f"NVMe 寿命已用 {percentage_used}%，建议关注剩余寿命"
            )
        report.status = _upgrade_status(report.status, status)
        report.metrics.append(
            DiskMetric(
                name_zh="寿命使用百分比",
                name_en="percentage_used",
                display_value=f"{percentage_used}%",
                status=status,
                raw_value=percentage_used,
            )
        )

    avail_spare = nvme_log.get("available_spare")
    spare_thresh = nvme_log.get("available_spare_threshold")
    if isinstance(avail_spare, int):
        status = "ok"
        if isinstance(spare_thresh, int) and avail_spare <= spare_thresh:
            status = "critical"
            report.warnings.append(
                f"可用备用空间 {avail_spare}% 已低于或等于阈值 {spare_thresh}%"
            )
        elif avail_spare < 20:
            status = "warning"
            report.warnings.append(f"可用备用空间偏低（{avail_spare}%）")
        report.status = _upgrade_status(report.status, status)
        thresh_suffix = (
            f"（阈值 {spare_thresh}%）" if isinstance(spare_thresh, int) else ""
        )
        report.metrics.append(
            DiskMetric(
                name_zh="可用备用空间",
                name_en="available_spare",
                display_value=f"{avail_spare}%{thresh_suffix}",
                status=status,
                raw_value=avail_spare,
            )
        )

    # NVMe 规范中 1 Data Unit = 1000 * 512 字节 = 512,000 字节
    data_written = nvme_log.get("data_units_written")
    if isinstance(data_written, int):
        written_bytes = data_written * 512_000
        report.metrics.append(
            DiskMetric(
                name_zh="累计写入量",
                name_en="data_units_written",
                display_value=f"{format_bytes(written_bytes)} ({format_tib(written_bytes)})",
                raw_value=data_written,
            )
        )

    data_read = nvme_log.get("data_units_read")
    if isinstance(data_read, int):
        read_bytes = data_read * 512_000
        report.metrics.append(
            DiskMetric(
                name_zh="累计读取量",
                name_en="data_units_read",
                display_value=f"{format_bytes(read_bytes)} ({format_tib(read_bytes)})",
                raw_value=data_read,
            )
        )

    media_errors = nvme_log.get("media_errors")
    if isinstance(media_errors, int):
        status = "critical" if media_errors > 0 else "ok"
        if media_errors > 0:
            report.warnings.append(f"检测到 {media_errors} 次介质与数据完整性错误")
            report.status = _upgrade_status(report.status, "critical")
        report.metrics.append(
            DiskMetric(
                name_zh="介质完整性错误",
                name_en="media_errors",
                display_value=str(media_errors),
                status=status,
                raw_value=media_errors,
            )
        )


def _parse_ata_metrics(
    ata_table: list[dict[str, Any]],
    logical_block_size: int,
    report: DiskReport,
) -> None:
    for attr in ata_table:
        attr_id = attr.get("id")
        if not isinstance(attr_id, int) or attr_id not in ATA_KEY_ATTRIBUTES:
            continue

        name_en = str(attr.get("name", f"Attr_{attr_id}"))
        name_zh = ATA_KEY_ATTRIBUTES[attr_id]
        value = attr.get("value") if isinstance(attr.get("value"), int) else None
        worst = attr.get("worst") if isinstance(attr.get("worst"), int) else None
        thresh = attr.get("thresh") if isinstance(attr.get("thresh"), int) else None
        raw_obj = attr.get("raw") if isinstance(attr.get("raw"), dict) else {}
        raw_val = (
            raw_obj.get("value") if isinstance(raw_obj.get("value"), int) else None
        )
        raw_str = str(raw_obj.get("string", raw_val if raw_val is not None else "-"))

        status = "ok"
        display_value = raw_str

        if attr_id == 241 and raw_val is not None:
            est_bytes = raw_val * logical_block_size
            display_value = f"{raw_val:,}（按 {logical_block_size}B/LBA 估算约 {format_tib(est_bytes)}）"
        elif attr_id in CRITICAL_BAD_SECTOR_IDS and raw_val and raw_val > 0:
            status = "critical"
            report.warnings.append(
                f"{name_zh} ({name_en}) 原始值为 {raw_val}，存在坏道风险"
            )
        elif attr_id in WARNING_ERROR_IDS and raw_val and raw_val > 0:
            status = "warning"
            report.warnings.append(
                f"{name_zh} ({name_en}) 原始值为 {raw_val}，建议关注"
            )
        elif attr_id in WEAR_PERCENT_IDS and value is not None:
            if thresh is not None and thresh > 0 and value <= thresh:
                status = "critical"
                report.warnings.append(
                    f"{name_zh} 当前值 {value} 已低于或等于阈值 {thresh}"
                )
            elif value <= 20:
                status = "warning"
                report.warnings.append(f"{name_zh} 当前值偏低（{value}）")

        if thresh is not None and value is not None and thresh > 0 and value <= thresh:
            status = _upgrade_status(status, "critical")

        report.status = _upgrade_status(report.status, status)
        report.metrics.append(
            DiskMetric(
                name_zh=name_zh,
                name_en=name_en,
                display_value=display_value,
                status=status,
                attr_id=attr_id,
                value=value,
                worst=worst,
                thresh=thresh,
                raw_value=raw_val,
            )
        )


def parse_smartctl_json(
    data: dict[str, Any],
    target: DiskTarget,
    exit_code: int = 0,
) -> DiskReport:
    """将 smartctl -a -j 的 JSON 输出解析为结构化 DiskReport。"""
    report = DiskReport(
        device=target.device,
        disk_type=_detect_disk_type(data, target),
        model=str(data.get("model_name") or data.get("scsi_model_name") or "未知型号"),
        serial=str(data.get("serial_number") or "-"),
        exit_code=exit_code,
    )

    capacity = data.get("user_capacity")
    if isinstance(capacity, dict) and isinstance(capacity.get("bytes"), int):
        report.capacity_bytes = capacity["bytes"]

    temp = data.get("temperature")
    if isinstance(temp, dict) and isinstance(temp.get("current"), int):
        report.temperature_c = temp["current"]
        if report.temperature_c >= 65:
            report.warnings.append(f"硬盘温度过高（{report.temperature_c}℃）")
            report.status = _upgrade_status(report.status, "critical")
        elif report.temperature_c >= 55:
            report.warnings.append(f"硬盘温度偏高（{report.temperature_c}℃）")
            report.status = _upgrade_status(report.status, "warning")

    poh = data.get("power_on_time")
    if isinstance(poh, dict) and isinstance(poh.get("hours"), int):
        report.power_on_hours = poh["hours"]

    smart_status = data.get("smart_status")
    if isinstance(smart_status, dict) and isinstance(smart_status.get("passed"), bool):
        report.smart_passed = smart_status["passed"]
        if not report.smart_passed:
            report.warnings.append("SMART 整体健康自评测试未通过（FAILED）")
            report.status = _upgrade_status(report.status, "critical")

    # 记录 smartctl 自带消息
    smartctl_meta = data.get("smartctl")
    if isinstance(smartctl_meta, dict):
        for msg in smartctl_meta.get("messages", []):
            text = str(msg.get("string", "")).strip()
            severity = str(msg.get("severity", "")).lower()
            if text and severity in {"error", "warning"}:
                report.warnings.append(f"smartctl: {text}")

    # 解析退出码位掩码
    if exit_code & (1 << 0 | 1 << 1):
        report.status = _upgrade_status(report.status, "error")
    if exit_code & (1 << 3 | 1 << 4):
        report.status = _upgrade_status(report.status, "critical")
    elif exit_code & (1 << 5 | 1 << 6 | 1 << 7):
        report.status = _upgrade_status(report.status, "warning")

    for bit_msg in decode_smartctl_exit_code(exit_code):
        if bit_msg not in report.warnings:
            report.warnings.append(bit_msg)

    # 解析 NVMe 或 ATA 指标
    nvme_log = data.get("nvme_smart_health_information_log")
    if isinstance(nvme_log, dict):
        _parse_nvme_metrics(nvme_log, report)

    ata_attrs = data.get("ata_smart_attributes")
    if isinstance(ata_attrs, dict) and isinstance(ata_attrs.get("table"), list):
        logical_block_size = data.get("logical_block_size")
        sector_size = (
            logical_block_size
            if isinstance(logical_block_size, int) and logical_block_size > 0
            else 512
        )
        _parse_ata_metrics(ata_attrs["table"], sector_size, report)

    if report.smart_passed is None and not report.metrics:
        report.status = _upgrade_status(report.status, "error")
        if not report.warnings:
            report.warnings.append(
                "未获取到有效 SMART 信息（可能权限不足或设备不支持 SMART）"
            )

    return report


def inspect_disk(smartctl_bin: str, target: DiskTarget) -> DiskReport:
    """对单块硬盘执行 smartctl -a -j 并解析结果。"""
    cmd = [smartctl_bin, "-a", "-j"]
    if target.device_type:
        cmd.extend(["-d", target.device_type])
    cmd.append(target.device)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_c_locale_env(),
            timeout=SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return DiskReport(
            device=target.device,
            status="error",
            warnings=[f"执行 smartctl 超时（>{SUBPROCESS_TIMEOUT}s）"],
        )
    except OSError as exc:
        return DiskReport(
            device=target.device,
            status="error",
            warnings=[f"无法执行 smartctl: {exc}"],
        )

    if not proc.stdout.strip():
        err_msg = proc.stderr.strip() or f"smartctl 无输出（退出码 {proc.returncode}）"
        return DiskReport(
            device=target.device,
            status="error",
            exit_code=proc.returncode,
            warnings=[err_msg, *decode_smartctl_exit_code(proc.returncode)],
        )

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return DiskReport(
            device=target.device,
            status="error",
            exit_code=proc.returncode,
            warnings=[
                f"解析 smartctl JSON 失败（请确认 smartmontools >= 7.0）: {exc}",
                *decode_smartctl_exit_code(proc.returncode),
            ],
        )

    return parse_smartctl_json(payload, target, exit_code=proc.returncode)


def analyze_with_llm(
    reports: list[DiskReport],
    hostname: str,
    generated_at: datetime,
    model: str = DEFAULT_MODEL,
) -> tuple[str, float, str | None]:
    """调用 tools.llm.chat 生成自然语言分析报告，失败时优雅降级。"""
    summary_payload = {
        "hostname": hostname,
        "generated_at": generated_at.strftime("%Y-%m-%d %H:%M:%S"),
        "disk_count": len(reports),
        "disks": [r.to_llm_dict() for r in reports],
    }
    full_prompt = (
        f"{SMART_ANALYSIS_PROMPT}\n\n"
        f"以下是本次采集到的硬盘 SMART 结构化数据（JSON）：\n"
        f"{json.dumps(summary_payload, ensure_ascii=False, indent=2)}"
    )

    start = time.perf_counter()
    try:
        analysis = chat(full_prompt, model=model).strip()
        elapsed = time.perf_counter() - start
        if not analysis:
            return "", elapsed, "大模型返回内容为空"
        return analysis, elapsed, None
    except Exception as exc:
        elapsed = time.perf_counter() - start
        return "", elapsed, str(exc)


def _overall_status(reports: list[DiskReport]) -> str:
    status = "ok"
    for r in reports:
        status = _upgrade_status(status, r.status)
    return status


def _badge_html(status: str) -> str:
    label, fg, bg = STATUS_LABELS.get(status, STATUS_LABELS["error"])
    return (
        f'<span style="display:inline-block;padding:2px 10px;border-radius:999px;'
        f'font-size:12px;font-weight:600;color:{fg};background-color:{bg};">'
        f"{html.escape(label)}</span>"
    )


def _format_llm_html(analysis: str, llm_error: str | None) -> str:
    if llm_error:
        return (
            f'<div style="padding:12px 14px;border-radius:8px;background:#fef2f2;'
            f'border:1px solid #fecaca;color:#991b1b;font-size:13px;line-height:1.6;">'
            f"本次 AI 分析调用失败，仅展示原始 SMART 检测数据：{html.escape(llm_error)}"
            f"</div>"
        )

    blocks = [b.strip() for b in re.split(r"\n\s*\n", analysis) if b.strip()]
    parts: list[str] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if (
            len(lines) >= 2
            and len(lines[0]) <= 12
            and not lines[0].endswith(("。", "！", "？"))
        ):
            title = html.escape(lines[0])
            body = "<br>".join(html.escape(line) for line in lines[1:])
            parts.append(
                f'<div style="margin-bottom:14px;">'
                f'<div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:4px;">{title}</div>'
                f'<div style="font-size:13.5px;color:#334155;line-height:1.75;">{body}</div>'
                f"</div>"
            )
        else:
            body = "<br>".join(html.escape(line) for line in lines)
            parts.append(
                f'<p style="margin:0 0 12px 0;font-size:13.5px;color:#334155;line-height:1.75;">{body}</p>'
            )
    return "".join(parts)


def _render_disk_metrics_table(report: DiskReport) -> str:
    if not report.metrics:
        return (
            '<div style="padding:10px 12px;font-size:13px;color:#64748b;">'
            "暂无可展示的 SMART 关键指标。</div>"
        )

    is_ata = any(m.attr_id is not None for m in report.metrics)
    if is_ata:
        rows = []
        for m in report.metrics:
            row_bg = "#ffffff"
            if m.status == "critical":
                row_bg = "#fef2f2"
            elif m.status == "warning":
                row_bg = "#fffbeb"
            rows.append(
                f'<tr style="background:{row_bg};border-top:1px solid #e2e8f0;">'
                f'<td style="padding:8px 10px;font-family:monospace;color:#475569;">{m.attr_id if m.attr_id is not None else "-"}</td>'
                f'<td style="padding:8px 10px;color:#0f172a;font-weight:500;">{html.escape(m.name_zh)}'
                f'<div style="font-size:11px;color:#64748b;font-family:monospace;">{html.escape(m.name_en)}</div></td>'
                f'<td style="padding:8px 10px;font-family:monospace;text-align:right;">{m.value if m.value is not None else "-"}</td>'
                f'<td style="padding:8px 10px;font-family:monospace;text-align:right;">{m.worst if m.worst is not None else "-"}</td>'
                f'<td style="padding:8px 10px;font-family:monospace;text-align:right;">{m.thresh if m.thresh is not None else "-"}</td>'
                f'<td style="padding:8px 10px;font-family:monospace;color:#0f172a;">{html.escape(m.display_value)}</td>'
                f'<td style="padding:8px 10px;text-align:center;">{_badge_html(m.status)}</td>'
                f"</tr>"
            )
        return (
            '<table width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;font-size:12.5px;">'
            '<thead><tr style="background:#f8fafc;color:#475569;text-align:left;">'
            '<th style="padding:8px 10px;">ID</th>'
            '<th style="padding:8px 10px;">属性名称</th>'
            '<th style="padding:8px 10px;text-align:right;">当前值</th>'
            '<th style="padding:8px 10px;text-align:right;">最差值</th>'
            '<th style="padding:8px 10px;text-align:right;">临界值</th>'
            '<th style="padding:8px 10px;">原始数据</th>'
            '<th style="padding:8px 10px;text-align:center;">状态</th>'
            "</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )

    # NVMe 键值表格
    rows = []
    for m in report.metrics:
        row_bg = "#ffffff"
        if m.status == "critical":
            row_bg = "#fef2f2"
        elif m.status == "warning":
            row_bg = "#fffbeb"
        rows.append(
            f'<tr style="background:{row_bg};border-top:1px solid #e2e8f0;">'
            f'<td style="padding:8px 12px;color:#0f172a;font-weight:500;">{html.escape(m.name_zh)}'
            f'<span style="margin-left:6px;font-size:11px;color:#64748b;font-family:monospace;">({html.escape(m.name_en)})</span></td>'
            f'<td style="padding:8px 12px;font-family:monospace;color:#0f172a;">{html.escape(m.display_value)}</td>'
            f'<td style="padding:8px 12px;text-align:center;">{_badge_html(m.status)}</td>'
            f"</tr>"
        )
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;font-size:12.5px;">'
        '<thead><tr style="background:#f8fafc;color:#475569;text-align:left;">'
        '<th style="padding:8px 12px;">指标</th>'
        '<th style="padding:8px 12px;">数值</th>'
        '<th style="padding:8px 12px;text-align:center;">状态</th>'
        "</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def render_html_report(
    reports: list[DiskReport],
    llm_analysis: str,
    llm_elapsed: float,
    llm_error: str | None,
    hostname: str,
    generated_at: datetime,
    model: str = DEFAULT_MODEL,
) -> str:
    """使用固定模板生成包含 AI 分析与格式化 SMART 数据的 HTML 报表。"""
    overall = _overall_status(reports)
    total_cnt = len(reports)
    ok_cnt = sum(1 for r in reports if r.status == "ok")
    warn_cnt = sum(1 for r in reports if r.status in {"warning", "critical"})
    err_cnt = sum(1 for r in reports if r.status == "error")

    # 概览表行
    overview_rows = []
    for r in reports:
        smart_text = (
            "PASSED"
            if r.smart_passed is True
            else ("FAILED" if r.smart_passed is False else "未知")
        )
        temp_text = f"{r.temperature_c}℃" if r.temperature_c is not None else "-"
        overview_rows.append(
            '<tr style="border-top:1px solid #e2e8f0;">'
            f'<td style="padding:9px 10px;font-family:monospace;font-weight:600;color:#0f172a;">{html.escape(r.device)}</td>'
            f'<td style="padding:9px 10px;color:#334155;">{html.escape(r.disk_type)}</td>'
            f'<td style="padding:9px 10px;color:#334155;">{html.escape(r.model)}</td>'
            f'<td style="padding:9px 10px;font-family:monospace;color:#334155;">{html.escape(format_bytes(r.capacity_bytes))}</td>'
            f'<td style="padding:9px 10px;font-family:monospace;color:#334155;">{html.escape(temp_text)}</td>'
            f'<td style="padding:9px 10px;color:#334155;">{html.escape(format_hours(r.power_on_hours))}</td>'
            f'<td style="padding:9px 10px;font-family:monospace;color:#334155;">{smart_text}</td>'
            f'<td style="padding:9px 10px;text-align:center;">{_badge_html(r.status)}</td>'
            "</tr>"
        )

    # 逐盘详情卡片
    disk_cards = []
    for r in reports:
        warning_box = ""
        if r.warnings:
            items = "".join(f"<li>{html.escape(w)}</li>" for w in r.warnings)
            bg = "#fef2f2" if r.status == "critical" else "#fffbeb"
            border = "#fecaca" if r.status == "critical" else "#fde68a"
            color = "#991b1b" if r.status == "critical" else "#92400e"
            warning_box = (
                f'<div style="margin:10px 16px 0 16px;padding:10px 14px;border-radius:8px;'
                f'background:{bg};border:1px solid {border};color:{color};font-size:12.5px;line-height:1.6;">'
                f'<strong>告警 / 提示：</strong><ul style="margin:4px 0 0 18px;padding:0;">{items}</ul></div>'
            )

        temp_text = f"{r.temperature_c}℃" if r.temperature_c is not None else "-"
        disk_cards.append(
            '<div style="margin-top:16px;border:1px solid #e2e8f0;border-radius:10px;'
            'overflow:hidden;background:#ffffff;">'
            '<div style="padding:12px 16px;background:#f8fafc;border-bottom:1px solid #e2e8f0;">'
            '<table width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td><span style="font-family:monospace;font-size:15px;font-weight:700;color:#0f172a;">{html.escape(r.device)}</span>'
            f'<span style="margin-left:8px;font-size:12px;color:#475569;background:#e2e8f0;padding:2px 8px;border-radius:4px;">{html.escape(r.disk_type)}</span>'
            f'<div style="margin-top:4px;font-size:12px;color:#64748b;">型号：{html.escape(r.model)} · 序列号：{html.escape(r.serial)} · 容量：{html.escape(format_bytes(r.capacity_bytes))} · 温度：{html.escape(temp_text)} · 通电：{html.escape(format_hours(r.power_on_hours))}</div></td>'
            f'<td align="right" valign="top">{_badge_html(r.status)}</td>'
            "</tr></table></div>"
            f"{warning_box}"
            f'<div style="padding:12px 16px;">{_render_disk_metrics_table(r)}</div>'
            "</div>"
        )

    date_str = generated_at.strftime("%Y-%m-%d %H:%M:%S")
    llm_meta = f"模型：{html.escape(model)} · 耗时：{llm_elapsed:.2f}s"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>硬盘 SMART 健康巡检报告</title>
</head>
<body style="margin:0;padding:20px;background-color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#0f172a;">
  <div style="max-width:860px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
    <!-- Header -->
    <div style="padding:22px 24px;background:#0f172a;color:#ffffff;">
      <table width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td>
            <div style="font-size:20px;font-weight:700;letter-spacing:0.3px;">硬盘 SMART 健康巡检报告</div>
            <div style="margin-top:6px;font-size:12.5px;color:#cbd5e1;">主机：{html.escape(hostname)} · 生成时间：{html.escape(date_str)}</div>
          </td>
          <td align="right" valign="middle">{_badge_html(overall)}</td>
        </tr>
      </table>
    </div>

    <div style="padding:22px 24px;">
      <!-- Summary KPI Cards -->
      <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:10px 0;margin:0 -10px 20px -10px;">
        <tr>
          <td width="25%" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;text-align:center;">
            <div style="font-size:12px;color:#64748b;">检测硬盘总数</div>
            <div style="margin-top:4px;font-size:22px;font-weight:700;color:#0f172a;">{total_cnt}</div>
          </td>
          <td width="25%" style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;padding:12px 14px;text-align:center;">
            <div style="font-size:12px;color:#166534;">健康</div>
            <div style="margin-top:4px;font-size:22px;font-weight:700;color:#166534;">{ok_cnt}</div>
          </td>
          <td width="25%" style="background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:12px 14px;text-align:center;">
            <div style="font-size:12px;color:#92400e;">需关注 / 高风险</div>
            <div style="margin-top:4px;font-size:22px;font-weight:700;color:#b45309;">{warn_cnt}</div>
          </td>
          <td width="25%" style="background:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;padding:12px 14px;text-align:center;">
            <div style="font-size:12px;color:#475569;">采集异常</div>
            <div style="margin-top:4px;font-size:22px;font-weight:700;color:#475569;">{err_cnt}</div>
          </td>
        </tr>
      </table>

      <!-- AI Analysis Section -->
      <div style="margin-bottom:22px;border:1px solid #bfdbfe;border-radius:10px;background:#eff6ff;padding:16px 18px;">
        <div style="font-size:15px;font-weight:700;color:#1e3a8a;margin-bottom:10px;">AI 智能分析报告</div>
        {_format_llm_html(llm_analysis, llm_error)}
        <div style="margin-top:8px;padding-top:8px;border-top:1px solid #dbeafe;font-size:11.5px;color:#64748b;">{llm_meta}</div>
      </div>

      <!-- Overview Table -->
      <div style="margin-bottom:22px;">
        <div style="font-size:15px;font-weight:700;color:#0f172a;margin-bottom:10px;">硬盘健康总览</div>
        <div style="border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
          <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:12.5px;">
            <thead>
              <tr style="background:#f8fafc;color:#475569;text-align:left;">
                <th style="padding:9px 10px;">设备</th>
                <th style="padding:9px 10px;">类型</th>
                <th style="padding:9px 10px;">型号</th>
                <th style="padding:9px 10px;">容量</th>
                <th style="padding:9px 10px;">温度</th>
                <th style="padding:9px 10px;">通电时长</th>
                <th style="padding:9px 10px;">自评</th>
                <th style="padding:9px 10px;text-align:center;">状态</th>
              </tr>
            </thead>
            <tbody>
              {"".join(overview_rows)}
            </tbody>
          </table>
        </div>
      </div>

      <!-- Per-Disk Detail Cards -->
      <div>
        <div style="font-size:15px;font-weight:700;color:#0f172a;margin-bottom:4px;">逐盘 SMART 详细指标</div>
        {"".join(disk_cards)}
      </div>
    </div>

    <!-- Footer -->
    <div style="padding:14px 24px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:11.5px;color:#64748b;text-align:center;">
      本邮件由 Happy SMART 巡检任务自动生成 · 如发现采集异常，请确认定时任务具备读取磁盘 SMART 的权限（通常需 root 或 CAP_SYS_RAWIO）
    </div>
  </div>
</body>
</html>"""


def collect_all_disks() -> list[DiskReport]:
    """发现并采集所有物理硬盘的 SMART 状态。"""
    smartctl_bin = _find_binary("smartctl", ("/usr/sbin/smartctl", "/sbin/smartctl"))
    if not smartctl_bin:
        raise RuntimeError("未找到 smartctl 命令，请先安装 smartmontools")

    targets = discover_disks(smartctl_bin)
    if not targets:
        raise RuntimeError(
            "未发现任何物理硬盘设备，请检查权限（通常需 root）或 lsblk/smartctl 配置"
        )

    return [inspect_disk(smartctl_bin, target) for target in targets]


def main() -> None:
    now = datetime.now()
    hostname = socket.gethostname()
    reports = collect_all_disks()

    llm_analysis, llm_elapsed, llm_error = analyze_with_llm(
        reports=reports,
        hostname=hostname,
        generated_at=now,
        model=DEFAULT_MODEL,
    )

    html_content = render_html_report(
        reports=reports,
        llm_analysis=llm_analysis,
        llm_elapsed=llm_elapsed,
        llm_error=llm_error,
        hostname=hostname,
        generated_at=now,
        model=DEFAULT_MODEL,
    )

    overall_label = STATUS_LABELS[_overall_status(reports)][0]
    subject = f"硬盘状态月报[{now.strftime('%y%m%d')}] - {overall_label} ({hostname})"
    send_mail(subject, html_content)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_failure_mail("cron.SMART", exc)
        raise
