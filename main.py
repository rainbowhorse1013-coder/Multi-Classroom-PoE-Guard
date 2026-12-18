from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
import paramiko

DATA_FILE_LOCK = threading.RLock()


class ClassroomLogHandler(logging.Handler):
    """Write room-attributed records separately and keep a MQTT-only public event log."""

    ROOM_RE = re.compile(r"^\[([^\]]+)\]")

    def __init__(self, base_dir: Path):
        super().__init__()
        self.base_dir = base_dir / "logs"
        self.room_dir = self.base_dir / "rooms"
        self.room_dir.mkdir(parents=True, exist_ok=True)
        self.public_path = self.base_dir / "public-mqtt.log"
        self._files: dict[str, Any] = {}
        self._write_lock = threading.RLock()

    @staticmethod
    def _safe_name(value: str) -> str:
        return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_.-]", "_", value)

    def _room_from_record(self, record: logging.LogRecord) -> str:
        room = str(getattr(record, "room", "") or "")
        if room:
            return room
        match = self.ROOM_RE.match(record.getMessage())
        if match:
            return match.group(1)
        thread_name = record.threadName
        for prefix in ("transition-", "pending-off-", "room-"):
            if thread_name.startswith(prefix):
                value = thread_name[len(prefix):]
                if prefix == "transition-":
                    value = value.rsplit("-", 1)[0]
                return value
        return ""

    def emit(self, record: logging.LogRecord):
        try:
            line = self.format(record) + "\n"
            room = self._room_from_record(record)
            with self._write_lock:
                if room:
                    key = self._safe_name(room)
                    handle = self._files.get(key)
                    if handle is None:
                        handle = (self.room_dir / f"{key}.log").open("a", encoding="utf-8")
                        self._files[key] = handle
                    handle.write(line)
                    handle.flush()
                if getattr(record, "public_event", False):
                    with self.public_path.open("a", encoding="utf-8") as handle:
                        handle.write(line)
        except Exception:
            self.handleError(record)


@dataclass
class SwitchState:
    name: str
    mapped_port: int
    physical_ports: int
    reachable: bool
    enabled_ports: int = 0
    on_ports: int = 0
    used_watts: float = 0.0
    pse_state: str = "Unknown"
    error: str = ""
    sampled_at: float = 0.0


class EventDetector:
    def __init__(self, control_ids: set[int], minimum: int, window: float, cooldown: float):
        self.control_ids = control_ids
        self.minimum = minimum
        self.window = window
        self.cooldown = cooldown
        self.events: dict[str, deque[tuple[float, int]]] = defaultdict(deque)
        self.last_trigger: dict[str, float] = {"on": float("-inf"), "off": float("-inf")}
        self.lock = DATA_FILE_LOCK

    def feed(self, device_id: int, value: str, now: float | None = None) -> str | None:
        if device_id not in self.control_ids or value not in {"0", "1"}:
            return None
        direction = "on" if value == "1" else "off"
        current = now if now is not None else time.monotonic()
        with self.lock:
            queue = self.events[direction]
            queue.append((current, device_id))
            while queue and current - queue[0][0] > self.window:
                queue.popleft()
            distinct = {item_id for _, item_id in queue}
            if len(distinct) >= self.minimum and current - self.last_trigger[direction] >= self.cooldown:
                self.last_trigger[direction] = current
                self.events["on"].clear()
                self.events["off"].clear()
                return direction
        return None


