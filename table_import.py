from __future__ import annotations

import csv
from pathlib import Path
from typing import Any


HEADER_ALIASES = {
    "name": ("教室名称", "房间名称", "教室", "房间", "name", "room"),
    "controller_ip": ("中控IP", "中控ip", "中控地址", "controller_ip", "controller ip"),
    "ssh_host": ("交换机公网IP", "公网IP", "交换机地址", "ssh_host", "public ip"),
    "switch_count": ("交换机数量", "交换机数", "数量", "switch_count"),
    "enabled": ("启用监控", "启用", "enabled"),
    "auto_repair": ("自动补发", "补发", "auto_repair"),
}


def _normal(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _bool(value: Any, default: bool) -> bool:
    text = _normal(value).lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "y", "是", "启用", "开启"}:
        return True
    if text in {"0", "false", "no", "n", "否", "禁用", "关闭"}:
        return False
    raise ValueError(f"无法识别布尔值：{value}")


def _read_rows(path: Path) -> list[list[Any]]:
    if path.suffix.lower() == ".csv":
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                with path.open("r", encoding=encoding, newline="") as handle:
                    return list(csv.reader(handle))
            except UnicodeDecodeError:
                continue
        raise ValueError("CSV 编码无法识别，请保存为 UTF-8 或 GB18030")
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("仅支持 .xlsx、.xlsm 或 .csv 文件")
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("缺少 openpyxl，请重新运行 run.ps1 安装依赖") from exc
    workbook = load_workbook(path, read_only=True, data_only=True)
    sheet = workbook.active
    rows = [list(row) for row in sheet.iter_rows(values_only=True)]
    workbook.close()
    return rows


def _find_header(rows: list[list[Any]]) -> tuple[int, dict[str, int]]:
    for row_index, row in enumerate(rows[:20]):
        normalized = {_normal(value).replace(" ", "").lower(): index for index, value in enumerate(row)}
        mapping: dict[str, int] = {}
        for key, aliases in HEADER_ALIASES.items():
            for alias in aliases:
                candidate = alias.replace(" ", "").lower()
                if candidate in normalized:
                    mapping[key] = normalized[candidate]
                    break
        for switch_no in range(1, 5):
            for alias in (f"交换机{switch_no}端口", f"交换机{switch_no}", f"端口{switch_no}", f"switch{switch_no}_port"):
                candidate = alias.replace(" ", "").lower()
                if candidate in normalized:
                    mapping[f"port_{switch_no}"] = normalized[candidate]
                    break
        if {"name", "controller_ip", "ssh_host"}.issubset(mapping):
            return row_index, mapping
    raise ValueError("没有找到表头，至少需要：教室名称、中控IP、交换机公网IP")


def load_rooms(path_text: str) -> list[dict[str, Any]]:
    path = Path(path_text)
    rows = _read_rows(path)
    header_index, columns = _find_header(rows)
    result = []
    seen = set()
    for excel_row, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        def cell(key: str):
            index = columns.get(key)
            return row[index] if index is not None and index < len(row) else None

        name = _normal(cell("name"))
        controller_ip = _normal(cell("controller_ip"))
        ssh_host = _normal(cell("ssh_host"))
        if not name and not controller_ip and not ssh_host:
            continue
        if not name or not controller_ip or not ssh_host:
            raise ValueError(f"第 {excel_row} 行缺少教室名称、中控IP或交换机公网IP")
        if name in seen:
            raise ValueError(f"第 {excel_row} 行教室名称重复：{name}")
        seen.add(name)
        raw_count = cell("switch_count")
        count = int(raw_count) if _normal(raw_count) else sum(_normal(cell(f"port_{i}")) != "" for i in range(1, 5))
        if count not in {1, 2, 3, 4}:
            raise ValueError(f"第 {excel_row} 行交换机数量必须是 1～4")
        ports = []
        for switch_no in range(1, count + 1):
            raw_port = cell(f"port_{switch_no}")
            if not _normal(raw_port):
                raise ValueError(f"第 {excel_row} 行缺少交换机{switch_no}端口")
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError(f"第 {excel_row} 行端口超出 1～65535：{port}")
            ports.append(port)
        if len(set(ports)) != len(ports):
            raise ValueError(f"第 {excel_row} 行交换机端口重复")
        result.append({
            "name": name,
            "controller_ip": controller_ip,
            "mqtt_topic": f"Avtronsys/{controller_ip}/device_push",
            "ssh_host": ssh_host,
            "enabled": _bool(cell("enabled"), True),
            "auto_repair": _bool(cell("auto_repair"), True),
            "switches": [
                {"name": f"交换机{index + 1}", "port": port, "physical_ports": 24}
                for index, port in enumerate(ports)
            ],
        })
    if not result:
        raise ValueError("表格中没有可导入的教室数据")
    return result
