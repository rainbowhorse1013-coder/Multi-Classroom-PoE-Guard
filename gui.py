from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from main import Guard, WeComNotifier, load_config, setup_logging
from multi_guard import MultiRoomGuard, make_room_config
from table_import import load_rooms

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


class QueueHandler(logging.Handler):
    def __init__(self, target):
        super().__init__()
        self.target = target
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.target.put(self.format(record))


class GuardGUI:
    def __init__(self, root):
        self.root = root
        self.config = load_config(CONFIG_PATH)
        self.manager = None
        self.manager_thread = None
        self.selected_index = -1
        self.log_queue = queue.Queue()
        self.queue_handler = QueueHandler(self.log_queue)
        logging.getLogger().addHandler(self.queue_handler)
        root.title("多教室 PoE 自动补发守护程序")
        root.geometry("1280x760")
        root.minsize(1100, 680)
        self._configure_style()
        self._build_ui()
        self._load_common()
        self.room_combo.current(0)
        self._room_changed()
        root.after(200, self._drain_logs)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_style(self):
        self.root.configure(background="#EEF3F8")
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#EEF3F8")
        style.configure("Header.TFrame", background="#17324D")
        style.configure("Header.TLabel", background="#17324D", foreground="#FFFFFF")
        style.configure("Status.TLabel", background="#17324D", foreground="#A7F3D0")
        style.configure("TLabelframe", background="#F8FAFC", bordercolor="#CBD5E1", relief="solid")
        style.configure("TLabelframe.Label", background="#F8FAFC", foreground="#17324D", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TLabel", background="#F8FAFC", foreground="#334155", font=("Microsoft YaHei UI", 9))
        style.configure("TCheckbutton", background="#F8FAFC", foreground="#334155")
        style.configure("TButton", font=("Microsoft YaHei UI", 9), padding=(9, 6))
        style.configure("Accent.TButton", background="#2563EB", foreground="#FFFFFF")
        style.map("Accent.TButton", background=[("active", "#1D4ED8"), ("disabled", "#94A3B8")])
        style.configure("Danger.TButton", foreground="#B91C1C")
        style.configure("Treeview", background="#FFFFFF", fieldbackground="#FFFFFF", foreground="#1E293B", rowheight=28, borderwidth=0)
        style.configure("Treeview.Heading", background="#E2E8F0", foreground="#17324D", font=("Microsoft YaHei UI", 9, "bold"), padding=(6, 7))
        style.map("Treeview", background=[("selected", "#DBEAFE")], foreground=[("selected", "#1E3A8A")])

    def _build_ui(self):
        header = ttk.Frame(self.root, padding=(18, 13), style="Header.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="多教室 PoE Guard", font=("Microsoft YaHei UI", 18, "bold"), style="Header.TLabel").pack(side="left")
        self.status_var = tk.StringVar(value="● 已停止")
        ttk.Label(header, textvariable=self.status_var, font=("Microsoft YaHei UI", 11, "bold"), style="Status.TLabel").pack(side="right")

        panes = ttk.Panedwindow(self.root, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        left = ttk.Frame(panes, width=440, padding=10)
        right = ttk.Frame(panes, padding=(10, 0, 0, 0))
        panes.add(left, weight=0)
        panes.add(right, weight=1)

        common = ttk.LabelFrame(left, text=" 公共连接 ", padding=10)
        common.pack(fill="x", pady=(0, 8))
        self.mqtt_info = tk.StringVar()
        ttk.Label(common, textvariable=self.mqtt_info, wraplength=390).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(common, text="MQTT 密码").grid(row=1, column=0, sticky="e", padx=5, pady=4)
        self.mqtt_password = tk.StringVar()
        ttk.Entry(common, textvariable=self.mqtt_password, show="●", width=28).grid(row=1, column=1, sticky="ew")
        ttk.Label(common, text="SSH 密码").grid(row=2, column=0, sticky="e", padx=5, pady=4)
        self.ssh_password = tk.StringVar()
        ttk.Entry(common, textvariable=self.ssh_password, show="●", width=28).grid(row=2, column=1, sticky="ew")
        self.wecom_notify = tk.BooleanVar(value=True)
        ttk.Checkbutton(common, text="启用企业微信通知", variable=self.wecom_notify).grid(row=3, column=1, sticky="w", pady=4)
        self.api_monitor_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(common, text="启用试剂柜 API 监控", variable=self.api_monitor_enabled, command=self._api_monitor_changed).grid(row=4, column=1, sticky="w", pady=4)
        self.mqtt_health_var = tk.StringVar(value="MQTT 健康：尚未检测")
        self.api_health_var = tk.StringVar(value="试剂柜 API：尚未检测")
        ttk.Label(common, textvariable=self.mqtt_health_var, wraplength=390).grid(row=5, column=0, columnspan=2, sticky="w", pady=(7, 2))
        ttk.Label(common, textvariable=self.api_health_var, wraplength=390).grid(row=6, column=0, columnspan=2, sticky="w", pady=2)
        common.columnconfigure(1, weight=1)

        room_box = ttk.LabelFrame(left, text=" 教室配置 ", padding=10)
        room_box.pack(fill="x", pady=8)
        self.room_combo = ttk.Combobox(room_box, state="readonly", width=23)
        self.room_combo.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.room_combo.bind("<<ComboboxSelected>>", self._room_changed)
        ttk.Button(room_box, text="新增", command=self.add_room).grid(row=0, column=2, padx=4)
        ttk.Button(room_box, text="删除", command=self.delete_room).grid(row=0, column=3, padx=4)
        self.room_enabled = tk.BooleanVar()
        self.auto_repair = tk.BooleanVar()
        ttk.Checkbutton(room_box, text="启用监控", variable=self.room_enabled).grid(row=1, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(room_box, text="自动补发", variable=self.auto_repair).grid(row=1, column=2, columnspan=2, sticky="w")

        self.room_name = tk.StringVar()
        self.controller_ip = tk.StringVar()
        self.ssh_host = tk.StringVar()
        self.switch_count = tk.IntVar(value=4)
        fields = (("教室名称", self.room_name), ("中控 IP", self.controller_ip), ("交换机公网 IP", self.ssh_host))
        for row, (label, var) in enumerate(fields, 2):
            ttk.Label(room_box, text=label).grid(row=row, column=0, sticky="e", padx=5, pady=4)
            ttk.Entry(room_box, textvariable=var).grid(row=row, column=1, columnspan=3, sticky="ew", pady=4)
        ttk.Label(room_box, text="交换机数量").grid(row=5, column=0, sticky="e", padx=5, pady=4)
        count_box = ttk.Combobox(room_box, textvariable=self.switch_count, values=(1, 2, 3, 4), state="readonly", width=8)
        count_box.grid(row=5, column=1, sticky="w")
        count_box.bind("<<ComboboxSelected>>", lambda _e: self._update_port_states())
        self.topic_preview = tk.StringVar()
        ttk.Label(room_box, text="自动 Topic").grid(row=6, column=0, sticky="ne", padx=5, pady=4)
        ttk.Label(room_box, textvariable=self.topic_preview, wraplength=300, foreground="#365f91").grid(row=6, column=1, columnspan=3, sticky="w", pady=4)
        self.controller_ip.trace_add("write", lambda *_: self._update_topic_preview())
        room_box.columnconfigure(1, weight=1)

        ports = ttk.LabelFrame(left, text=" SSH 映射端口 ", padding=8)
        ports.pack(fill="x", pady=8)
        self.port_vars = []
        self.port_entries = []
        for index in range(4):
            ttk.Label(ports, text=f"交换机{index + 1}").grid(row=index, column=0, sticky="e", padx=6, pady=3)
            var = tk.StringVar(value=str(21 + index))
            entry = ttk.Entry(ports, textvariable=var, width=12)
            entry.grid(row=index, column=1, sticky="w", pady=3)
            self.port_vars.append(var)
            self.port_entries.append(entry)

        actions = ttk.LabelFrame(left, text=" 操作 ", padding=8)
        actions.pack(fill="x", pady=8)
        ttk.Button(actions, text="保存全部配置", command=self.save_config).grid(row=0, column=0, sticky="ew", padx=3, pady=3)
        self.check_button = ttk.Button(actions, text="测试当前教室", command=self.check_now)
        self.check_button.grid(row=0, column=1, sticky="ew", padx=3, pady=3)
        self.start_button = ttk.Button(actions, text="启动监控", command=self.start_guard, style="Accent.TButton")
        self.start_button.grid(row=1, column=0, sticky="ew", padx=3, pady=3)
        self.stop_button = ttk.Button(actions, text="停止监控", command=self.stop_guard, state="disabled")
        self.stop_button.grid(row=1, column=1, sticky="ew", padx=3, pady=3)
        ttk.Button(actions, text="测试企微", command=self.test_wecom).grid(row=2, column=0, sticky="ew", padx=3, pady=3)
        ttk.Button(actions, text="清空日志", command=self.clear_log).grid(row=2, column=1, sticky="ew", padx=3, pady=3)
        ttk.Button(actions, text="导入 Excel / CSV", command=self.import_rooms, style="Accent.TButton").grid(row=3, column=0, sticky="ew", padx=3, pady=3)
        ttk.Button(actions, text="打开导入模板", command=self.open_template).grid(row=3, column=1, sticky="ew", padx=3, pady=3)
        self.poe_on_button = ttk.Button(actions, text="手动开启 PoE", command=lambda: self.manual_poe(True))
        self.poe_on_button.grid(row=4, column=0, sticky="ew", padx=3, pady=3)
        self.poe_off_button = ttk.Button(actions, text="手动关闭 PoE", command=lambda: self.manual_poe(False), style="Danger.TButton")
        self.poe_off_button.grid(row=4, column=1, sticky="ew", padx=3, pady=3)
        actions.columnconfigure(0, weight=1)
        actions.columnconfigure(1, weight=1)

        state_box = ttk.LabelFrame(right, text=" 交换机状态 ", padding=8)
        state_box.pack(fill="x", pady=(0, 8))
        columns = ("room", "name", "hostport", "reachable", "enabled", "powered", "watts", "detail")
        self.tree = ttk.Treeview(state_box, columns=columns, show="headings", height=9, selectmode="extended")
        headings = {"room":"教室", "name":"交换机", "hostport":"公网映射", "reachable":"连接", "enabled":"PoE启用", "powered":"供电口", "watts":"功率", "detail":"详情"}
        widths = {"room":100, "name":72, "hostport":145, "reachable":55, "enabled":70, "powered":60, "watts":60, "detail":220}
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], anchor="w" if column in ("room", "hostport", "detail") else "center")
        self.tree.pack(fill="x")

        log_box = ttk.LabelFrame(right, text=" 实时日志 ", padding=8)
        log_box.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_box, wrap="word", state="disabled", font=("Consolas", 9), background="#0F172A", foreground="#D7E3F4", insertbackground="#FFFFFF", selectbackground="#334155", relief="flat", padx=10, pady=8)
        scrollbar = ttk.Scrollbar(log_box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def _load_common(self):
        mqtt_cfg = self.config["mqtt"]
        self.mqtt_info.set(f"MQTT：{mqtt_cfg['host']}:{mqtt_cfg['port']}  用户：{mqtt_cfg['username']}")
        self.wecom_notify.set(self.config.get("notify", {}).get("enabled", True))
        self.api_monitor_enabled.set(self.config.get("service_watchdog", {}).get("api_enabled", True))
        self._refresh_room_names()

    def _api_monitor_changed(self):
        enabled = self.api_monitor_enabled.get()
        self.config.setdefault("service_watchdog", {})["api_enabled"] = enabled
        if self.manager and self.manager.guards:
            watchdog = self.manager.guards[0].service_watchdog
            watchdog.config["api_enabled"] = enabled
            if not enabled:
                watchdog.states["api"] = "DISABLED"
                watchdog.last_details["api"] = "已手动关闭监控"

    def _refresh_room_names(self):
        self.room_combo["values"] = [room["name"] for room in self.config["rooms"]]

    def _update_topic_preview(self):
        self.topic_preview.set(f"Avtronsys/{self.controller_ip.get().strip()}/device_push")

    def _update_port_states(self):
        count = int(self.switch_count.get())
        for index, entry in enumerate(self.port_entries):
            entry.configure(state="normal" if index < count else "disabled")

    def _store_selected_room(self):
        if self.selected_index < 0:
            return
        room = self.config["rooms"][self.selected_index]
        name = self.room_name.get().strip()
        controller = self.controller_ip.get().strip()
        count = int(self.switch_count.get())
        if not name:
            raise ValueError("教室名称不能为空")
        ports = [int(self.port_vars[index].get()) for index in range(count)]
        if len(set(ports)) != count:
            raise ValueError(f"{name} 的交换机映射端口不能重复")
        room.update({
            "name": name,
            "controller_ip": controller,
            "mqtt_topic": f"Avtronsys/{controller}/device_push",
            "ssh_host": self.ssh_host.get().strip(),
            "enabled": self.room_enabled.get(),
            "auto_repair": self.auto_repair.get(),
            "switches": [
                {"name": f"交换机{index + 1}", "port": port, "physical_ports": 24}
                for index, port in enumerate(ports)
            ],
        })

    def _room_changed(self, _event=None):
        try:
            self._store_selected_room()
        except Exception:
            pass
        self.selected_index = self.room_combo.current()
        room = self.config["rooms"][self.selected_index]
        self.room_name.set(room["name"])
        self.controller_ip.set(room.get("controller_ip", ""))
        self.ssh_host.set(room.get("ssh_host", ""))
        self.room_enabled.set(room.get("enabled", False))
        self.auto_repair.set(room.get("auto_repair", True))
        self.switch_count.set(len(room.get("switches", [])) or 1)
        for index in range(4):
            value = room["switches"][index]["port"] if index < len(room["switches"]) else 21 + index
            self.port_vars[index].set(str(value))
        self._update_port_states()
        self._update_topic_preview()

    def add_room(self):
        try:
            self._store_selected_room()
        except Exception as exc:
            messagebox.showerror("配置错误", str(exc))
            return
        number = len(self.config["rooms"]) + 1
        self.config["rooms"].append({
            "name": f"新教室{number}", "controller_ip": "", "mqtt_topic": "",
            "enabled": False, "ssh_host": "", "auto_repair": True,
            "switches": [{"name": f"交换机{i}", "port": 20 + i, "physical_ports": 24} for i in range(1, 5)],
        })
        self._refresh_room_names()
        self.selected_index = -1
        self.room_combo.current(len(self.config["rooms"]) - 1)
        self._room_changed()

    def delete_room(self):
        if len(self.config["rooms"]) <= 1:
            messagebox.showwarning("无法删除", "至少保留一个教室配置。")
            return
        room = self.config["rooms"][self.selected_index]
        if not messagebox.askyesno("删除教室", f"确定删除“{room['name']}”吗？"):
            return
        del self.config["rooms"][self.selected_index]
        self._refresh_room_names()
        self.selected_index = -1
        self.room_combo.current(0)
        self._room_changed()
        self._rebuild_tree()

    def import_rooms(self):
        if self.manager_thread and self.manager_thread.is_alive():
            messagebox.showwarning("监控运行中", "请先停止监控再导入教室配置。")
            return
        path = filedialog.askopenfilename(
            title="导入教室配置",
            initialdir=str(BASE_DIR),
            filetypes=(("Excel 工作簿", "*.xlsx *.xlsm"), ("CSV 文件", "*.csv"), ("所有文件", "*.*")),
        )
        if not path:
            return
        try:
            self._store_selected_room()
            imported = load_rooms(path)
            existing = {room["name"]: room for room in self.config["rooms"]}
            replaced = sum(room["name"] in existing for room in imported)
            summary = f"读取到 {len(imported)} 间教室。\n同名覆盖：{replaced} 间\n新增：{len(imported) - replaced} 间\n\n是否导入？"
            if not messagebox.askyesno("确认导入", summary):
                return
            for room in imported:
                existing[room["name"]] = room
            self.config["rooms"] = list(existing.values())
            self._refresh_room_names()
            self.selected_index = -1
            self.room_combo.current(next(i for i, room in enumerate(self.config["rooms"]) if room["name"] == imported[0]["name"]))
            self._room_changed()
            if not self.save_config(quiet=True):
                return
            messagebox.showinfo("导入成功", f"已导入 {len(imported)} 间教室，其中覆盖 {replaced} 间、新增 {len(imported) - replaced} 间。")
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def open_template(self):
        template = BASE_DIR / "教室批量导入模板.xlsx"
        if not template.exists():
            messagebox.showerror("模板不存在", "未找到教室批量导入模板.xlsx，请重新解压完整程序包。")
            return
        os.startfile(template)

    def manual_poe(self, turn_on):
        try:
            if not self.save_config(quiet=True):
                return
            self._set_passwords()
            room = self.config["rooms"][self.selected_index]
            if not room.get("ssh_host"):
                raise ValueError("请先填写当前教室的交换机公网 IP")
            selected_names = {
                item.split("|", 1)[1]
                for item in self.tree.selection()
                if item.startswith(room["name"] + "|")
            }
            targets = [switch for switch in room["switches"] if not selected_names or switch["name"] in selected_names]
            target_text = "、".join(switch["name"] for switch in targets)
            action = "开启" if turn_on else "关闭"
            if not messagebox.askyesno(
                f"确认{action} PoE",
                f"教室：{room['name']}\n目标：{target_text}\n动作：{action}全部物理端口 PoE\n\n确定继续吗？",
            ):
                return
            guard = None
            temporary = False
            if self.manager_thread and self.manager_thread.is_alive() and self.manager:
                guard = next((item for item in self.manager.guards if item.config["room"] == room["name"]), None)
            if guard and guard.polling_active:
                raise RuntimeError("当前教室正在执行 MQTT 事件轮询，请等待本轮结束后再手动操作")
            if guard is None:
                guard = Guard(make_room_config(self.config, room, False))
                temporary = True
        except Exception as exc:
            messagebox.showerror("无法执行", str(exc))
            return
        self.poe_on_button.configure(state="disabled")
        self.poe_off_button.configure(state="disabled")
        self.status_var.set(f"● 正在手动{action} {room['name']} PoE")

        def worker():
            results, states = [], []
            error_text = ""
            acquired = guard.action_lock.acquire(blocking=False)
            try:
                if not acquired:
                    raise RuntimeError("该教室正在处理事件或人工轮询，请稍后再操作")
                if turn_on:
                    guard.cancel_pending_off("人工开启 PoE")
                switch_map = {switch["name"]: switch for switch in guard.config["switches"]}
                for target in targets:
                    switch = switch_map[target["name"]]
                    ok, detail = guard.h3c.set_poe(switch, turn_on)
                    logging.warning("[%s] 手动%s %s：%s - %s", room["name"], action, switch["name"], "成功" if ok else "失败", detail)
                    time.sleep(3)
                    state = guard.h3c.inspect(switch)
                    states.append(state)
                    expected = guard._reached_target(state, "on" if turn_on else "off")
                    results.append((switch["name"], ok and state.reachable and expected))
            except Exception as exc:
                error_text = str(exc)
                logging.error("[%s] 手动 PoE 操作失败：%s", room["name"], exc)
            finally:
                if acquired:
                    guard.action_lock.release()
                if temporary:
                    guard.h3c.close_all()
            self.root.after(0, lambda detail=error_text: self._finish_manual_poe(room, states, results, action, detail))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_manual_poe(self, room, states, results, action, error_text=""):
        self._render_rows([(room["name"], room["ssh_host"], state) for state in states])
        self.poe_on_button.configure(state="normal")
        self.poe_off_button.configure(state="normal")
        success = [name for name, ok in results if ok]
        failed = [name for name, ok in results if not ok]
        self.status_var.set("● MQTT 监听中" if self.manager_thread and self.manager_thread.is_alive() else "● 已停止")
        if error_text:
            messagebox.showerror("手动 PoE 操作失败", error_text)
            return
        message = f"{action}完成。\n成功：{', '.join(success) or '无'}"
        if failed:
            messagebox.showwarning("手动 PoE 操作完成", message + f"\n失败：{', '.join(failed)}\n请查看右侧日志。")
        else:
            messagebox.showinfo("手动 PoE 操作完成", message)

    def _set_passwords(self):
        if not self.mqtt_password.get() or not self.ssh_password.get():
            raise ValueError("请输入 MQTT 密码和 SSH 密码")
        os.environ[self.config["mqtt"]["password_env"]] = self.mqtt_password.get()
        os.environ[self.config["ssh"]["password_env"]] = self.ssh_password.get()

    def save_config(self, quiet=False):
        try:
            self._store_selected_room()
            names = [room["name"] for room in self.config["rooms"]]
            if len(set(names)) != len(names):
                raise ValueError("教室名称不能重复")
            controller_ips = [room["controller_ip"] for room in self.config["rooms"] if room.get("enabled")]
            if len(set(controller_ips)) != len(controller_ips):
                raise ValueError("已启用教室的中控 IP 不能重复")
            for room in self.config["rooms"]:
                if room.get("enabled") and not room.get("controller_ip"):
                    raise ValueError(f"{room['name']} 已启用，但没有填写中控 IP")
                if room.get("enabled") and not room.get("ssh_host"):
                    raise ValueError(f"{room['name']} 已启用，但没有填写交换机公网 IP")
            self.config["notify"]["enabled"] = self.wecom_notify.get()
            self.config.setdefault("service_watchdog", {})["api_enabled"] = self.api_monitor_enabled.get()
            CONFIG_PATH.write_text(json.dumps(self.config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self._refresh_room_names()
            self.room_combo.current(self.selected_index)
            self._rebuild_tree()
            if not quiet:
                messagebox.showinfo("保存成功", "配置已保存，MQTT Topic 已根据中控 IP 自动生成。")
            return True
        except Exception as exc:
            messagebox.showerror("配置错误", str(exc))
            return False

    def _rebuild_tree(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        for room in self.config["rooms"]:
            if room.get("enabled"):
                for switch in room["switches"]:
                    iid = f"{room['name']}|{switch['name']}"
                    self.tree.insert("", "end", iid=iid, values=(room["name"], switch["name"], f"{room['ssh_host']}:{switch['port']}", "--", "--", "--", "--", "等待 MQTT 事件"))

    def check_now(self):
        if self.manager_thread and self.manager_thread.is_alive():
            messagebox.showwarning("监控运行中", "请先停止监控再手动测试。")
            return
        try:
            if not self.save_config(quiet=True):
                return
            self._set_passwords()
            room = self.config["rooms"][self.selected_index]
            if not room.get("ssh_host"):
                raise ValueError("请先填写当前教室的交换机公网 IP")
            guard = Guard(make_room_config(self.config, room, False))
        except Exception as exc:
            messagebox.showerror("无法检测", str(exc))
            return
        self.check_button.configure(state="disabled")
        self.status_var.set(f"● 正在检测 {room['name']}")

        def worker():
            states = guard.inspect_all()
            guard.h3c.close_all()
            self.root.after(0, lambda: self._finish_check(room, states))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_check(self, room, states):
        self._render_rows([(room["name"], room["ssh_host"], state) for state in states])
        self.status_var.set("● 已停止")
        self.check_button.configure(state="normal")

    def _render_rows(self, rows):
        for room, host, state in rows:
            iid = f"{room}|{state.name}"
            values = (room, state.name, f"{host}:{state.mapped_port}", "正常" if state.reachable else "失败", f"{state.enabled_ports}/{state.physical_ports}" if state.reachable else "--", state.on_ports if state.reachable else "--", f"{state.used_watts:.1f}" if state.reachable else "--", "正常" if state.reachable else state.error)
            if self.tree.exists(iid):
                self.tree.item(iid, values=values)
            else:
                self.tree.insert("", "end", iid=iid, values=values)

    def start_guard(self):
        try:
            if not self.save_config(quiet=True):
                return
            self._set_passwords()
            self.manager = MultiRoomGuard(load_config(CONFIG_PATH))
        except Exception as exc:
            messagebox.showerror("启动失败", str(exc))
            return
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.check_button.configure(state="disabled")

        def worker():
            try:
                self.manager.run()
            finally:
                self.root.after(0, self._mark_stopped)

        self.manager_thread = threading.Thread(target=worker, daemon=True)
        self.manager_thread.start()

    def stop_guard(self):
        if self.manager:
            self.manager.stop()
        self.status_var.set("● 正在停止")

    def _mark_stopped(self):
        self.status_var.set("● 已停止")
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.check_button.configure(state="normal")

    def _drain_logs(self):
        lines = []
        while True:
            try:
                lines.append(self.log_queue.get_nowait())
            except queue.Empty:
                break
        if lines:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        if self.manager_thread and self.manager_thread.is_alive() and self.manager:
            rows, active = [], []
            reachable = total = 0
            watchdog = self.manager.guards[0].service_watchdog
            mqtt_state = {"ONLINE": "在线", "OFFLINE": "离线", "UNKNOWN": "检测中"}.get(watchdog.states["mqtt"], watchdog.states["mqtt"])
            api_state = {"ONLINE": "在线", "OFFLINE": "离线", "UNKNOWN": "检测中", "DISABLED": "已关闭"}.get(watchdog.states["api"], watchdog.states["api"])
            self.mqtt_health_var.set(f"MQTT 健康：{mqtt_state}｜{watchdog.last_details['mqtt']}")
            self.api_health_var.set(f"试剂柜 API：{api_state}｜{watchdog.last_details['api']}")
            for guard in self.manager.guards:
                if guard.polling_active:
                    active.append(guard.config["room"])
                    for state in guard._cached_states():
                        rows.append((guard.config["room"], guard.config["ssh"]["host"], state))
                        total += 1
                        reachable += int(state.reachable)
            if rows:
                self._render_rows(rows)
            self.status_var.set(f"● 事件轮询中：{','.join(active)} | {reachable}/{total} 台可达" if active else f"● MQTT 监听中 | {len(self.manager.guards)} 间教室等待事件")
        self.root.after(200, self._drain_logs)

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def test_wecom(self):
        if self.save_config(quiet=True) and messagebox.askyesno("测试企微推送", "向企业微信群发送一条测试消息？"):
            WeComNotifier(self.config["notify"]).send(f"【多教室 PoE Guard 测试】\n状态：推送通道正常\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")

    def _on_close(self):
        if not self.save_config(quiet=True):
            return
        if self.manager_thread and self.manager_thread.is_alive():
            if not messagebox.askyesno("退出确认", "监控仍在运行，确定停止并退出吗？"):
                return
            self.manager.stop()
        self.root.destroy()


def main():
    config = load_config(CONFIG_PATH)
    setup_logging(config, BASE_DIR)
    root = tk.Tk()
    GuardGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