class WeComNotifier:
    def __init__(self, config: dict[str, Any]):
        self.config = config

    def send(self, text: str, wait: bool = False) -> bool | None:
        if not self.config.get("enabled") or not self.config.get("wecom_webhook"):
            return False

        def worker():
            try:
                body = json.dumps(
                    {"msgtype": "text", "text": {"content": text}}, ensure_ascii=False
                ).encode("utf-8")
                request = urllib.request.Request(
                    self.config["wecom_webhook"], data=body,
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    response_text = response.read().decode("utf-8", errors="replace")
                result = json.loads(response_text)
                if result.get("errcode") == 0:
                    logging.info("企业微信通知发送成功")
                    return True
                else:
                    logging.error("企业微信通知被拒绝：%s", response_text[:300])
                    return False
            except Exception as exc:
                logging.error("企业微信通知发送失败：%s", exc)
                return False

        if wait:
            return worker()
        threading.Thread(target=worker, daemon=True, name="wecom-notify").start()
        return None


class DailyFaultReporter:
    def __init__(self, guard: "Guard"):
        self.guard = guard
        self.config = guard.config.get("notify", {})
        self.data_dir = Path(__file__).resolve().parent / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.data_dir / "suspected_faults.json"
        self.state_path = self.data_dir / "daily_report_state.json"
        self.lock = threading.Lock()

    @staticmethod
    def _read_json(path: Path, default):
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return default

    @staticmethod
    def _write_json(path: Path, value):
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)

    def record_fault(self, switch: SwitchState, direction: str) -> str | None:
        if direction != "on":
            return None
        event_id = f"{int(time.time() * 1000)}-{switch.name}"
        event = {
            "id": event_id,
            "detected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "room": self.guard.config["room"],
            "switch": switch.name,
            "public_ip": self.guard.config["ssh"]["host"],
            "mapped_port": switch.mapped_port,
            "enabled_ports_when_detected": switch.enabled_ports,
            "physical_ports": switch.physical_ports,
            "repair_result": "pending",
        }
        with self.lock:
            events = self._read_json(self.events_path, [])
            events.append(event)
            self._write_json(self.events_path, events)
        logging.warning("已记录上课疑似故障，纳入次日 08:00 日报：%s(%s)", switch.name, switch.mapped_port)
        return event_id

    def update_repair_result(self, event_id: str | None, result: str):
        if not event_id:
            return
        with self.lock:
            events = self._read_json(self.events_path, [])
            for event in events:
                if event.get("id") == event_id:
                    event["repair_result"] = result
                    event["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                    break
            self._write_json(self.events_path, events)

    def _build_message(self, report_date: str, events: list[dict[str, Any]]) -> str:
        if not events:
            return (
                f"【交换机上课故障日报】\n日期：{report_date}\n"
                f"结果：昨日未发现疑似交换机上课故障\n发送时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"
            )
        result_names = {"success": "自动补发成功", "failure": "自动补发失败", "pending": "结果待确认"}
        lines = [
            "【交换机上课故障日报】",
            f"日期：{report_date}",
            f"疑似故障：{len(events)} 条",
            "",
        ]
        for index, event in enumerate(events, 1):
            detected = event.get("detected_at", "").replace("T", " ")
            if "+" in detected:
                detected = detected.split("+")[0]
            lines.extend([
                f"{index}. {event.get('room')} / {event.get('switch')}",
                f"   公网：{event.get('public_ip')}:{event.get('mapped_port')}",
                f"   时间：{detected}",
                f"   状态：{result_names.get(event.get('repair_result'), event.get('repair_result'))}",
            ])
        return "\n".join(lines)

    def _send_due_report(self):
        now = datetime.now().astimezone()
        hour_text, minute_text = self.config.get("daily_report_time", "08:00").split(":", 1)
        due_today = now.replace(hour=int(hour_text), minute=int(minute_text), second=0, microsecond=0)
        if now < due_today:
            return
        state = self._read_json(self.state_path, {})
        today = now.date().isoformat()
        if state.get("last_report_day") == today:
            return
        target_date = now.date() - timedelta(days=1) if self.config.get("daily_report_previous_day", True) else now.date()
        report_date = target_date.isoformat()
        with self.lock:
            events = self._read_json(self.events_path, [])
        selected = [event for event in events if str(event.get("detected_at", ""))[:10] == report_date]
        if selected or self.config.get("daily_report_send_when_empty", True):
            if not self.guard.notifier.send(self._build_message(report_date, selected), wait=True):
                raise RuntimeError("企业微信日报发送失败")
            logging.info("已提交交换机故障日报：日期=%s，疑似故障=%s", report_date, len(selected))
        self._write_json(self.state_path, {"last_report_day": today, "report_date": report_date})

    def run(self):
        while not self.guard.stop_event.is_set():
            try:
                if self.config.get("enabled") and self.config.get("daily_fault_report", True):
                    self._send_due_report()
            except Exception:
                logging.exception("生成或发送交换机故障日报失败，将在下一轮重试")
            self.guard.stop_event.wait(20)


class ServiceWatchdog:
    def __init__(self, guard: "Guard"):
        self.guard = guard
        self.config = guard.config.get("service_watchdog", {})
        self.states = {"mqtt": "UNKNOWN", "api": "UNKNOWN"}
        self.fail_counts = {"mqtt": 0, "api": 0}
        self.fail_since = {"mqtt": None, "api": None}
        self.last_details = {"mqtt": "尚未检测", "api": "尚未检测"}
        self.last_checked_at = {"mqtt": 0.0, "api": 0.0}

    @staticmethod
    def _local_network_available() -> bool:
        try:
            connection = socket.create_connection(("223.5.5.5", 53), timeout=2)
            connection.close()
            return True
        except Exception:
            try:
                socket.gethostbyname("www.baidu.com")
                return True
            except Exception:
                return False

    def _check_mqtt(self) -> tuple[bool, str]:
        cfg = self.guard.config["mqtt"]
        timeout = self.config.get("mqtt_timeout_seconds", 5)
        connected = threading.Event()
        subscribed = threading.Event()
        result = {"code": None, "subscribe_error": ""}
        probe = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"poe-guard-health-{os.getpid()}")
        probe.username_pw_set(cfg["username"], self.guard.mqtt_password)

        def on_connect(client, userdata, flags, reason_code, properties):
            result["code"] = reason_code
            if reason_code == 0:
                client.subscribe(cfg["topic"], qos=0)
            else:
                subscribed.set()
            connected.set()

        def on_subscribe(client, userdata, mid, reason_codes, properties):
            failures = [str(code) for code in reason_codes if getattr(code, "is_failure", False)]
            if failures:
                result["subscribe_error"] = ", ".join(failures)
            subscribed.set()

        probe.on_connect = on_connect
        probe.on_subscribe = on_subscribe
        try:
            probe.connect(cfg["host"], cfg["port"], keepalive=15)
            probe.loop_start()
            if not connected.wait(timeout):
                return False, "MQTT CONNACK 超时"
            if result["code"] != 0:
                return False, f"MQTT CONNACK={result['code']}"
            if not subscribed.wait(timeout):
                return False, "MQTT SUBACK 超时"
            if result["subscribe_error"]:
                return False, f"MQTT 订阅被拒绝：{result['subscribe_error']}"
            return True, f"登录及订阅成功：{cfg['topic']}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            try:
                probe.loop_stop()
                probe.disconnect()
            except Exception:
                pass

    def _check_api(self) -> tuple[bool, str]:
        try:
            request = urllib.request.Request(self.config["api_url"], method="GET")
            with urllib.request.urlopen(
                request, timeout=self.config.get("api_timeout_seconds", 5)
            ) as response:
                status = response.status
                response_text = response.read().decode("utf-8", errors="replace")
            expected = self.config.get("api_expected_text", "OK")
            if status == 200 and response_text.strip() == expected:
                return True, "OK"
            return False, f"HTTP {status}, body={response_text[:80]!r}"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _update(self, key: str, ok: bool, detail: str):
        label = "MQTT Broker" if key == "mqtt" else "试剂柜 API"
        self.last_details[key] = detail
        self.last_checked_at[key] = time.time()
        if ok:
            if self.states[key] == "OFFLINE":
                logging.info("%s 已恢复：%s", label, detail)
                recovery_key = "mqtt_recovery" if key == "mqtt" else "api_recovery"
                if self.guard.config["notify"].get(recovery_key, False):
                    self.guard.notifier.send(
                        f"【服务恢复】\n服务：{label}\n状态：已恢复正常\n房间监控：{self.guard.config['room']}\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"
                    )
            self.states[key] = "ONLINE"
            self.fail_counts[key] = 0
            self.fail_since[key] = None
            return
        now = time.monotonic()
        if self.fail_since[key] is None:
            self.fail_since[key] = now
        self.fail_counts[key] += 1
        elapsed = int(now - self.fail_since[key])
        threshold_key = "mqtt_alert_after_seconds" if key == "mqtt" else "api_alert_after_seconds"
        alert_threshold = self.config.get(threshold_key, 60)
        threshold_reached = elapsed >= alert_threshold
        logging.warning(
            "%s 健康检查失败，已连续 %s 秒（告警阈值 %s 秒）：%s",
            label, elapsed, alert_threshold, detail,
        )
        if self.states[key] != "OFFLINE" and threshold_reached:
            self.states[key] = "OFFLINE"
            logging.error("%s 状态切换为 OFFLINE", label)
            alarm_key = "mqtt_alarm" if key == "mqtt" else "api_alarm"
            if self.guard.config["notify"].get(alarm_key, False):
                alarm_title = "MQTT 监听异常" if key == "mqtt" else "服务异常"
                self.guard.notifier.send(
                    f"【{alarm_title}】\n服务：{label}\n状态：持续离线\n持续时间：至少 {elapsed} 秒\n连续失败：{self.fail_counts[key]} 次\n原因：{detail}\n房间监控：{self.guard.config['room']}\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"
                )

    def run(self):
        interval = self.config.get("check_interval_seconds", 10)
        while not self.guard.stop_event.is_set():
            if not self._local_network_available():
                logging.warning("本机网络不可用，暂停 MQTT/API 离线判定")
            else:
                mqtt_ok, mqtt_detail = self._check_mqtt()
                self._update("mqtt", mqtt_ok, mqtt_detail)
                if self.config.get("api_enabled", True):
                    api_ok, api_detail = self._check_api()
                    self._update("api", api_ok, api_detail)
                else:
                    self.states["api"] = "DISABLED"
                    self.fail_counts["api"] = 0
                    self.fail_since["api"] = None
                    self.last_details["api"] = "已手动关闭监控"
                    self.last_checked_at["api"] = time.time()
            self.guard.stop_event.wait(interval)


