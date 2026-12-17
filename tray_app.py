# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import threading
import webbrowser
from pathlib import Path
from urllib.request import urlopen

import pystray
import tkinter as tk
from PIL import Image, ImageDraw
from tkinter import messagebox, simpledialog, ttk

from main import setup_logging
from web_ui import ExclusiveThreadingHTTPServer, Handler, RUNTIME

BASE_DIR = Path(__file__).resolve().parent


class ExistingInstanceError(RuntimeError):
    pass


def is_guard_web(url: str) -> bool:
    try:
        with urlopen(url, timeout=1.2) as response:
            body = response.read(65536).decode("utf-8", errors="ignore")
        return "多教室 PoE Guard" in body
    except Exception:
        return False


def make_icon(color: str) -> Image.Image:
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((3, 3, 61, 61), radius=14, fill="#17324d", outline="#8ec5ff", width=2)
    draw.ellipse((39, 8, 55, 24), fill=color, outline="#ffffff", width=2)
    draw.line((18, 18, 18, 47), fill="#ffffff", width=7)
    draw.arc((16, 15, 46, 39), start=260, end=100, fill="#ffffff", width=7)
    return image


class TrayApp:
    def __init__(self):
        setup_logging(RUNTIME.config, BASE_DIR)
        logging.getLogger().addHandler(RUNTIME.ring)
        web_config = RUNTIME.config.get("web", {})
        self.host = web_config.get("host", "127.0.0.1")
        self.port = int(web_config.get("port", 8765))
        self.url = f"http://{self.host}:{self.port}/"
        try:
            self.server = ExclusiveThreadingHTTPServer((self.host, self.port), Handler)
        except OSError as exc:
            if is_guard_web(self.url):
                raise ExistingInstanceError(self.url) from exc
            self.server, fallback_port = self._bind_fallback_port(self.port)
            old_port = self.port
            self.port = fallback_port
            self.url = f"http://{self.host}:{self.port}/"
            try:
                with RUNTIME.lock:
                    old_web_config = dict(RUNTIME.config.get("web", {}))
                    RUNTIME.config.setdefault("web", {})["host"] = self.host
                    RUNTIME.config["web"]["port"] = self.port
                    try:
                        RUNTIME.save_config()
                    except Exception:
                        RUNTIME.config["web"] = old_web_config
                        raise
            except Exception:
                self.server.server_close()
                raise
            logging.warning("端口 %s 已被其他程序占用，Web 管理台已自动改用端口 %s", old_port, self.port)
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.5},
            daemon=True, name="web-server",
        )
        self.server_thread.start()
        logging.info("Web 管理台已启动：%s", self.url)

        self.root = tk.Tk()
        self.root.title("多教室 PoE Guard - 服务状态")
        self.root.geometry("620x420")
        self.root.minsize(560, 380)
        self.root.configure(bg="#eef3f8")
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<Unmap>", self._on_unmap)
        self.exiting = False
        self._build_ui()

        self.icon_off = make_icon("#f59e0b")
        self.icon_on = make_icon("#10b981")
        self.icon_error = make_icon("#ef4444")
        self.tray = pystray.Icon(
            "MultiClassroomPoEGuard", self.icon_off, "多教室 PoE Guard",
            menu=pystray.Menu(
                pystray.MenuItem("显示服务状态", self._tray_show, default=True),
                pystray.MenuItem("打开 Web 管理台", self._tray_open_web),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出程序", self._tray_exit),
            ),
        )
        threading.Thread(target=self.tray.run, daemon=True, name="system-tray").start()
        self.root.after(300, self.refresh)
        self.root.after(0, self._start_from_environment)

    def _start_from_environment(self):
        if RUNTIME.missing_passwords():
            logging.info("请在服务状态窗口点击「启动后台守护」输入连接密码")
            return
        self.start_guard()

    def start_guard(self):
        if RUNTIME.running:
            return
        passwords = {}
        for service, label in RUNTIME.missing_passwords():
            password = simpledialog.askstring(
                "启动后台守护", f"请输入{label}密码", show="*", parent=self.root,
            )
            if not password:
                return
            passwords[service] = password
        try:
            RUNTIME.start(passwords.get("mqtt", ""), passwords.get("ssh", ""))
        except Exception as exc:
            messagebox.showerror("后台守护启动失败", str(exc), parent=self.root)

    def _bind_fallback_port(self, occupied_port: int):
        for offset in range(1, 101):
            candidate = 1024 + ((occupied_port - 1024 + offset) % (65535 - 1024 + 1))
            try:
                return ExclusiveThreadingHTTPServer((self.host, candidate), Handler), candidate
            except OSError:
                continue
        raise OSError(f"端口 {occupied_port} 已被占用，且未找到可用的备用端口")

    def _build_ui(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Title.TLabel", background="#17324d", foreground="white", font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Sub.TLabel", background="#17324d", foreground="#b9d6ee", font=("Microsoft YaHei UI", 9))
        style.configure("Card.TFrame", background="white")
        style.configure("CardTitle.TLabel", background="white", foreground="#64748b", font=("Microsoft YaHei UI", 9))
        style.configure("CardValue.TLabel", background="white", foreground="#17324d", font=("Microsoft YaHei UI", 14, "bold"))
        style.configure("TButton", font=("Microsoft YaHei UI", 9), padding=(10, 7))

        header = ttk.Frame(self.root, style="Card.TFrame")
        header.pack(fill="x")
        title_area = tk.Frame(header, bg="#17324d", padx=18, pady=13)
        title_area.pack(fill="x")
        ttk.Label(title_area, text="多教室 PoE Guard", style="Title.TLabel").pack(side="left")
        self.header_status = ttk.Label(title_area, text="● 服务准备中", style="Sub.TLabel")
        self.header_status.pack(side="right")
        ttk.Button(header, text="启动后台守护", command=self.start_guard).pack(side="left", padx=8, pady=4)
        ttk.Button(header, text="打开 Web 管理台", command=self.open_web).pack(side="left", padx=8, pady=4)

        content = tk.Frame(self.root, bg="#eef3f8", padx=14, pady=12)
        content.pack(fill="both", expand=True)
        cards = tk.Frame(content, bg="#eef3f8")
        cards.pack(fill="x")
        cards.grid_columnconfigure((0, 1, 2), weight=1, uniform="status")
        self.guard_value, self.guard_detail = self._card(cards, 0, "后台守护")
        self.mqtt_value, self.mqtt_detail = self._card(cards, 1, "MQTT 服务")
        self.api_value, self.api_detail = self._card(cards, 2, "试剂柜 API")

        summary = tk.Frame(content, bg="white", highlightbackground="#d9e3ee", highlightthickness=1)
        summary.pack(fill="x", pady=(12, 10))
        self.summary_text = tk.StringVar(value="正在读取教室状态……")
        tk.Label(summary, textvariable=self.summary_text, bg="white", fg="#334155", anchor="w", padx=13, pady=9, font=("Microsoft YaHei UI", 9)).pack(fill="x")

        log_frame = tk.Frame(content, bg="#0f172a", highlightbackground="#23364d", highlightthickness=1)
        log_frame.pack(fill="both", expand=True)
        self.log_box = tk.Text(log_frame, height=9, bg="#0f172a", fg="#d7e3f4", font=("Consolas", 9), relief="flat", padx=10, pady=8, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True)

        buttons = tk.Frame(content, bg="#eef3f8")
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="打开 Web 管理台", command=self.open_web).pack(side="left")
        ttk.Button(buttons, text="最小化到托盘", command=self.hide_to_tray).pack(side="left", padx=8)
        ttk.Button(buttons, text="退出程序", command=self.confirm_exit).pack(side="right")
        self.port_button = ttk.Button(buttons, text="应用", command=self.change_port)
        self.port_button.pack(side="right", padx=(6, 12))
        self.port_var = tk.StringVar(value=str(self.port))
        ttk.Entry(buttons, textvariable=self.port_var, width=8).pack(side="right")
        tk.Label(buttons, text="访问端口", bg="#eef3f8", fg="#64748b", font=("Microsoft YaHei UI", 9)).pack(side="right", padx=(10, 6))

    def _card(self, parent, column: int, title: str):
        frame = tk.Frame(parent, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=12, pady=9)
        frame.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 5, 0 if column == 2 else 5))
        tk.Label(frame, text=title, bg="white", fg="#64748b", anchor="w", font=("Microsoft YaHei UI", 9)).pack(fill="x")
        value = tk.Label(frame, text="● 待检测", bg="white", fg="#64748b", anchor="w", font=("Microsoft YaHei UI", 13, "bold"))
        value.pack(fill="x", pady=(4, 1))
        detail = tk.Label(frame, text="—", bg="white", fg="#94a3b8", anchor="w", font=("Microsoft YaHei UI", 8), wraplength=160)
        detail.pack(fill="x")
        return value, detail

    @staticmethod
    def _state_text(state: str) -> tuple[str, str]:
        return {
            "ONLINE": ("● 在线", "#059669"),
            "OFFLINE": ("● 离线", "#dc2626"),
            "DISABLED": ("● 已关闭", "#64748b"),
            "UNKNOWN": ("● 待检测", "#d97706"),
        }.get(state, (f"● {state}", "#64748b"))

    def refresh(self):
        if self.exiting:
            return
        try:
            snap = RUNTIME.snapshot()
            if snap["running"]:
                self.guard_value.configure(text="● 运行中", fg="#059669")
                self.guard_detail.configure(text="核心监控线程正常")
            else:
                self.guard_value.configure(text="● 已停止", fg="#d97706")
                self.guard_detail.configure(text=snap.get("last_error") or "请在 Web 页面启动监控")
            for item, value, detail in (
                (snap["services"]["mqtt"], self.mqtt_value, self.mqtt_detail),
                (snap["services"]["api"], self.api_value, self.api_detail),
            ):
                text, color = self._state_text(item["state"])
                value.configure(text=text, fg=color)
                detail.configure(text=item.get("detail", "—"))
            enabled = [room for room in snap["rooms"] if room["enabled"]]
            connected = sum(room["mqtt_connected"] for room in enabled)
            active = [room["name"] for room in enabled if room["polling"]]
            active_text = "、".join(active) if active else "无"
            self.summary_text.set(f"已启用教室：{len(enabled)}　MQTT 已连接：{connected}/{len(enabled)}　正在轮询：{active_text}　Web：{self.url}")
            mqtt_state = snap["services"]["mqtt"]["state"]
            if snap["running"] and mqtt_state != "OFFLINE":
                self.header_status.configure(text="● 守护运行中", foreground="#a7f3d0")
                self.tray.icon = self.icon_on
                self.tray.title = f"PoE Guard：运行中｜MQTT {connected}/{len(enabled)}"
            elif mqtt_state == "OFFLINE" or snap.get("last_error"):
                self.header_status.configure(text="● 服务异常", foreground="#fecaca")
                self.tray.icon = self.icon_error
                self.tray.title = "PoE Guard：服务异常"
            else:
                self.header_status.configure(text="● 等待启动监控", foreground="#fde68a")
                self.tray.icon = self.icon_off
                self.tray.title = "PoE Guard：Web 管理台已启动"
            lines = snap["logs"][-10:]
            log_text = "\n".join(f"{item['time']} [{item['level']}] {item['message']}" for item in lines)
            if not self.log_box.tag_ranges("sel") and self.log_box.get("1.0", "end-1c") != log_text:
                self.log_box.configure(state="normal")
                self.log_box.delete("1.0", "end")
                self.log_box.insert("end", log_text)
                self.log_box.configure(state="disabled")
                self.log_box.see("end")
        except Exception as exc:
            self.header_status.configure(text="● 状态读取失败", foreground="#fecaca")
            logging.error("托盘状态窗口刷新失败：%s", exc)
        self.root.after(1500, self.refresh)

    def open_web(self):
        webbrowser.open(self.url)

    def change_port(self):
        try:
            new_port = int(self.port_var.get().strip())
            if not 1024 <= new_port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror("端口无效", "访问端口必须是 1024～65535 之间的整数。")
            self.port_var.set(str(self.port))
            return
        if new_port == self.port:
            messagebox.showinfo("端口未变化", f"Web 管理台当前已使用端口 {self.port}。")
            return
        self.port_button.configure(state="disabled")

        def worker():
            new_server = None
            try:
                new_server = ExclusiveThreadingHTTPServer((self.host, new_port), Handler)
                new_thread = threading.Thread(
                    target=new_server.serve_forever, kwargs={"poll_interval": 0.5},
                    daemon=True, name="web-server",
                )
                new_thread.start()
                old_server = self.server
                old_port = self.port
                with RUNTIME.lock:
                    old_web_config = dict(RUNTIME.config.get("web", {}))
                    RUNTIME.config.setdefault("web", {})["host"] = self.host
                    RUNTIME.config["web"]["port"] = new_port
                    try:
                        RUNTIME.save_config()
                    except Exception:
                        RUNTIME.config["web"] = old_web_config
                        raise
                self.server = new_server
                self.server_thread = new_thread
                self.port = new_port
                self.url = f"http://{self.host}:{self.port}/"
                old_server.shutdown()
                old_server.server_close()
                logging.info("Web 管理台访问端口已从 %s 修改为 %s：%s", old_port, self.port, self.url)
                self.root.after(0, lambda: self._port_changed_ok(old_port))
            except Exception as exc:
                if new_server is not None and new_server is not self.server:
                    try:
                        new_server.shutdown()
                        new_server.server_close()
                    except Exception:
                        pass
                logging.error("修改 Web 访问端口失败：%s", exc)
                self.root.after(0, lambda: self._port_changed_failed(str(exc)))

        threading.Thread(target=worker, daemon=True, name="change-web-port").start()

    def _port_changed_ok(self, old_port: int):
        self.port_var.set(str(self.port))
        self.port_button.configure(state="normal")
        messagebox.showinfo(
            "访问端口已修改",
            f"Web 管理台已从端口 {old_port} 切换到 {self.port}。\n\n新地址：{self.url}",
        )
        self.open_web()

    def _port_changed_failed(self, detail: str):
        self.port_var.set(str(self.port))
        self.port_button.configure(state="normal")
        messagebox.showerror(
            "修改端口失败",
            f"新端口无法使用，Web 管理台继续保留在原端口 {self.port}。\n\n原因：{detail}",
        )

    def hide_to_tray(self):
        if not self.exiting:
            self.root.withdraw()

    def _on_unmap(self, _event):
        if not self.exiting and self.root.state() == "iconic":
            self.root.after(10, self.root.withdraw)

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _tray_show(self, _icon=None, _item=None):
        self.root.after(0, self.show_window)

    def _tray_open_web(self, _icon=None, _item=None):
        self.root.after(0, self.open_web)

    def _tray_exit(self, _icon=None, _item=None):
        self.root.after(0, self.exit)

    def confirm_exit(self):
        if messagebox.askyesno("退出程序", "退出会停止 Web 管理台和所有教室监控，确定继续吗？"):
            self.exit()

    def exit(self):
        if self.exiting:
            return
        self.exiting = True
        logging.info("正在退出 PoE Guard")
        RUNTIME.stop()
        self.server.shutdown()
        self.server.server_close()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main() -> int:
    try:
        app = TrayApp()
    except ExistingInstanceError as exc:
        url = str(exc)
        webbrowser.open(url)
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("PoE Guard 已在运行", f"检测到已有 PoE Guard 实例，已为你打开管理台：\n\n{url}")
        root.destroy()
        return 0
    except OSError as exc:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("PoE Guard 启动失败", f"无法启动本机 Web 服务：{exc}\n\n可能已有一个实例正在运行。")
        root.destroy()
        return 1
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
