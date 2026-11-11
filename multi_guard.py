from __future__ import annotations

import copy
import logging
import signal
import threading
from pathlib import Path
from typing import Any

from main import Guard, load_config, setup_logging


def make_room_config(config: dict[str, Any], room: dict[str, Any], primary: bool) -> dict[str, Any]:
    result = copy.deepcopy(config)
    result.pop("rooms", None)
    result["room"] = room["name"]
    result["controller_ip"] = room["controller_ip"]
    result["mqtt"]["topic"] = f"Avtronsys/{room['controller_ip']}/device_push"
    result["ssh"]["host"] = room["ssh_host"]
    result["switches"] = copy.deepcopy(room["switches"])
    result["auto_repair"] = room.get("auto_repair", True)
    # MQTT/API 健康检查与 08:00 日报属于全局任务，只由第一间房负责运行。
    result["service_watchdog"]["enabled"] = primary and config.get("service_watchdog", {}).get("enabled", True)
    result["notify"]["daily_fault_report"] = primary and config.get("notify", {}).get("daily_fault_report", True)
    return result


class MultiRoomGuard:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        enabled = [room for room in config.get("rooms", []) if room.get("enabled")]
        if not enabled:
            raise ValueError("至少启用一个教室")
        invalid = [room.get("name", "未命名") for room in enabled if not room.get("ssh_host") or not room.get("controller_ip")]
        if invalid:
            raise ValueError("已启用但未填写中控 IP 或交换机公网 IP：" + "、".join(invalid))
        self.guards = [Guard(make_room_config(config, room, index == 0)) for index, room in enumerate(enabled)]
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []

    def run(self):
        logging.info("多教室守护启动：已启用 %s 间教室，不使用随机错峰或全局并发队列", len(self.guards))
        for guard in self.guards:
            thread = threading.Thread(target=self._run_one, args=(guard,), daemon=True, name=f"room-{guard.config['room']}")
            self.threads.append(thread)
            thread.start()
        try:
            while not self.stop_event.wait(1):
                if not any(thread.is_alive() for thread in self.threads):
                    break
        finally:
            self.stop()
            for thread in self.threads:
                thread.join(timeout=5)
            logging.info("多教室守护已停止")

    @staticmethod
    def _run_one(guard: Guard):
        try:
            guard.run()
        except Exception:
            logging.exception("[%s] 守护线程异常退出", guard.config["room"])

    def stop(self):
        self.stop_event.set()
        for guard in self.guards:
            guard.stop_event.set()

    def status_rows(self):
        rows = []
        for guard in self.guards:
            for state in guard._cached_states():
                rows.append((guard.config["room"], state))
        return rows


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="多教室 MQTT + H3C PoE 自动补发守护程序")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    path = Path(args.config).resolve()
    config = load_config(path)
    setup_logging(config, path.parent)
    manager = MultiRoomGuard(config)
    signal.signal(signal.SIGINT, lambda *_: manager.stop())
    signal.signal(signal.SIGTERM, lambda *_: manager.stop())
    if args.check_only:
        for guard in manager.guards:
            guard._log_states(guard.inspect_all())
        manager.stop()
        return 0
    manager.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