class H3CClient:
    SUMMARY_RE = re.compile(
        r"On State Ports:\s*(\d+);\s*Used:\s*([\d.]+)\(W\);\s*Remaining:\s*([\d.]+)\(W\)"
    )
    INTERFACE_RE = re.compile(
        r"^\s*GE\d+/\d+/(\d+)\s+(Enabled|Disabled)\s+\S+\s+([\d.]+)\s+(\S+)", re.M
    )
    PSE_RE = re.compile(r"\n\s*\d+\s+\d+\s+\d+\s+\d+\s+[\d.]+\s+(On|Off)\s+")

    def __init__(self, config: dict[str, Any], password: str):
        self.config = config
        self.password = password
        self.sessions: dict[int, tuple[paramiko.SSHClient, paramiko.Channel]] = {}
        self.session_locks: dict[int, threading.Lock] = defaultdict(threading.Lock)

    @staticmethod
    def _drain(channel: paramiko.Channel, idle: float = 0.5, maximum: float = 8.0) -> str:
        chunks: list[str] = []
        started = last = time.monotonic()
        while time.monotonic() - started < maximum:
            if channel.recv_ready():
                chunks.append(channel.recv(65535).decode("utf-8", errors="replace"))
                last = time.monotonic()
            elif time.monotonic() - last >= idle:
                break
            else:
                time.sleep(0.04)
        return "".join(chunks)

    def _connect(self, mapped_port: int) -> tuple[paramiko.SSHClient, paramiko.Channel]:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            self.config["host"],
            port=mapped_port,
            username=self.config["username"],
            password=self.password,
            timeout=self.config.get("connect_timeout_seconds", 6),
            auth_timeout=self.config.get("connect_timeout_seconds", 6),
            banner_timeout=self.config.get("connect_timeout_seconds", 6),
            allow_agent=False,
            look_for_keys=False,
        )
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(15)
        channel = client.invoke_shell(width=200, height=1000)
        time.sleep(0.8)
        self._drain(channel)
        channel.send("screen-length disable\n")
        time.sleep(0.25)
        self._drain(channel, idle=0.25)
        return client, channel

    def _get_session(self, mapped_port: int) -> tuple[paramiko.SSHClient, paramiko.Channel]:
        existing = self.sessions.get(mapped_port)
        if existing:
            client, channel = existing
            transport = client.get_transport()
            if transport and transport.is_active() and not channel.closed:
                return client, channel
            self._drop_session(mapped_port)
        session = self._connect(mapped_port)
        self.sessions[mapped_port] = session
        return session

    def _drop_session(self, mapped_port: int):
        existing = self.sessions.pop(mapped_port, None)
        if existing:
            try:
                existing[0].close()
            except Exception:
                pass

    def close_all(self):
        for mapped_port in list(self.sessions):
            self._drop_session(mapped_port)

    def _run_command(self, channel: paramiko.Channel, command: str, marker: str | None = None) -> str:
        timeout = self.config.get("command_timeout_seconds", 8)
        previous_timeout = channel.gettimeout()
        deadline = time.monotonic() + timeout
        chunks: list[str] = []
        last_data = time.monotonic()
        try:
            channel.settimeout(timeout)
            channel.sendall(command + "\n")
            while time.monotonic() < deadline:
                if channel.recv_ready():
                    data = channel.recv(65535)
                    if not data:
                        raise ConnectionError("SSH 通道已关闭")
                    chunks.append(data.decode("utf-8", errors="replace"))
                    last_data = time.monotonic()
                else:
                    output = "".join(chunks)
                    complete = marker in output if marker else bool(
                        re.search(r"(?:^|[\r\n])<[^<>\r\n]+>\s*$", output)
                    )
                    if complete and time.monotonic() - last_data >= 0.2:
                        return output
                    if channel.closed:
                        raise ConnectionError("SSH 通道已关闭")
                    time.sleep(0.03)
        except TimeoutError as exc:
            raise TimeoutError(f"SSH 命令发送超时（{timeout} 秒）") from exc
        finally:
            channel.settimeout(previous_timeout)
        raise TimeoutError(f"SSH 命令回显超时（{timeout} 秒，未确认执行结果）")

    def inspect(self, switch: dict[str, Any]) -> SwitchState:
        with self.session_locks[switch["port"]]:
            last_state = SwitchState(switch["name"], switch["port"], switch["physical_ports"], False)
            for attempt in range(2):
                state = SwitchState(switch["name"], switch["port"], switch["physical_ports"], False)
                try:
                    _, channel = self._get_session(switch["port"])
                    output = self._run_command(channel, "display poe interface", marker="On State Ports:")
                    rows = self.INTERFACE_RE.findall(output)
                    state.enabled_ports = sum(status == "Enabled" for _, status, _, _ in rows)
                    summary = self.SUMMARY_RE.search(output)
                    if summary:
                        state.on_ports = int(summary.group(1))
                        state.used_watts = float(summary.group(2))
                    state.pse_state = "On" if state.enabled_ports else "Off"
                    state.reachable = len(rows) == switch["physical_ports"] and summary is not None
                    state.sampled_at = time.monotonic()
                    if state.reachable:
                        return state
                    state.error = f"PoE 输出不完整：解析到 {len(rows)}/{switch['physical_ports']} 个端口"
                    self._drop_session(switch["port"])
                except Exception as exc:
                    state.error = f"{type(exc).__name__}: {exc}"
                    self._drop_session(switch["port"])
                last_state = state
                if attempt == 0:
                    time.sleep(0.5)
            return last_state

    def set_poe(self, switch: dict[str, Any], turn_on: bool) -> tuple[bool, str]:
        command = "poe enable" if turn_on else "undo poe enable"
        with self.session_locks[switch["port"]]:
            try:
                _, channel = self._get_session(switch["port"])
                lines = ["system-view"]
                for physical_port in range(1, switch["physical_ports"] + 1):
                    lines += [f"interface GigabitEthernet 1/0/{physical_port}", command, "quit"]
                lines += ["return"]
                output = self._run_command(channel, "\n".join(lines))
                errors = ("Unrecognized command", "Error", "Failed")
                if any(marker in output for marker in errors):
                    return False, "交换机返回命令错误"
                return True, "命令已发送"
            except Exception as exc:
                self._drop_session(switch["port"])
                return False, f"{type(exc).__name__}: {exc}"


