# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from main import Guard, WeComNotifier, load_config, setup_logging
from multi_guard import MultiRoomGuard, make_room_config
from table_import import load_rooms

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
TEMPLATE_PATH = BASE_DIR / "教室批量导入模板.xlsx"


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Prevent two processes from silently sharing the Web management port on Windows."""

    allow_reuse_address = False


class RingLogHandler(logging.Handler):
    def __init__(self, limit: int = 800):
        super().__init__()
        self.lines: deque[dict[str, Any]] = deque(maxlen=limit)
        self.public_lines: deque[dict[str, Any]] = deque(maxlen=limit)
        self.room_lines: dict[str, deque[dict[str, Any]]] = {}
        self.lock = threading.RLock()

    def emit(self, record: logging.LogRecord):
        item = {
            "id": int(time.time() * 1000),
            "time": time.strftime("%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "message": self.format(record),
        }
        room = str(getattr(record, "room", "") or "")
        if not room:
            match = __import__("re").match(r"^\[([^\]]+)\]", record.getMessage())
            room = match.group(1) if match else ""
        if not room:
            thread_name = record.threadName
            for prefix in ("transition-", "pending-off-", "room-"):
                if thread_name.startswith(prefix):
                    room = thread_name[len(prefix):]
                    if prefix == "transition-":
                        room = room.rsplit("-", 1)[0]
                    break
        with self.lock:
            self.lines.append(item)
            if getattr(record, "public_event", False):
                self.public_lines.append(item)
            if room:
                self.room_lines.setdefault(room, deque(maxlen=self.lines.maxlen)).append(item)

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.lines)

    def public_snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.public_lines)

    def room_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        with self.lock:
            return {name: list(lines) for name, lines in self.room_lines.items()}

    def clear(self):
        with self.lock:
            self.lines.clear()
            self.public_lines.clear()
            self.room_lines.clear()


class WebRuntime:
    def __init__(self):
        self.lock = threading.RLock()
        self.config = load_config(CONFIG_PATH)
        self.manager: MultiRoomGuard | None = None
        self.manager_thread: threading.Thread | None = None
        self.last_error = ""
        self.ring = RingLogHandler()
        self.ring.setFormatter(logging.Formatter("%(message)s"))

    @property
    def running(self) -> bool:
        return bool(self.manager_thread and self.manager_thread.is_alive())

    def _set_passwords(self, mqtt_password: str, ssh_password: str):
        if mqtt_password:
            os.environ[self.config["mqtt"]["password_env"]] = mqtt_password
        if ssh_password:
            os.environ[self.config["ssh"]["password_env"]] = ssh_password
        if not os.environ.get(self.config["mqtt"]["password_env"], ""):
            raise ValueError("请输入 MQTT 密码")
        if not os.environ.get(self.config["ssh"]["password_env"], ""):
            raise ValueError("请输入交换机 SSH 密码")

    def missing_passwords(self):
        return [
            (service, label)
            for service, label in (("mqtt", "MQTT"), ("ssh", "交换机 SSH"))
            if not os.environ.get(self.config[service]["password_env"], "")
        ]

    def reload(self):
        self.config = load_config(CONFIG_PATH)

    def save_config(self):
        CONFIG_PATH.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def public_config(self) -> dict[str, Any]:
        return {
            "mqtt": {
                "host": self.config["mqtt"]["host"],
                "port": self.config["mqtt"]["port"],
                "username": self.config["mqtt"]["username"],
            },
            "rooms": self.config.get("rooms", []),
            "notify_enabled": self.config.get("notify", {}).get("enabled", False),
            "api_enabled": self.config.get("service_watchdog", {}).get("api_enabled", True),
            "api_url": self.config.get("service_watchdog", {}).get("api_url", ""),
            "web": self.config.get("web", {"host": "127.0.0.1", "port": 8765}),
        }

    @staticmethod
    def validate_room(room: dict[str, Any]):
        name = str(room.get("name", "")).strip()
        controller = str(room.get("controller_ip", "")).strip()
        host = str(room.get("ssh_host", "")).strip()
        switches = room.get("switches", [])
        if not name:
            raise ValueError("教室名称不能为空")
        if not 1 <= len(switches) <= 4:
            raise ValueError("交换机数量必须为 1～4")
        ports = []
        for index, switch in enumerate(switches, 1):
            port = int(switch.get("port", 0))
            if not 1 <= port <= 65535:
                raise ValueError(f"交换机{index}端口必须为 1～65535")
            ports.append(port)
            switch["name"] = f"交换机{index}"
            switch["port"] = port
            switch["physical_ports"] = int(switch.get("physical_ports", 24))
        if len(set(ports)) != len(ports):
            raise ValueError("同一教室的 SSH 映射端口不能重复")
        if room.get("enabled") and (not controller or not host):
            raise ValueError("启用监控前必须填写中控 IP 和交换机公网 IP")
        room["name"] = name
        room["controller_ip"] = controller
        room["ssh_host"] = host
        room["mqtt_topic"] = f"Avtronsys/{controller}/device_push"

    def save_room(self, room: dict[str, Any], original_name: str = ""):
        with self.lock:
            if self.running:
                raise RuntimeError("请先停止监控，再修改教室配置")
            self.validate_room(room)
            rooms = self.config.setdefault("rooms", [])
            duplicate = next(
                (item for item in rooms if item["name"] == room["name"] and item["name"] != original_name),
                None,
            )
            if duplicate:
                raise ValueError("教室名称不能重复")
            index = next((i for i, item in enumerate(rooms) if item["name"] == original_name), None)
            if index is None:
                rooms.append(room)
            else:
                rooms[index] = room
            enabled_ips = [item["controller_ip"] for item in rooms if item.get("enabled")]
            if len(enabled_ips) != len(set(enabled_ips)):
                raise ValueError("已启用教室的中控 IP 不能重复")
            self.save_config()

    def delete_room(self, name: str):
        with self.lock:
            if self.running:
                raise RuntimeError("请先停止监控，再删除教室")
            rooms = self.config.get("rooms", [])
            if len(rooms) <= 1:
                raise ValueError("至少保留一个教室配置")
            self.config["rooms"] = [room for room in rooms if room["name"] != name]
            self.save_config()

    def set_options(self, notify_enabled: bool, api_enabled: bool):
        with self.lock:
            self.config.setdefault("notify", {})["enabled"] = bool(notify_enabled)
            self.config.setdefault("service_watchdog", {})["api_enabled"] = bool(api_enabled)
            self.save_config()
            if self.manager and self.manager.guards:
                guard = self.manager.guards[0]
                guard.config["notify"]["enabled"] = bool(notify_enabled)
                guard.service_watchdog.config["api_enabled"] = bool(api_enabled)
                if not api_enabled:
                    guard.service_watchdog.states["api"] = "DISABLED"
                    guard.service_watchdog.last_details["api"] = "已手动关闭监控"

    def start(self, mqtt_password: str, ssh_password: str):
        with self.lock:
            if self.running:
                return
            self.reload()
            self._set_passwords(mqtt_password, ssh_password)
            self.manager = MultiRoomGuard(self.config)
            self.last_error = ""

            def worker():
                try:
                    assert self.manager is not None
                    self.manager.run()
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    logging.exception("Web 后台守护异常退出")

            self.manager_thread = threading.Thread(target=worker, daemon=True, name="web-guard-manager")
            self.manager_thread.start()

    def stop(self):
        with self.lock:
            if self.manager:
                self.manager.stop()

    def guard_for(self, room_name: str) -> Guard | None:
        if not self.manager:
            return None
        return next((guard for guard in self.manager.guards if guard.config["room"] == room_name), None)

    def room_config(self, room_name: str) -> dict[str, Any]:
        room = next((item for item in self.config.get("rooms", []) if item["name"] == room_name), None)
        if not room:
            raise ValueError("未找到指定教室")
        return room

    def manual_poll(self, room_name: str, mqtt_password: str = "", ssh_password: str = ""):
        self._set_passwords(mqtt_password, ssh_password)
        guard = self.guard_for(room_name)
        temporary = guard is None
        if temporary:
            guard = Guard(make_room_config(self.config, self.room_config(room_name), False))
        try:
            assert guard is not None
            states = guard.manual_poll_once()
            return [asdict(state) for state in states]
        finally:
            if temporary and guard:
                guard.h3c.close_all()

    @staticmethod
    def _ping(ip: str) -> dict[str, Any]:
        if not ip:
            return {"reachable": False, "detail": "未配置 IP"}
        started = time.monotonic()
        completed = subprocess.run(
            ["ping", "-n", "1", "-w", "2000", ip],
            capture_output=True, text=True, timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "reachable": completed.returncode == 0,
            "detail": "Ping 成功" if completed.returncode == 0 else "Ping 超时或不可达",
            "duration": round(time.monotonic() - started, 2),
        }

    def bulk_check(
        self, room_names: list[str], mode: str,
        mqtt_password: str = "", ssh_password: str = "",
    ) -> list[dict[str, Any]]:
        if mode not in {"ping", "poll"}:
            raise ValueError("批量检测模式无效")
        requested = list(dict.fromkeys(str(name) for name in room_names if str(name).strip()))
        if not requested:
            raise ValueError("请至少选择一个教室")
        known = {room["name"] for room in self.config.get("rooms", [])}
        unknown = [name for name in requested if name not in known]
        if unknown:
            raise ValueError("未找到教室：" + "、".join(unknown))
        if mode == "poll":
            self._set_passwords(mqtt_password, ssh_password)
        results = []
        for index, room_name in enumerate(requested, 1):
            room = self.room_config(room_name)
            logging.info("[%s] 批量%s开始（%s/%s）", room_name, "只读轮询" if mode == "poll" else "Ping", index, len(requested))
            try:
                if mode == "poll":
                    states = self.manual_poll(room_name)
                    reachable = sum(bool(state.get("reachable")) for state in states)
                    results.append({
                        "name": room_name, "ok": reachable == len(states),
                        "summary": f"交换机可达 {reachable}/{len(states)}",
                        "states": states,
                    })
                else:
                    controller = self._ping(str(room.get("controller_ip", "")))
                    switch_host = self._ping(str(room.get("ssh_host", "")))
                    results.append({
                        "name": room_name,
                        "ok": controller["reachable"] and switch_host["reachable"],
                        "summary": f"中控：{controller['detail']}；交换机入口：{switch_host['detail']}",
                        "controller": controller,
                        "switch_host": switch_host,
                    })
            except Exception as exc:
                logging.error("[%s] 批量%s失败：%s", room_name, "只读轮询" if mode == "poll" else "Ping", exc)
                results.append({"name": room_name, "ok": False, "summary": f"{type(exc).__name__}: {exc}"})
        return results

    def manual_poe(
        self, room_name: str, turn_on: bool, switch_names: list[str],
        mqtt_password: str = "", ssh_password: str = "",
    ):
        self._set_passwords(mqtt_password, ssh_password)
        guard = self.guard_for(room_name)
        temporary = guard is None
        if temporary:
            guard = Guard(make_room_config(self.config, self.room_config(room_name), False))
        assert guard is not None
        if not guard.action_lock.acquire(blocking=False):
            raise RuntimeError("该教室正在处理事件或人工轮询，请稍后再操作")
        try:
            if turn_on:
                guard.cancel_pending_off("人工开启 PoE")
            targets = [
                switch for switch in guard.config["switches"]
                if not switch_names or switch["name"] in switch_names
            ]
            results = []
            for switch in targets:
                ok, detail = guard.h3c.set_poe(switch, turn_on)
                time.sleep(3)
                state = guard.h3c.inspect(switch)
                expected = guard._reached_target(state, "on" if turn_on else "off")
                results.append({"switch": switch["name"], "sent": ok, "verified": state.reachable and expected, "detail": detail, "state": asdict(state)})
                logging.warning("[%s] Web 手动%s %s：%s", room_name, "开启" if turn_on else "关闭", switch["name"], results[-1])
            return results
        finally:
            guard.action_lock.release()
            if temporary:
                guard.h3c.close_all()

    def import_file(self, filename: str, content: bytes) -> dict[str, int]:
        if self.running:
            raise RuntimeError("请先停止监控，再导入教室配置")
        suffix = Path(filename).suffix.lower()
        if suffix not in {".xlsx", ".xlsm", ".csv"}:
            raise ValueError("只支持 xlsx、xlsm 或 csv")
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
            handle.write(content)
            temp_path = Path(handle.name)
        try:
            imported = load_rooms(str(temp_path))
        finally:
            temp_path.unlink(missing_ok=True)
        existing = {room["name"]: room for room in self.config.get("rooms", [])}
        replaced = sum(room["name"] in existing for room in imported)
        for room in imported:
            existing[room["name"]] = room
        self.config["rooms"] = list(existing.values())
        self.save_config()
        return {"total": len(imported), "replaced": replaced, "added": len(imported) - replaced}

    def test_wecom(self):
        if not WeComNotifier(self.config.get("notify", {})).send(
            f"【多教室 PoE Guard 测试】\n状态：Web 管理台推送通道正常\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}", wait=True
        ):
            raise RuntimeError("企业微信测试消息发送失败，请检查启用开关与 Webhook")

    def snapshot(self) -> dict[str, Any]:
        guard_map = {guard.config["room"]: guard for guard in self.manager.guards} if self.manager else {}
        room_rows = []
        for room in self.config.get("rooms", []):
            guard = guard_map.get(room["name"])
            states = guard._cached_states() if guard else []
            state_map = {state.name: asdict(state) for state in states}
            room_rows.append({
                "name": room["name"], "enabled": room.get("enabled", False),
                "mqtt_connected": bool(guard and guard.client.is_connected()),
                "polling": bool(guard and guard.polling_active),
                "polling_reason": guard.polling_reason if guard else "",
                "poll_cycles": guard.poll_cycles if guard else 0,
                "last_poll_wall_time": guard.last_poll_wall_time if guard else 0,
                "last_poll_duration": guard.last_poll_duration if guard else 0,
                "last_event_direction": guard.last_event_direction if guard else "",
                "last_event_at": guard.last_event_at if guard else 0,
                "last_event_summary": guard.last_event_summary if guard else "尚无事件记录",
                "switches": [dict(switch, state=state_map.get(switch["name"])) for switch in room.get("switches", [])],
            })
        services = {"mqtt": {"state": "UNKNOWN", "detail": "守护未启动"}, "api": {"state": "UNKNOWN", "detail": "守护未启动"}}
        if self.manager and self.manager.guards:
            watchdog = self.manager.guards[0].service_watchdog
            services = {
                key: {"state": watchdog.states[key], "detail": watchdog.last_details[key], "checked_at": watchdog.last_checked_at[key]}
                for key in ("mqtt", "api")
            }
        return {
            "running": self.running,
            "last_error": self.last_error,
            "services": services,
            "rooms": room_rows,
            "logs": self.ring.public_snapshot(),
            "public_logs": self.ring.public_snapshot(),
            "room_logs": self.ring.room_snapshot(),
            "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }


RUNTIME = WebRuntime()


class Handler(BaseHTTPRequestHandler):
    server_version = "PoEGuardWeb/1.0"

    def log_message(self, format: str, *args):
        return

    def send_json(self, value: Any, status: int = 200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 20 * 1024 * 1024:
            raise ValueError("请求内容过大")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/config":
            self.send_json(RUNTIME.public_config())
        elif path == "/api/snapshot":
            self.send_json(RUNTIME.snapshot())
        elif path == "/template":
            if not TEMPLATE_PATH.exists():
                self.send_error(404)
                return
            data = TEMPLATE_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", "attachment; filename=classroom-import-template.xlsx")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self.read_json()
            if path == "/api/start":
                RUNTIME.start(data.get("mqtt_password", ""), data.get("ssh_password", ""))
                result = {"ok": True}
            elif path == "/api/stop":
                RUNTIME.stop()
                result = {"ok": True}
            elif path == "/api/options":
                RUNTIME.set_options(data.get("notify_enabled", False), data.get("api_enabled", True))
                result = {"ok": True}
            elif path == "/api/room/save":
                RUNTIME.save_room(data["room"], data.get("original_name", ""))
                result = {"ok": True, "config": RUNTIME.public_config()}
            elif path == "/api/room/delete":
                RUNTIME.delete_room(data["name"])
                result = {"ok": True, "config": RUNTIME.public_config()}
            elif path == "/api/room/check":
                states = RUNTIME.manual_poll(data["name"], data.get("mqtt_password", ""), data.get("ssh_password", ""))
                result = {"ok": True, "states": states}
            elif path == "/api/rooms/bulk-check":
                rows = RUNTIME.bulk_check(
                    data.get("rooms", []), data.get("mode", "ping"),
                    data.get("mqtt_password", ""), data.get("ssh_password", ""),
                )
                result = {"ok": True, "results": rows}
            elif path == "/api/room/poe":
                results = RUNTIME.manual_poe(data["name"], bool(data["turn_on"]), data.get("switches", []), data.get("mqtt_password", ""), data.get("ssh_password", ""))
                result = {"ok": True, "results": results}
            elif path == "/api/import":
                content = base64.b64decode(data["content_base64"], validate=True)
                result = {"ok": True, **RUNTIME.import_file(data["filename"], content), "config": RUNTIME.public_config()}
            elif path == "/api/wecom/test":
                RUNTIME.test_wecom()
                result = {"ok": True}
            elif path == "/api/logs/clear":
                RUNTIME.ring.clear()
                result = {"ok": True}
            else:
                self.send_error(404)
                return
            self.send_json(result)
        except Exception as exc:
            logging.error("Web 请求失败 %s：%s", path, exc)
            self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)


HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>多教室 PoE Guard</title>
<style>
:root{--bg:#f3f6fb;--panel:#fff;--nav:#10263d;--blue:#2563eb;--cyan:#0891b2;--green:#059669;--amber:#d97706;--red:#dc2626;--text:#182538;--muted:#64748b;--line:#dce4ee;--shadow:0 8px 28px rgba(15,35,56,.08)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 "Microsoft YaHei UI","Segoe UI",sans-serif}.top{height:66px;background:linear-gradient(110deg,#10263d,#183f63);color:#fff;display:flex;align-items:center;padding:0 24px;gap:18px;box-shadow:var(--shadow)}.brand{font-size:20px;font-weight:750;letter-spacing:.3px}.subtitle{opacity:.65}.top .spacer{flex:1}.badge{padding:7px 13px;border-radius:999px;background:#ffffff18;font-weight:650}.badge.on{background:#10b98126;color:#a7f3d0}.badge.off{background:#f59e0b24;color:#fde68a}.layout{display:grid;grid-template-columns:390px minmax(620px,1fr);gap:16px;padding:16px;min-height:calc(100vh - 66px)}.left,.right{display:flex;flex-direction:column;gap:14px}.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:hidden}.card h2{font-size:14px;margin:0;padding:13px 16px;border-bottom:1px solid var(--line);color:#24415e}.body{padding:14px 16px}.grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.field{margin-bottom:10px}.field label{display:block;color:var(--muted);font-size:12px;margin:0 0 5px}.field input,.field select{width:100%;border:1px solid #cbd7e5;border-radius:8px;padding:9px 10px;background:#fff;color:var(--text);outline:none}.field input:focus,.field select:focus{border-color:#60a5fa;box-shadow:0 0 0 3px #dbeafe}.checks{display:flex;gap:18px;flex-wrap:wrap;margin:6px 0 12px}.checks label{display:flex;align-items:center;gap:7px}.buttons{display:flex;gap:8px;flex-wrap:wrap}.btn{border:1px solid #cbd7e5;background:#fff;color:#29425d;border-radius:8px;padding:8px 12px;font-weight:650;cursor:pointer}.btn:hover{border-color:#8ea7c0;background:#f8fafc}.btn.primary{background:var(--blue);border-color:var(--blue);color:#fff}.btn.danger{color:#b91c1c;border-color:#fecaca}.btn.warn{background:#fff7ed;border-color:#fed7aa;color:#c2410c}.btn:disabled{opacity:.45;cursor:not-allowed}.service-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.service{padding:15px;border:1px solid var(--line);border-radius:12px;background:linear-gradient(145deg,#fff,#f8fbff)}.service .label{color:var(--muted);font-size:12px}.service .value{font-size:18px;font-weight:750;margin:4px 0}.service .detail{font-size:12px;color:var(--muted);word-break:break-all}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#94a3b8;margin-right:7px}.dot.online{background:#10b981;box-shadow:0 0 0 4px #d1fae5}.dot.offline{background:#ef4444;box-shadow:0 0 0 4px #fee2e2}.pill{display:inline-flex;align-items:center;font-size:11px;border-radius:999px;padding:3px 8px;background:#e2e8f0;color:#475569}.pill.good{background:#d1fae5;color:#047857}.pill.busy{background:#dbeafe;color:#1d4ed8}.pill.bad{background:#fee2e2;color:#b91c1c}.pill.attn{background:#ffedd5;color:#c2410c}.room-tabs{display:flex;gap:7px;overflow:auto;padding:11px 14px;border-bottom:1px solid var(--line);background:#f8fafc}.room-tab{border:1px solid #d6e0eb;background:#fff;color:#52677d;border-radius:999px;padding:6px 11px;white-space:nowrap;cursor:pointer}.room-tab.active{background:#17324d;color:#fff;border-color:#17324d}.room-detail{padding:16px}.room-head{display:flex;align-items:flex-start;gap:12px;padding-bottom:14px;border-bottom:1px solid #e7edf4}.room-head-main{flex:1}.room-title{font-size:20px;font-weight:800;color:#10263d}.room-meta{font-size:12px;color:var(--muted);margin:3px 0 9px}.room-badges{display:flex;gap:7px;flex-wrap:wrap}.switch-title{font-size:14px;font-weight:750;margin:15px 0 10px}.switch-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.switch-card{position:relative;border:1px solid #dce4ee;border-radius:11px;padding:12px;background:linear-gradient(150deg,#fff,#fbfdff);min-height:142px}.switch-card.attention{border-color:#fecaca;background:#fffafa}.switch-name{font-size:15px;font-weight:750;margin-bottom:7px}.switch-check{position:absolute;right:11px;top:11px}.switch-stat{display:flex;justify-content:space-between;gap:10px;margin-top:9px;font-size:12px;color:#52677d}.switch-stat strong{font-size:13px;color:#172b40}.event-box{margin-top:14px;border-top:1px solid #e7edf4;padding-top:13px}.event-title{font-weight:750;margin-bottom:4px}.event-time{font-size:12px;color:var(--muted)}.logs{height:300px;overflow:auto;background:#0d1b2a;color:#c9d9ea;padding:10px 14px;font:12px/1.65 Consolas,monospace}.logline{display:grid;grid-template-columns:70px 64px 1fr;gap:8px}.logline .WARNING{color:#fbbf24}.logline .ERROR{color:#fb7185}.logline .INFO{color:#67e8f9}.muted{color:var(--muted)}.topic{font:12px Consolas,monospace;color:#2563eb;word-break:break-all;background:#eff6ff;padding:7px 9px;border-radius:7px}.toast{position:fixed;right:18px;bottom:18px;max-width:430px;padding:12px 16px;border-radius:10px;color:#fff;background:#17324d;box-shadow:var(--shadow);display:none;z-index:10}.toast.err{background:#b91c1c}.switch-ports{display:grid;grid-template-columns:1fr 1fr;gap:8px}.smallnote{font-size:12px;color:var(--muted);margin-top:8px}@media(max-width:1050px){.layout{grid-template-columns:1fr}.service-grid{grid-template-columns:1fr}.logs{height:260px}}@media(max-width:720px){.switch-grid{grid-template-columns:1fr}.room-head{display:block}.room-head .buttons{margin-top:10px}}
</style></head><body>
<header class="top"><div class="brand">多教室 PoE Guard</div><div class="subtitle">本机 Web 管理台</div><div class="spacer"></div><div id="clock" class="subtitle"></div><div id="runBadge" class="badge off">后台守护已停止</div></header>
<main class="layout"><section class="left">
<div class="card"><h2>连接与服务开关</h2><div class="body"><div id="mqttInfo" class="muted" style="margin-bottom:10px"></div><div class="grid2"><div class="field"><label>MQTT 密码（不保存）</label><input id="mqttPwd" type="password"></div><div class="field"><label>SSH 密码（不保存）</label><input id="sshPwd" type="password"></div></div><div class="checks"><label><input id="notifyEnabled" type="checkbox">企业微信通知</label><label><input id="apiEnabled" type="checkbox">试剂柜 API 监控</label></div><div class="buttons"><button class="btn primary" onclick="startGuard()">启动监控</button><button class="btn" onclick="stopGuard()">停止监控</button><button class="btn" onclick="saveOptions()">保存开关</button><button class="btn" onclick="testWecom()">测试企微</button></div></div></div>
<div class="card"><h2>教室配置</h2><div class="body"><div class="field"><label>选择教室</label><select id="roomSelect" onchange="loadRoom()"></select></div><div class="grid2"><div class="field"><label>教室名称</label><input id="roomName"></div><div class="field"><label>交换机数量</label><select id="switchCount" onchange="renderPorts()"><option>1</option><option>2</option><option>3</option><option selected>4</option></select></div></div><div class="field"><label>中控 IP</label><input id="controllerIp" oninput="showTopic()"></div><div class="field"><label>自动 Topic</label><div id="topic" class="topic"></div></div><div class="field"><label>交换机公网 IP</label><input id="sshHost"></div><div class="checks"><label><input id="roomEnabled" type="checkbox">启用监控</label><label><input id="autoRepair" type="checkbox">自动补发</label></div><div id="ports" class="switch-ports"></div><div class="buttons" style="margin-top:12px"><button class="btn primary" onclick="saveRoom()">保存教室</button><button class="btn" onclick="newRoom()">新增</button><button class="btn danger" onclick="deleteRoom()">删除</button></div></div></div>
<div class="card"><h2>配置导入</h2><div class="body"><input id="importFile" type="file" accept=".xlsx,.xlsm,.csv" style="width:100%;margin-bottom:10px"><div class="buttons"><button class="btn" onclick="importRooms()">导入 Excel / CSV</button><a class="btn" href="/template" style="text-decoration:none">下载模板</a></div></div></div>
<div class="card"><h2>批量检测（逐间执行）</h2><div class="body"><div class="buttons" style="margin-bottom:9px"><button class="btn" onclick="setAllBulk(true)">全选</button><button class="btn" onclick="setAllBulk(false)">清空</button><button class="btn" onclick="selectEnabledBulk()">仅已启用</button></div><div id="bulkRooms" style="max-height:190px;overflow:auto;border:1px solid #dce4ee;border-radius:8px;padding:8px;display:grid;grid-template-columns:1fr 1fr;gap:5px"></div><div class="buttons" style="margin-top:10px"><button id="bulkPingBtn" class="btn" onclick="runBulk('ping')">逐间 Ping</button><button id="bulkPollBtn" class="btn primary" onclick="runBulk('poll')">逐间只读轮询</button></div><div class="smallnote">Ping 检查中控 IP 和交换机入口；只读轮询会连接各交换机，但绝不补发命令。</div><div id="bulkResults" style="margin-top:10px;max-height:220px;overflow:auto"></div></div></div>
</section><section class="right">
<div class="service-grid"><div class="service"><div class="label">后台守护</div><div id="svcGuard" class="value"><span class="dot"></span>未启动</div><div id="svcGuardDetail" class="detail">浏览器关闭不影响已启动的后台守护</div></div><div class="service"><div class="label">MQTT 服务</div><div id="svcMqtt" class="value"><span class="dot"></span>待检测</div><div id="svcMqttDetail" class="detail">—</div></div><div class="service"><div class="label">试剂柜 API</div><div id="svcApi" class="value"><span class="dot"></span>待检测</div><div id="svcApiDetail" class="detail">—</div></div></div>
<div class="card"><h2>教室运行状态</h2><div id="roomTabs" class="room-tabs"></div><div id="roomDetail" class="room-detail"></div></div>
<div class="card" style="flex:1"><h2 style="display:flex;align-items:center;gap:7px"><span>实时日志</span><button id="publicLogBtn" class="btn primary" style="padding:3px 9px" onclick="setLogMode('public')">公共 MQTT 事件</button><button id="roomLogBtn" class="btn" style="padding:3px 9px" onclick="setLogMode('room')">当前教室</button><span style="flex:1"></span><button class="btn" style="padding:3px 9px" onclick="copyLogs()">复制当前日志</button><button class="btn" style="padding:3px 9px" onclick="clearLogs()">清空显示缓存</button></h2><div id="logs" class="logs" tabindex="0" style="user-select:text"></div></div>
</section></main><div id="toast" class="toast"></div>
<script>
let cfg={rooms:[]}, snapshot={rooms:[]}, originalName='', statusRoom='', logMode='public';
const $=id=>document.getElementById(id);
function toast(msg,err=false){const e=$('toast');e.textContent=msg;e.className='toast'+(err?' err':'');e.style.display='block';setTimeout(()=>e.style.display='none',4200)}
async function api(path,data){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data||{})});const j=await r.json();if(!r.ok||!j.ok)throw Error(j.error||'请求失败');return j}
async function loadConfig(select){cfg=await fetch('/api/config',{cache:'no-store'}).then(r=>r.json());$('mqttInfo').textContent=`MQTT：${cfg.mqtt.host}:${cfg.mqtt.port}　用户：${cfg.mqtt.username}`;$('notifyEnabled').checked=cfg.notify_enabled;$('apiEnabled').checked=cfg.api_enabled;const current=select||$('roomSelect').value||cfg.rooms[0]?.name;$('roomSelect').innerHTML=cfg.rooms.map(r=>`<option>${esc(r.name)}</option>`).join('');if(current&&cfg.rooms.some(r=>r.name===current))$('roomSelect').value=current;renderBulkRooms();loadRoom()}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function room(){return cfg.rooms.find(r=>r.name===$('roomSelect').value)}
function loadRoom(){const r=room();if(!r)return;originalName=r.name;statusRoom=r.name;$('roomName').value=r.name;$('controllerIp').value=r.controller_ip||'';$('sshHost').value=r.ssh_host||'';$('roomEnabled').checked=!!r.enabled;$('autoRepair').checked=r.auto_repair!==false;$('switchCount').value=String(r.switches?.length||1);renderPorts(r.switches);showTopic();if(snapshot.rooms?.length)draw(snapshot)}
function renderPorts(switches){const n=+$('switchCount').value,old=[...document.querySelectorAll('.port')].map(x=>x.value);$('ports').innerHTML=Array.from({length:n},(_,i)=>`<div class="field"><label>交换机${i+1} SSH 端口</label><input class="port" type="number" min="1" max="65535" value="${esc(switches?.[i]?.port??old[i]??21+i)}"></div>`).join('')}
function showTopic(){$('topic').textContent=`Avtronsys/${$('controllerIp').value.trim()}/device_push`}
function roomPayload(){return{name:$('roomName').value.trim(),controller_ip:$('controllerIp').value.trim(),mqtt_topic:$('topic').textContent,ssh_host:$('sshHost').value.trim(),enabled:$('roomEnabled').checked,auto_repair:$('autoRepair').checked,switches:[...document.querySelectorAll('.port')].map((x,i)=>({name:`交换机${i+1}`,port:+x.value,physical_ports:24}))}}
async function saveRoom(){try{const name=$('roomName').value.trim();await api('/api/room/save',{original_name:originalName,room:roomPayload()});await loadConfig(name);toast('教室配置已保存')}catch(e){toast(e.message,true)}}
function newRoom(){originalName='';$('roomName').value=`新教室${cfg.rooms.length+1}`;$('controllerIp').value='';$('sshHost').value='';$('roomEnabled').checked=false;$('autoRepair').checked=true;$('switchCount').value='4';renderPorts();showTopic()}
async function deleteRoom(){const n=originalName;if(!n||!confirm(`确定删除“${n}”吗？`))return;try{await api('/api/room/delete',{name:n});await loadConfig();toast('教室已删除')}catch(e){toast(e.message,true)}}
const creds=()=>({mqtt_password:$('mqttPwd').value,ssh_password:$('sshPwd').value});
async function startGuard(){try{await api('/api/start',creds());toast('后台守护正在启动');setTimeout(refresh,500)}catch(e){toast(e.message,true)}}
async function stopGuard(){try{await api('/api/stop');toast('已请求停止后台守护')}catch(e){toast(e.message,true)}}
async function saveOptions(){try{await api('/api/options',{notify_enabled:$('notifyEnabled').checked,api_enabled:$('apiEnabled').checked});toast('服务开关已保存')}catch(e){toast(e.message,true)}}
async function testPoll(){const n=$('roomSelect').value;if(!n)return;try{toast(`正在测试 ${n}，请稍候…`);await api('/api/room/check',{name:n,...creds()});toast(`${n} 人工测试轮询完成`);refresh()}catch(e){toast(e.message,true)}}
function renderBulkRooms(){const selected=new Set([...document.querySelectorAll('.bulkRoom:checked')].map(x=>x.value));$('bulkRooms').innerHTML=cfg.rooms.map(r=>`<label style="display:flex;align-items:center;gap:6px"><input class="bulkRoom" type="checkbox" value="${esc(r.name)}" ${selected.has(r.name)?'checked':''}>${esc(r.name)}${r.enabled?'':' <span class="muted">(停用)</span>'}</label>`).join('')}
function setAllBulk(value){document.querySelectorAll('.bulkRoom').forEach(x=>x.checked=value)}
function selectEnabledBulk(){const enabled=new Set(cfg.rooms.filter(r=>r.enabled).map(r=>r.name));document.querySelectorAll('.bulkRoom').forEach(x=>x.checked=enabled.has(x.value))}
async function runBulk(mode){const rooms=[...document.querySelectorAll('.bulkRoom:checked')].map(x=>x.value);if(!rooms.length)return toast('请至少选择一个教室',true);if(mode==='poll'&&!$('sshPwd').value&&!confirm('当前密码框为空。若后台未保存 SSH 密码，轮询会失败。是否继续？'))return;const pingBtn=$('bulkPingBtn'),pollBtn=$('bulkPollBtn');pingBtn.disabled=pollBtn.disabled=true;$('bulkResults').innerHTML=`<div class="muted">正在按顺序执行 1/${rooms.length}，请勿关闭页面…</div>`;try{const r=await api('/api/rooms/bulk-check',{rooms,mode,...creds()});$('bulkResults').innerHTML=r.results.map((x,i)=>`<div style="padding:6px 0;border-bottom:1px solid #e7edf4"><span class="pill ${x.ok?'good':'bad'}">${x.ok?'通过':'需关注'}</span> <strong>${i+1}. ${esc(x.name)}</strong><div class="smallnote">${esc(x.summary)}</div></div>`).join('');toast(`批量${mode==='ping'?' Ping':'轮询'}完成：${r.results.filter(x=>x.ok).length}/${r.results.length} 通过`);refresh()}catch(e){toast(e.message,true);$('bulkResults').innerHTML=`<div class="pill bad">${esc(e.message)}</div>`}finally{pingBtn.disabled=pollBtn.disabled=false}}
function selectedSwitches(){return[...document.querySelectorAll('.swcheck:checked')].filter(x=>x.dataset.room===$('roomSelect').value).map(x=>x.dataset.sw)}
function selectStatusRoom(name){statusRoom=name;$('roomSelect').value=name;loadRoom()}
function setLogMode(mode){logMode=mode;$('publicLogBtn').className='btn '+(mode==='public'?'primary':'');$('roomLogBtn').className='btn '+(mode==='room'?'primary':'');if(snapshot.rooms)draw(snapshot)}
async function manualPoe(turnOn){const n=$('roomSelect').value,sw=selectedSwitches(),target=sw.length?sw.join('、'):'全部交换机';if(!confirm(`教室：${n}\n目标：${target}\n动作：${turnOn?'开启':'关闭'}全部物理端口 PoE\n\n确定继续吗？`))return;try{toast('命令执行及验证中，请稍候…');const r=await api('/api/room/poe',{name:n,turn_on:turnOn,switches:sw,...creds()});const bad=r.results.filter(x=>!x.verified).map(x=>x.switch);toast(bad.length?`未验证通过：${bad.join('、')}`:'操作并验证通过',bad.length>0);refresh()}catch(e){toast(e.message,true)}}
async function testWecom(){if(!confirm('向企业微信群发送一条测试消息？'))return;try{await api('/api/wecom/test');toast('企微测试消息发送成功')}catch(e){toast(e.message,true)}}
async function importRooms(){const f=$('importFile').files[0];if(!f)return toast('请选择文件',true);try{const b64=await new Promise((ok,no)=>{const r=new FileReader();r.onload=()=>ok(r.result.split(',')[1]);r.onerror=no;r.readAsDataURL(f)});const r=await api('/api/import',{filename:f.name,content_base64:b64});await loadConfig();toast(`导入 ${r.total} 间：新增 ${r.added}，覆盖 ${r.replaced}`)}catch(e){toast(e.message,true)}}
async function clearLogs(){await api('/api/logs/clear');$('logs').innerHTML=''}
function svc(id,item,disabled=false){const good=item.state==='ONLINE',bad=item.state==='OFFLINE';$(id).innerHTML=`<span class="dot ${good?'online':bad?'offline':''}"></span>${disabled?'已关闭':good?'在线':bad?'离线':item.state==='UNKNOWN'?'待检测':esc(item.state)}`;$(id+'Detail').textContent=item.detail||'—'}
function fmtTime(ts){return ts?new Date(ts*1000).toLocaleTimeString():'—'}
function currentLogLines(s){return logMode==='room'?(s.room_logs?.[statusRoom]||[]):(s.public_logs||[])}
function drawLogs(){
  const log=$('logs'), selection=window.getSelection();
  if(selection && !selection.isCollapsed && selection.containsNode(log,true))return;
  const atBottom=log.scrollHeight-log.scrollTop-log.clientHeight<50;
  const html=currentLogLines(snapshot).map(x=>`<div class="logline"><span>${x.time}</span><span class="${x.level}">${x.level}</span><span>${esc(x.message)}</span></div>`).join('')||`<div class="muted">${logMode==='room'?'当前教室暂无日志':'暂无 MQTT 上下课事件'}</div>`;
  if(log.innerHTML!==html)log.innerHTML=html;
  if(atBottom)log.scrollTop=log.scrollHeight;
}
async function copyLogs(){
  const lines=snapshot?currentLogLines(snapshot):[];
  if(!lines.length)return toast('暂无可复制的日志',true);
  const text=lines.map(x=>`${x.time} [${x.level}] ${x.message}`).join('\n');
  try{
    await navigator.clipboard.writeText(text);
    toast('已复制当前日志');
  }catch{
    const selection=window.getSelection(), range=document.createRange();
    range.selectNodeContents($('logs'));
    selection.removeAllRanges();
    selection.addRange(range);
    toast('已选中日志，请按 Ctrl+C 复制');
  }
}
function draw(s){snapshot=s;$('runBadge').textContent=s.running?'后台守护运行中':'后台守护已停止';$('runBadge').className='badge '+(s.running?'on':'off');$('svcGuard').innerHTML=`<span class="dot ${s.running?'online':''}"></span>${s.running?'运行中':'已停止'}`;$('svcGuardDetail').textContent=s.last_error||'Web 页面关闭后，后台进程仍继续运行';svc('svcMqtt',s.services.mqtt);svc('svcApi',s.services.api,s.services.api.state==='DISABLED');if(!statusRoom||!s.rooms.some(r=>r.name===statusRoom))statusRoom=$('roomSelect').value||s.rooms[0]?.name||'';$('roomTabs').innerHTML=s.rooms.map(r=>{const bad=r.switches.some(sw=>sw.state&&!sw.state.reachable),mark=bad?' · !':r.polling?' · 轮询中':'';return`<button class="room-tab ${r.name===statusRoom?'active':''}" data-name="${esc(r.name)}" onclick="selectStatusRoom(this.dataset.name)">${esc(r.name+mark)}</button>`}).join('');const r=s.rooms.find(x=>x.name===statusRoom),rc=cfg.rooms.find(x=>x.name===statusRoom);if(!r){$('roomDetail').innerHTML='<div class="muted">暂无教室</div>'}else{const why=r.polling_reason==='manual'?'人工测试':r.polling_reason==='on'?'上课事件':r.polling_reason==='off'?'下课事件':'',bad=r.switches.filter(sw=>sw.state&&!sw.state.reachable),hasState=r.switches.some(sw=>sw.state),mqtt=r.enabled?(r.mqtt_connected?'<span class="pill good">⌁ MQTT 已连接</span>':'<span class="pill attn">MQTT 等待连接</span>'):'<span class="pill">未启用监控</span>',event=r.polling?`<span class="pill busy">正在轮询 · ${why}</span>`:'<span class="pill">等待下一事件</span>',attention=bad.length?`<span class="pill bad">${bad.length} 台需关注</span>`:hasState?'<span class="pill good">当前无异常</span>':'<span class="pill">等待首次检测</span>',cards=r.switches.map(sw=>{const st=sw.state,label=!st?'<span class="pill">尚未检测</span>':st.reachable?'<span class="pill good">上次检测可达</span>':'<span class="pill bad">状态不可达</span>',enabled=st&&st.reachable?`${st.enabled_ports} / ${st.physical_ports}`:'未知',powered=st&&st.reachable?String(st.on_ports):'未知',power=st&&st.reachable?`${Number(st.used_watts).toFixed(1)} W`:'未知';return`<div class="switch-card ${st&&!st.reachable?'attention':''}"><input class="switch-check swcheck" type="checkbox" data-room="${esc(r.name)}" data-sw="${esc(sw.name)}" title="选择后仅操作该交换机"><div class="switch-name">${esc(sw.name)}</div>${label}<div class="switch-stat"><span>PoE 已启用端口</span><strong>${enabled}</strong></div><div class="switch-stat"><span>当前供电口</span><strong>${powered}</strong></div><div class="switch-stat"><span>供电功率</span><strong>${power}</strong></div><div class="switch-stat"><span>公网映射</span><strong>${esc((rc?.ssh_host||''))+':'+sw.port}</strong></div></div>`}).join(''),eventTime=r.last_event_at?new Date(r.last_event_at*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'—';$('roomDetail').innerHTML=`<div class="room-head"><div class="room-head-main"><div class="room-title">${esc(r.name)}</div><div class="room-meta">中控 ${esc(rc?.controller_ip||'未配置')} · ${r.switches.length} 台交换机</div><div class="room-badges">${mqtt}<span class="pill ${rc?.auto_repair===false?'':'good'}">自动补发${rc?.auto_repair===false?'关闭':'开启'}</span>${event}${attention}</div></div><div class="buttons"><button class="btn" onclick="testPoll()">测试轮询</button><button class="btn" onclick="manualPoe(true)">开启 PoE</button><button class="btn warn" onclick="manualPoe(false)">关闭 PoE</button></div></div><div class="smallnote" style="margin-top:10px">人工测试只读、不补发；自动轮询仍只由 MQTT 上下课事件触发。</div><div class="switch-title">交换机状态</div><div class="switch-grid">${cards}</div><div class="event-box"><div class="event-title">ⓘ 最近一次事件</div><div>${eventTime} · ${esc(r.last_event_summary||'尚无事件记录')}</div><div class="event-time">最近一次状态读取：${r.last_poll_wall_time?new Date(r.last_poll_wall_time*1000).toLocaleString('zh-CN'):'尚未读取'}${r.last_poll_duration?'，耗时 '+Number(r.last_poll_duration).toFixed(2)+' 秒':''}</div></div>`}drawLogs();$('clock').textContent=s.server_time}
async function refresh(){try{draw(await fetch('/api/snapshot',{cache:'no-store'}).then(r=>r.json()))}catch(e){toast('无法连接本机后台：'+e.message,true)}}
loadConfig().then(refresh);setInterval(refresh,1500);
</script></body></html>'''


def main() -> int:
    setup_logging(RUNTIME.config, BASE_DIR)
    logging.getLogger().addHandler(RUNTIME.ring)
    web_config = RUNTIME.config.get("web", {})
    host = web_config.get("host", "127.0.0.1")
    port = int(web_config.get("port", 8765))
    server = ExclusiveThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    logging.info("Web 管理台已启动：%s", url)
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        RUNTIME.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