class Guard:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        mqtt_password = os.environ.get(config["mqtt"]["password_env"], "")
        ssh_password = os.environ.get(config["ssh"]["password_env"], "")
        if not mqtt_password or not ssh_password:
            missing = [
                name
                for name, value in ((config["mqtt"]["password_env"], mqtt_password),
                                    (config["ssh"]["password_env"], ssh_password))
                if not value
            ]
            raise RuntimeError("缺少环境变量：" + ", ".join(missing))
        self.mqtt_password = mqtt_password
        self.h3c = H3CClient(config["ssh"], ssh_password)
        self.notifier = WeComNotifier(config.get("notify", {}))
        self.daily_reporter = DailyFaultReporter(self)
        self.service_watchdog = ServiceWatchdog(self)
        detection = config["detection"]
        self.detector = EventDetector(
            set(detection["control_device_ids"]),
            detection["minimum_distinct_ids"],
            detection["event_window_seconds"],
            detection["event_cooldown_seconds"],
        )
        self.stop_event = threading.Event()
        self.action_lock = threading.Lock()
        self.transition_lock = threading.Lock()
        self.transition_generation = 0
        self.latest_transition = ""
        self.state_lock = threading.Lock()
        self.state_cache: dict[str, SwitchState] = {}
        self.last_state_signature: dict[str, tuple[Any, ...]] = {}
        self.watchdog_thread: threading.Thread | None = None
        self.daily_report_thread: threading.Thread | None = None
        self.last_poll_wall_time = 0.0
        self.last_poll_duration = 0.0
        self.last_poll_reachable = 0
        self.poll_cycles = 0
        self.polling_active = False
        self.polling_reason = ""
        self.last_event_direction = ""
        self.last_event_at = 0.0
        self.last_event_summary = "尚无事件记录"
        safe_room = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_.-]", "_", config["room"])
        self.pending_off_path = Path(__file__).resolve().parent / "data" / f"pending-off-{safe_room}.json"
        self.pending_off_lock = threading.RLock()
        self.pending_off_switches: set[str] = set()
        self.pending_off_confirmations: dict[str, int] = defaultdict(int)
        self.pending_off_created_at = 0.0
        self.pending_off_thread: threading.Thread | None = None
        self._load_pending_off()
        client_suffix = re.sub(r"[^A-Za-z0-9_-]", "-", config["controller_ip"])
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"poe-guard-{client_suffix}-{os.getpid()}")
        self.client.username_pw_set(config["mqtt"]["username"], mqtt_password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code != 0:
            logging.error("MQTT 连接失败：%s", reason_code)
            return
        logging.info("[%s] MQTT 已连接：%s:%s", self.config["room"], self.config["mqtt"]["host"], self.config["mqtt"]["port"])
        client.subscribe(self.config["mqtt"]["topic"], qos=0)

    @staticmethod
    def _on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
        if reason_code != 0:
            logging.warning("MQTT 意外断开，将自动重连：%s", reason_code)

    @staticmethod
    def _on_subscribe(client, userdata, mid, reason_codes, properties):
        logging.info("MQTT 订阅确认：%s", [str(code) for code in reason_codes])

    def _on_message(self, client, userdata, message):
        try:
            payload = json.loads(message.payload.decode("utf-8"))
            if payload.get("event") != "device_push":
                return
            devices = payload.get("data", {}).get("body", {}).get("devices", [])
            for device in devices:
                direction = self.detector.feed(int(device["id"]), str(device["value"]))
                if direction:
                    label = "上课" if direction == "on" else "下课"
                    logging.info(
                        "[%s] MQTT 识别到%s序列",
                        self.config["room"], label,
                        extra={"room": self.config["room"], "public_event": True},
                    )
                    with self.transition_lock:
                        self.transition_generation += 1
                        generation = self.transition_generation
                        self.latest_transition = direction
                    if direction == "on":
                        self.cancel_pending_off("收到更新的上课事件")
                    else:
                        self._create_pending_off()
                    threading.Thread(
                        target=self._handle_transition,
                        args=(direction, generation),
                        daemon=True,
                        name=f"transition-{self.config['room']}-{direction}",
                    ).start()
        except Exception:
            logging.exception("MQTT 消息解析失败，topic=%s", message.topic)

    def inspect_all(self) -> list[SwitchState]:
        switches = self.config["switches"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(switches)) as pool:
            return list(pool.map(self.h3c.inspect, switches))

    def _load_pending_off(self):
        try:
            if not self.pending_off_path.exists():
                return
            payload = json.loads(self.pending_off_path.read_text(encoding="utf-8"))
            self.pending_off_switches = set(payload.get("switches", []))
            self.pending_off_created_at = float(payload.get("created_at", time.time()))
        except Exception as exc:
            logging.error("[%s] 恢复待关闭任务失败：%s", self.config["room"], exc)

    def _save_pending_off(self):
        self.pending_off_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.pending_off_switches:
            self.pending_off_path.unlink(missing_ok=True)
            return
        payload = {
            "room": self.config["room"],
            "created_at": self.pending_off_created_at or time.time(),
            "switches": sorted(self.pending_off_switches),
            "updated_at": time.time(),
        }
        temp_path = self.pending_off_path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(self.pending_off_path)

    def _create_pending_off(self):
        with self.pending_off_lock:
            self.pending_off_switches = {item["name"] for item in self.config["switches"]}
            self.pending_off_confirmations.clear()
            self.pending_off_created_at = time.time()
            self._save_pending_off()
        logging.info("[%s] 已建立逐交换机待关闭任务，可跨服务重启恢复", self.config["room"])

    def _complete_pending_switch(self, switch_name: str):
        with self.pending_off_lock:
            self.pending_off_switches.discard(switch_name)
            self.pending_off_confirmations.pop(switch_name, None)
            self._save_pending_off()

    def cancel_pending_off(self, reason: str):
        with self.pending_off_lock:
            if not self.pending_off_switches:
                return
            names = sorted(self.pending_off_switches)
            self.pending_off_switches.clear()
            self.pending_off_confirmations.clear()
            self._save_pending_off()
        logging.warning("[%s] 已取消待关闭任务（%s）：%s", self.config["room"], reason, names)

    def _transition_is_current(self, direction: str, generation: int) -> bool:
        with self.transition_lock:
            return generation == self.transition_generation and direction == self.latest_transition

    def _start_pending_off_worker(self):
        with self.pending_off_lock:
            if not self.pending_off_switches:
                return
            if self.pending_off_thread and self.pending_off_thread.is_alive():
                return
            self.pending_off_thread = threading.Thread(
                target=self._pending_off_worker,
                daemon=True,
                name=f"pending-off-{self.config['room']}",
            )
            self.pending_off_thread.start()

    def _pending_off_worker(self):
        settings = self.config["detection"]
        intervals = settings.get("off_retry_backoff_seconds", [3, 10, 30, 60])
        slow_interval = settings.get("off_retry_slow_interval_seconds", 300)
        alert_after = settings.get("off_retry_alert_after_seconds", 1800)
        cycle = 0
        alerted = False
        logging.warning("[%s] 后台防漏关任务启动，待确认=%s", self.config["room"], sorted(self.pending_off_switches))
        while not self.stop_event.is_set():
            with self.pending_off_lock:
                pending = set(self.pending_off_switches)
            if not pending:
                logging.info("[%s] 后台防漏关任务完成", self.config["room"])
                return
            with self.transition_lock:
                if self.latest_transition == "on":
                    return
            if not self.action_lock.acquire(timeout=1):
                self.stop_event.wait(1)
                continue
            try:
                switch_by_name = {item["name"]: item for item in self.config["switches"]}
                for name in sorted(pending):
                    with self.transition_lock:
                        if self.latest_transition == "on":
                            return
                    with self.pending_off_lock:
                        if name not in self.pending_off_switches:
                            continue
                    switch = switch_by_name.get(name)
                    if not switch:
                        self._complete_pending_switch(name)
                        continue
                    state = self.h3c.inspect(switch)
                    self._log_states([state])
                    if not state.reachable:
                        self.pending_off_confirmations[name] = 0
                        continue
                    if not self._reached_target(state, "off"):
                        self.pending_off_confirmations[name] = 0
                        if not self.config.get("auto_repair", True):
                            logging.warning("[%s] %s 仍未关闭，但 auto_repair=false", self.config["room"], name)
                            continue
                        with self.transition_lock:
                            if self.latest_transition == "on":
                                return
                        ok, detail = self.h3c.set_poe(switch, False)
                        logging.warning("[%s] 防漏关补发 %s：%s - %s", self.config["room"], name, "成功" if ok else "失败", detail)
                        continue
                    self.pending_off_confirmations[name] += 1
                    required = settings.get("off_stable_confirmations", 3)
                    logging.info(
                        "[%s] %s 后台完全关闭确认 %s/%s",
                        self.config["room"], name, self.pending_off_confirmations[name], required,
                    )
                    if self.pending_off_confirmations[name] >= required:
                        self._complete_pending_switch(name)
            finally:
                self.action_lock.release()
            elapsed = time.time() - self.pending_off_created_at
            if elapsed >= alert_after and not alerted:
                alerted = True
                remaining = sorted(self.pending_off_switches)
                logging.error("[%s] 防漏关超过 %s 秒仍未完成：%s；将继续低频重试", self.config["room"], alert_after, remaining)
                self.notifier.send(
                    f"【PoE 下课关闭未完成】\n房间：{self.config['room']}\n待处理：{'、'.join(remaining)}\n原因：交换机不可达或端口仍未完全关闭\n系统将继续重试"
                )
            delay = intervals[min(cycle, len(intervals) - 1)] if cycle < len(intervals) else slow_interval
            cycle += 1
            self.stop_event.wait(max(1, float(delay)))

    def manual_poll_once(self) -> list[SwitchState]:
        """Run one read-only poll while the MQTT guard remains online."""
        if not self.action_lock.acquire(blocking=False):
            raise RuntimeError("该教室正在处理上下课事件，请等待本轮事件轮询结束后再测试")
        try:
            self.polling_active = True
            self.polling_reason = "manual"
            logging.info("[%s] 开始人工单次测试轮询（只读，不补发）", self.config["room"])
            started = time.monotonic()
            states = self.inspect_all()
            duration = time.monotonic() - started
            reachable_count = sum(state.reachable for state in states)
            with self.state_lock:
                for state in states:
                    self.state_cache[state.name] = state
                self.last_poll_wall_time = time.time()
                self.last_poll_duration = duration
                self.last_poll_reachable = reachable_count
                self.poll_cycles += 1
            self._log_states(states)
            logging.info(
                "[%s] 人工测试轮询完成：%s/%s 台可达，耗时 %.2f 秒",
                self.config["room"], reachable_count, len(states), duration,
            )
            return states
        finally:
            self.polling_active = False
            self.polling_reason = ""
            self.action_lock.release()

    def _cached_states(self) -> list[SwitchState]:
        stale_after = self.config["detection"].get("state_stale_seconds", 8)
        now = time.monotonic()
        with self.state_lock:
            states = [self.state_cache.get(item["name"]) for item in self.config["switches"]]
        result: list[SwitchState] = []
        for item, state in zip(self.config["switches"], states):
            if state is None or not state.reachable or now - state.sampled_at > stale_after:
                result.append(SwitchState(
                    item["name"], item["port"], item["physical_ports"], False,
                    error="尚无新鲜状态缓存",
                ))
            else:
                result.append(state)
        return result

    def _reached_target(self, state: SwitchState, direction: str) -> bool:
        if not state.reachable:
            return False
        if direction == "off":
            # 配置关闭后，设备可能仍有端口短暂供电；两项均为 0 才算完全关闭。
            return state.enabled_ports == 0 and state.on_ports == 0
        ratio = self.config["detection"]["on_enabled_port_ratio"]
        return state.enabled_ports >= max(1, int(state.physical_ports * ratio))

    def _log_states(self, states: list[SwitchState]):
        for state in states:
            if state.reachable:
                logging.info(
                    "[%s] %s(%s): enabled=%s/%s on=%s power=%.1fW PSE=%s",
                    self.config["room"], state.name, state.mapped_port, state.enabled_ports, state.physical_ports,
                    state.on_ports, state.used_watts, state.pse_state,
                )
            else:
                logging.error("[%s] %s(%s): SSH/状态读取失败：%s", self.config["room"], state.name, state.mapped_port, state.error)

    def _handle_transition(self, direction: str, generation: int):
        if not self.action_lock.acquire(blocking=False):
            logging.warning("[%s] 已有操作正在运行，新的%s事件已排队", self.config["room"], "上课" if direction == "on" else "下课")
            while not self.stop_event.is_set():
                if not self._transition_is_current(direction, generation):
                    logging.info("[%s] 排队事件已被更新事件取代：%s", self.config["room"], direction)
                    return
                if self.action_lock.acquire(timeout=1):
                    break
            else:
                return
        try:
            if not self._transition_is_current(direction, generation):
                return
            settings = self.config["detection"]
            self.polling_active = True
            self.polling_reason = direction
            self.last_event_direction = direction
            self.last_event_at = time.time()
            self.last_event_summary = "上课事件轮询中" if direction == "on" else "下课事件轮询中"
            logging.info(
                "[%s] 开始事件轮询，方向=%s，主窗口 %s 秒，延长观察 %s 秒",
                self.config["room"], "上课" if direction == "on" else "下课",
                settings["decision_timeout_seconds"],
                settings.get("extended_observation_seconds", 210),
            )
            time.sleep(settings["initial_check_delay_seconds"])
            primary_deadline = time.monotonic() + settings["decision_timeout_seconds"]
            final_deadline = primary_deadline + settings.get("extended_observation_seconds", 210)
            event_poll_started = time.monotonic()
            extended_observation = False
            states: list[SwitchState] = []
            lag_counts: dict[str, int] = defaultdict(int)
            all_target_confirmations = 0
            all_off_confirmations = 0
            switch_count = len(self.config["switches"])
            quorum = switch_count // 2 + 1
            while not self.stop_event.is_set():
                if not self._transition_is_current(direction, generation):
                    logging.warning("[%s] 当前%s轮询被更新的 MQTT 事件取消", self.config["room"], "上课" if direction == "on" else "下课")
                    return
                started = time.monotonic()
                states = self.inspect_all()
                duration = time.monotonic() - started
                reachable_count = sum(state.reachable for state in states)
                with self.state_lock:
                    for state in states:
                        self.state_cache[state.name] = state
                        signature = (state.reachable, state.enabled_ports, state.on_ports, state.pse_state, state.error)
                        if signature != self.last_state_signature.get(state.name):
                            self.last_state_signature[state.name] = signature
                            self._log_states([state])
                    self.last_poll_wall_time = time.time()
                    self.last_poll_duration = duration
                    self.last_poll_reachable = reachable_count
                    self.poll_cycles += 1
                reached = [state for state in states if self._reached_target(state, direction)]
                lagging = [state for state in states if state.reachable and not self._reached_target(state, direction)]
                if len(reached) == switch_count:
                    if direction == "off":
                        all_target_confirmations += 1
                        required = settings.get("off_stable_confirmations", 3)
                        logging.info(
                            "[%s] 全部交换机完全关闭确认 %s/%s（enabled=0 且 on=0）",
                            self.config["room"], all_target_confirmations, required,
                        )
                        if all_target_confirmations >= required:
                            for state in states:
                                self._complete_pending_switch(state.name)
                            logging.info("[%s] %s 台交换机连续确认完全关闭，无需补发", self.config["room"], switch_count)
                            return
                        confirm_interval = (
                            settings.get("extended_poll_interval_seconds", 15)
                            if extended_observation else settings["poll_interval_seconds"]
                        )
                        self.stop_event.wait(max(0.05, confirm_interval - duration))
                        continue
                    else:
                        logging.info("[%s] %s 台交换机状态一致，无需补发", self.config["room"], switch_count)
                        return
                else:
                    all_target_confirmations = 0
                all_switches_off = (
                    direction == "on"
                    and switch_count > 0
                    and len(states) == switch_count
                    and all(
                        state.sampled_at >= started and self._reached_target(state, "off")
                        for state in states
                    )
                )
                all_off_confirmations = all_off_confirmations + 1 if all_switches_off else 0
                if time.monotonic() >= primary_deadline and all_off_confirmations >= 2:
                    lagging = states
                    logging.warning(
                        "[%s] 上课主窗口已结束，连续两轮确认 %s 台交换机全部关闭，开始补发开启",
                        self.config["room"], switch_count,
                    )
                    break
                majority_ready = switch_count >= 3 and len(reached) >= quorum
                small_room_ready = (
                    switch_count <= 2
                    and not all_switches_off
                    and len(states) == switch_count
                    and all(state.reachable for state in states)
                    and time.monotonic() - event_poll_started >= settings.get("small_room_grace_seconds", 10)
                )
                if majority_ready or small_room_ready:
                    if not lagging:
                        logging.warning("[%s] 已形成目标多数，但仍有交换机不可达，继续观察且不盲目补发", self.config["room"])
                    for state in lagging:
                        lag_counts[state.name] += 1
                    confirmed = [
                        state for state in lagging
                        if lag_counts[state.name] >= settings.get("lag_confirmations", 2)
                    ]
                    if confirmed:
                        lagging = confirmed
                        logging.warning(
                            "[%s] %s；已达到%s目标=%s；准备补发=%s",
                            self.config["room"],
                            "多数状态成立" if switch_count >= 3 else "MQTT 事件确认且等待期已结束",
                            "上课" if direction == "on" else "下课",
                            [state.name for state in reached],
                            [state.name for state in lagging],
                        )
                        break
                else:
                    lag_counts.clear()
                now = time.monotonic()
                if now >= primary_deadline and not extended_observation:
                    extended_observation = True
                    logging.warning(
                        "[%s] 主检查窗口结束但尚未形成多数，进入 %s 秒低频延长观察期",
                        self.config["room"], settings.get("extended_observation_seconds", 210),
                    )
                if now >= final_deadline:
                    unreachable = [state.name for state in states if not state.reachable]
                    snapshot = {
                        state.name: ("不可达" if not state.reachable else f"{state.enabled_ports}/{state.physical_ports}")
                        for state in states
                    }
                    logging.error("等待多数状态超时（含延长观察）；状态=%s；不可达=%s，不执行盲目补发", snapshot, unreachable)
                    return
                interval = settings.get("extended_poll_interval_seconds", 15) if extended_observation else settings["poll_interval_seconds"]
                remaining = max(0.05, interval - duration)
                self.stop_event.wait(remaining)

            if not self.config.get("auto_repair", True):
                logging.warning("检测到未跟随交换机 %s；auto_repair=false，仅记录不补发", [s.name for s in lagging])
                return
            switch_by_name = {item["name"]: item for item in self.config["switches"]}
            for state in lagging:
                if self.stop_event.is_set() or not self._transition_is_current(direction, generation):
                    return
                fault_event_id = self.daily_reporter.record_fault(state, direction)
                switch = switch_by_name[state.name]
                for attempt in range(1, settings["repair_retries"] + 1):
                    if self.stop_event.is_set() or not self._transition_is_current(direction, generation):
                        self.daily_reporter.update_repair_result(fault_event_id, "cancelled")
                        return
                    ok, detail = self.h3c.set_poe(switch, direction == "on")
                    logging.warning("[%s] 补发 %s 第%s次：%s - %s", self.config["room"], state.name, attempt, "已返回" if ok else "未确认", detail)
                    stable_count = 0
                    required = settings.get("off_stable_confirmations", 3) if direction == "off" else 1
                    max_checks = settings.get("off_verify_max_checks", 5) if direction == "off" else 1
                    verified_ok = False
                    for check_index in range(1, max_checks + 1):
                        time.sleep(settings["repair_verify_delay_seconds"])
                        verified = self.h3c.inspect(switch)
                        if verified.reachable:
                            with self.state_lock:
                                self.state_cache[verified.name] = verified
                        self._log_states([verified])
                        if self._reached_target(verified, direction):
                            stable_count += 1
                        else:
                            stable_count = 0
                        if direction == "off":
                            logging.info(
                                "%s 补发后完全关闭确认 %s/%s（第 %s/%s 次读取）",
                                state.name, stable_count, required, check_index, max_checks,
                            )
                        if stable_count >= required:
                            verified_ok = True
                            break
                    if verified_ok:
                        logging.info("%s 补发后连续验证通过", state.name)
                        if direction == "off":
                            self._complete_pending_switch(state.name)
                        self.daily_reporter.update_repair_result(fault_event_id, "success")
                        if self.config["notify"].get("poe_repair_success", True):
                            self.notifier.send(
                                f"【PoE 自动补发成功】\n房间：{self.config['room']}\n交换机：{state.name}\n动作：{'开启' if direction == 'on' else '关闭'} PoE\n结果：验证通过\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"
                            )
                        break
                else:
                    logging.error("%s 补发后仍未达到目标状态", state.name)
                    self.daily_reporter.update_repair_result(fault_event_id, "failure")
                    if self.config["notify"].get("poe_repair_failure", True):
                        self.notifier.send(
                            f"【PoE 自动补发失败】\n房间：{self.config['room']}\n交换机：{state.name}\n动作：{'开启' if direction == 'on' else '关闭'} PoE\n结果：重试后仍未达到目标状态\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"
                        )
        finally:
            self.polling_active = False
            self.polling_reason = ""
            cached = self._cached_states()
            unreachable = [state.name for state in cached if not state.reachable]
            label = "上课" if direction == "on" else "下课"
            self.last_event_summary = (
                f"{label}事件检查结束；不可达：{'、'.join(unreachable)}"
                if unreachable else f"{label}事件检查结束；交换机状态均已读取"
            )
            logging.info("[%s] 本次事件轮询已关闭", self.config["room"])
            self.action_lock.release()
            if direction == "off":
                self._start_pending_off_worker()

    def run(self):
        mqtt_config = self.config["mqtt"]
        if self.config.get("service_watchdog", {}).get("enabled", True):
            self.watchdog_thread = threading.Thread(
                target=self.service_watchdog.run, daemon=True, name="service-watchdog"
            )
            self.watchdog_thread.start()
        if self.config.get("notify", {}).get("daily_fault_report", True):
            self.daily_report_thread = threading.Thread(
                target=self.daily_reporter.run, daemon=True, name="daily-fault-report"
            )
            self.daily_report_thread.start()
        self.client.connect(mqtt_config["host"], mqtt_config["port"], mqtt_config.get("keepalive", 30))
        self.client.loop_start()
        logging.info("[%s] PoE Guard 已启动", self.config["room"])
        self._start_pending_off_worker()
        try:
            while not self.stop_event.wait(1):
                pass
        finally:
            self.client.loop_stop()
            self.client.disconnect()
            if self.watchdog_thread:
                self.watchdog_thread.join(timeout=3)
            if self.daily_report_thread:
                self.daily_report_thread.join(timeout=3)
            self.h3c.close_all()
            logging.info("[%s] PoE Guard 已停止", self.config["room"])


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def setup_logging(config: dict[str, Any], base_dir: Path):
    log_path = base_dir / config["logging"]["file"]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    room_handler = ClassroomLogHandler(base_dir)
    room_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logging.basicConfig(
        level=getattr(logging, config["logging"].get("level", "INFO").upper()),
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler(sys.stdout), room_handler],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="A209 MQTT + H3C PoE 自动补发守护程序")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--check-only", action="store_true", help="只检查已配置交换机，不启动 MQTT 或补发")
    args = parser.parse_args()
    config_path = Path(args.config).resolve()
    config = load_config(config_path)
    setup_logging(config, config_path.parent)
    guard = Guard(config)
    signal.signal(signal.SIGINT, lambda *_: guard.stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: guard.stop_event.set())
    if args.check_only:
        guard._log_states(guard.inspect_all())
        return 0
    guard.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
