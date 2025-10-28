import os
import json
import io
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import scrolledtext, messagebox, BooleanVar, simpledialog, filedialog
from tkinter import ttk
import ttkbootstrap as tb
from ttkbootstrap.constants import *
import stat
import base64
from PIL import Image, ImageTk

import paramiko

GROUPS_FILE = "groups.json"


def default_groups():
    return {
        "Default": {
            "host": "srv.example.com",
            "port": 22,
            "rsa_key": "-----BEGIN RSA PRIVATE KEY-----\nPASTE YOUR KEY HERE\n-----END RSA PRIVATE KEY-----",
            "users": ["demo"],
            "commands": ["ls -la", "pwd"],
            "batch_commands": ["cd hamsan && git pull"]
        }
    }


def load_groups():
    if not os.path.exists(GROUPS_FILE):
        with open(GROUPS_FILE, "w", encoding="utf-8") as f:
            json.dump(default_groups(), f, indent=2, ensure_ascii=False)
    with open(GROUPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_groups(groups):
    with open(GROUPS_FILE, "w", encoding="utf-8") as f:
        json.dump(groups, f, indent=2, ensure_ascii=False)


def load_pkey_from_string(key_str):
    """
    Try to load the private key from a string into a Paramiko PKey object.
    Supports RSA, ECDSA and Ed25519 (when available in the Paramiko build).
    """
    key_file = io.StringIO(key_str.strip())
    key_classes = []
    if hasattr(paramiko, "RSAKey"):
        key_classes.append(paramiko.RSAKey)
    if hasattr(paramiko, "ECDSAKey"):
        key_classes.append(paramiko.ECDSAKey)
    if hasattr(paramiko, "Ed25519Key"):
        key_classes.append(paramiko.Ed25519Key)

    if not key_classes:
        raise ValueError("No supported key classes found in this Paramiko build")

    last_exc = None
    for cls in key_classes:
        try:
            key_file.seek(0)
            return cls.from_private_key(key_file)
        except Exception as e:
            last_exc = e
            continue
    # If we reach here, none of the key loaders worked
    raise ValueError(f"Unsupported or invalid private key (last error: {last_exc})")


def connect_ssh(server, rsa_key):
    """
    Attempt to connect and return (conn_dict, error_str).
    conn_dict is None on failure. error_str is None on success, otherwise contains the exception trace.
    """
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        pkey = load_pkey_from_string(rsa_key)
        client.connect(
            hostname=server["host"],
            port=int(server["port"]),
            username=server["username"],
            pkey=pkey,
            timeout=10
        )
        channel = client.invoke_shell()
        time.sleep(1)
        while channel.recv_ready():
            channel.recv(4096)
        return {
            "client": client,
            "channel": channel,
            "host": server["host"],
            "username": server["username"]
        }, None
    except Exception:
        return None, traceback.format_exc()


def read_output(channel, timeout=3):
    output = []
    end_time = time.time() + timeout
    while time.time() < end_time:
        time.sleep(0.2)
        if channel.recv_ready():
            try:
                data = channel.recv(4096).decode("utf-8", errors="ignore")
            except Exception:
                data = ""
            output.append(data)
            end_time = time.time() + timeout
    return "".join(output).strip()


def fix_output(output: str) -> str:
    lines = output.strip().split("\n")
    if not lines:
        return output
    first_line = lines[0]
    last_line = lines[-1]
    body = "\n".join(lines[1:-1])
    return f"{last_line} {first_line}\n{body}"


class SSHManagerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Multi-SSH Manager")
        self.root.geometry("1280x800")

        self.groups = load_groups()
        self.current_group_name = None
        self.connections = []
        self._current_group_users = []  # For filtering
        self.cancel_event = threading.Event()
        self.is_command_running = False
        self.command_widgets = []

        # --- Placeholder Text Color Setup ---
        self.prompt_color = 'grey'
        s = ttk.Style()
        self.default_fg_color = s.lookup('TEntry', 'foreground')

        # --- Main Layout ---
        main_paned = ttk.PanedWindow(root, orient=HORIZONTAL)
        main_paned.pack(fill=BOTH, expand=True, padx=6, pady=6)

        left_frame = tb.Frame(main_paned, padding=6)
        main_paned.add(left_frame, weight=1)

        right_frame = tb.Frame(main_paned, padding=6)
        main_paned.add(right_frame, weight=4)

        # ------------------ TOP CONTROLS (GROUP + THEME) ------------------
        top_controls_frame = tb.Frame(left_frame)
        top_controls_frame.pack(fill=X, pady=(0, 10))

        group_frame = tb.Labelframe(top_controls_frame, text="Group Management", padding=6)
        group_frame.pack(fill=X, expand=True, side=LEFT, padx=(0, 10))

        tb.Label(group_frame, text="Group:").pack(side=LEFT)
        self.group_cb = tb.Combobox(group_frame, values=list(self.groups.keys()), state="readonly")
        self.group_cb.pack(side=LEFT, fill=X, expand=True, padx=6)
        self.group_cb.bind("<<ComboboxSelected>>", lambda e: self.load_group(self.group_cb.get()))

        btn_frame = tb.Frame(group_frame)
        btn_frame.pack(side=LEFT)
        tb.Button(btn_frame, text="✚", command=self.add_group_popup, bootstyle=SUCCESS, width=2).pack(side=LEFT, padx=2)
        tb.Button(btn_frame, text="✎", command=self.edit_group_popup, bootstyle=SECONDARY, width=2).pack(side=LEFT)
        tb.Button(btn_frame, text="🗑", command=self.delete_current_group, bootstyle=DANGER, width=2).pack(side=LEFT,
                                                                                                          padx=2)

        theme_frame = tb.Labelframe(top_controls_frame, text="Theme", padding=6)
        theme_frame.pack(fill=X, side=LEFT)
        self.theme_cb = tb.Combobox(theme_frame, values=tb.Style().theme_names(), state="readonly", width=12)
        self.theme_cb.set(root.style.theme.name)
        self.theme_cb.pack(side=LEFT)
        self.theme_cb.bind("<<ComboboxSelected>>", self.change_theme)

        # ------------------ LEFT PANEL (USERS & CONTROLS) ------------------
        users_frame = tb.Labelframe(left_frame, text="Users", padding=6)
        users_frame.pack(fill=BOTH, expand=True, pady=(0, 10))

        self.search_var = tk.StringVar()
        self.search_entry = tb.Entry(users_frame, textvariable=self.search_var)
        self.search_entry.pack(fill=X, pady=(0, 6))
        self._setup_placeholder(self.search_entry, "Search users...")

        canvas = tb.Canvas(users_frame)
        scrollbar = tb.Scrollbar(users_frame, orient="vertical", command=canvas.yview)
        self.checkbox_frame = tb.Frame(canvas)
        self.checkbox_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.checkbox_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=LEFT, fill=BOTH, expand=True)
        scrollbar.pack(side=RIGHT, fill=Y)

        self.search_var.trace_add("write", self._filter_users)

        user_mgmt_frame = tb.Labelframe(left_frame, text="User Management", padding=6)
        user_mgmt_frame.pack(fill=X, pady=(0, 10))
        tb.Button(user_mgmt_frame, text="Add User", command=self.add_user_popup, bootstyle=INFO).pack(fill=X, pady=2)
        tb.Button(user_mgmt_frame, text="Delete Selected", command=self.delete_selected_users, bootstyle=DANGER).pack(
            fill=X, pady=2)
        tb.Button(user_mgmt_frame, text="Select All", command=self.select_all_users, bootstyle=SECONDARY).pack(fill=X,
                                                                                                               pady=2)
        tb.Button(user_mgmt_frame, text="Deselect All", command=self.deselect_all_users, bootstyle=SECONDARY).pack(
            fill=X, pady=2)

        conn_frame = tb.Labelframe(left_frame, text="Connection", padding=6)
        conn_frame.pack(fill=X, pady=(0, 10))
        tb.Button(conn_frame, text="Connect Selected", command=self.connect_selected, bootstyle=SUCCESS).pack(fill=X,
                                                                                                              pady=2)
        tb.Button(conn_frame, text="Disconnect All", command=self.disconnect_all, bootstyle=WARNING).pack(fill=X,
                                                                                                          pady=2)

        sftp_frame = tb.Labelframe(left_frame, text="File Transfer (SFTP)", padding=6)
        sftp_frame.pack(fill=X, pady=(0, 10))
        tb.Button(sftp_frame, text="Open SFTP Browser...", command=self.open_sftp_browser, bootstyle=INFO).pack(fill=X,
                                                                                                                pady=2)

        tb.Button(left_frame, text="Exit", command=self.on_exit, bootstyle=DANGER).pack(fill=X, pady=(10, 0))

        # ------------------ RIGHT PANEL (OUTPUT & COMMANDS) ------------------
        cmd_input_frame = tb.Frame(right_frame)
        cmd_input_frame.pack(fill=X, pady=(0, 10))
        self.command_entry = tb.Entry(cmd_input_frame, font=("Consolas", 12))
        self.command_entry.pack(side=LEFT, fill=X, expand=True, padx=(0, 6))
        self._setup_placeholder(self.command_entry, "Enter command and press Enter...")
        self.command_entry.bind("<Return>", lambda e: self.send_command())

        send_button = tb.Button(cmd_input_frame, text="Send to Connected", command=self.send_command, bootstyle=SUCCESS)
        send_button.pack(side=LEFT, padx=(0, 5))
        self.command_widgets.append(send_button)

        send_batch_button = tb.Button(cmd_input_frame, text="Send in Batch", command=self.send_command_in_batch,
                                      bootstyle=PRIMARY)
        send_batch_button.pack(side=LEFT)
        self.command_widgets.append(send_batch_button)
        self.command_widgets.append(self.command_entry)

        log_frame = tb.Labelframe(right_frame, text="Log Output", padding=6)
        log_frame.pack(fill=BOTH, expand=True, pady=(0, 10))
        self.output_area = scrolledtext.ScrolledText(log_frame, wrap="word", font=("Consolas", 10), state="disabled")
        self.output_area.pack(fill=BOTH, expand=True)
        self._setup_log_tags()

        self.quick_frame = tb.Labelframe(right_frame, text="Quick Commands", padding=6)
        self.quick_frame.pack(fill=X, pady=(0, 10))

        self.batch_commands_frame = tb.Labelframe(right_frame, text="Batch Commands (run on all users)", padding=6)
        self.batch_commands_frame.pack(fill=X)

        self.progress_frame = tb.Frame(self.batch_commands_frame)  # Hidden by default
        self.progress_bar = tb.Progressbar(self.progress_frame, mode='determinate')
        self.progress_bar.pack(fill=X, expand=True, side=LEFT, padx=(0, 6))
        self.cancel_btn = tb.Button(self.progress_frame, text="Cancel", command=self._cancel_batch_update,
                                    bootstyle=DANGER)
        self.cancel_btn.pack(side=LEFT)

        # ------------------ STATUS BAR ------------------
        self.status_bar = tb.Frame(root, padding=(6, 3), bootstyle=SECONDARY)
        self.status_bar.pack(side=BOTTOM, fill=X)
        self.status_group_label = tb.Label(self.status_bar, text="Group: None", bootstyle=(INVERSE, SECONDARY))
        self.status_group_label.pack(side=LEFT)
        self.status_conn_label = tb.Label(self.status_bar, text="Connections: 0", bootstyle=(INVERSE, SECONDARY))
        self.status_conn_label.pack(side=RIGHT)

        self.user_vars = {}
        self.user_status = {}

        if self.groups:
            first = list(self.groups.keys())[0]
            self.group_cb.set(first)
            self.load_group(first)
        self._update_status_bar()

    # ---------------- UI Setup & Events ----------------
    def change_theme(self, event=None):
        theme = self.theme_cb.get()
        self.root.style.theme_use(theme)

    def _lock_ui_for_command(self):
        if self.is_command_running:
            return False  # Command is already running
        self.is_command_running = True
        for widget in self.command_widgets:
            try:
                widget.config(state=tk.DISABLED)
            except tk.TclError:
                # Widget might have been destroyed
                self.command_widgets.remove(widget)
        return True

    def _unlock_ui_after_command(self):
        self.is_command_running = False
        for widget in self.command_widgets:
            try:
                widget.config(state=tk.NORMAL)
            except tk.TclError:
                self.command_widgets.remove(widget)

    def _setup_log_tags(self):
        self.output_area.tag_config('info', foreground='cyan')
        self.output_area.tag_config('success', foreground='lime green')
        self.output_area.tag_config('error', foreground='red')
        self.output_area.tag_config('warning', foreground='orange')
        self.output_area.tag_config('command', foreground='yellow')
        self.output_area.tag_config('header', foreground='magenta', font=("Consolas", 10, "bold"))

    def _update_status_bar(self):
        group_name = self.current_group_name or "None"
        conn_count = len(self.connections)
        self.status_group_label.config(text=f"Group: {group_name}")
        self.status_conn_label.config(text=f"Connections: {conn_count}")

    def _setup_placeholder(self, widget, text):
        widget.placeholder = text
        widget.insert(0, text)
        widget.config(foreground=self.prompt_color)
        widget.bind("<FocusIn>", self._on_placeholder_focus_in)
        widget.bind("<FocusOut>", self._on_placeholder_focus_out)

    def _on_placeholder_focus_in(self, event):
        widget = event.widget
        if widget.get() == widget.placeholder:
            widget.delete(0, "end")
            widget.config(foreground=self.default_fg_color)

    def _on_placeholder_focus_out(self, event):
        widget = event.widget
        if not widget.get():
            widget.insert(0, widget.placeholder)
            widget.config(foreground=self.prompt_color)

    # ---------------- Group operations ----------------
    def load_group(self, group_name):
        """Load a group's users into the UI and refresh quick commands."""
        if group_name not in self.groups:
            return
        self.current_group_name = group_name
        group = self.groups[group_name]

        self._current_group_users = sorted(group.get("users", []))
        self.search_var.set("")
        self._filter_users()

        self.append_output(f"Loaded group '{group_name}' (host={group.get('host')} port={group.get('port')})\n", "info")
        self.refresh_quick_cmds()
        self.refresh_batch_cmds()
        self._update_status_bar()

    def _filter_users(self, *args):
        search_term = self.search_var.get().lower()

        if hasattr(self.search_entry, 'placeholder') and search_term == self.search_entry.placeholder.lower():
            search_term = ""

        connected_users = {conn['username'] for conn in self.connections}

        for child in self.checkbox_frame.winfo_children():
            child.destroy()
        self.user_vars.clear()
        self.user_status.clear()

        for user in self._current_group_users:
            if search_term in user.lower():
                self.add_user_row(user)
                if user in connected_users:
                    self.set_user_status(user, "green")
                else:
                    self.set_user_status(user, "red")

    def add_group_popup(self):
        self.group_popup(is_edit=False)

    def edit_group_popup(self):
        if not self.current_group_name:
            messagebox.showwarning("Warning", "Select a group first")
            return
        self.group_popup(is_edit=True)

    def group_popup(self, is_edit):
        popup = tk.Toplevel(self.root)
        popup.title("Edit Group" if is_edit else "Add Group")
        popup.transient(self.root)
        popup.grab_set()

        name_var = tk.StringVar()
        host_var = tk.StringVar()
        port_var = tk.StringVar()

        rsa_text = tk.Text(popup, width=60, height=10, font=("Consolas", 9))

        if is_edit:
            group = self.groups[self.current_group_name]
            name_var.set(self.current_group_name)
            host_var.set(group.get("host", ""))
            port_var.set(str(group.get("port", 22)))
            rsa_text.insert("1.0", group.get("rsa_key", ""))
            previous_users = list(group.get("users", []))
        else:
            previous_users = []

        # layout
        ttk.Label(popup, text="Group name:").grid(row=0, column=0, sticky=tk.W, padx=6, pady=6)
        name_entry = ttk.Entry(popup, textvariable=name_var)
        name_entry.grid(row=0, column=1, padx=6, pady=6, columnspan=3)

        ttk.Label(popup, text="Host:").grid(row=1, column=0, sticky=tk.W, padx=6, pady=6)
        host_entry = ttk.Entry(popup, textvariable=host_var)
        host_entry.grid(row=1, column=1, padx=6, pady=6, columnspan=3)

        ttk.Label(popup, text="Port:").grid(row=2, column=0, sticky=tk.W, padx=6, pady=6)
        port_entry = ttk.Entry(popup, textvariable=port_var)
        port_entry.grid(row=2, column=1, padx=6, pady=6, columnspan=3)

        ttk.Label(popup, text="RSA Key:").grid(row=3, column=0, sticky=tk.NW, padx=6, pady=6)
        rsa_text.grid(row=3, column=1, columnspan=4, padx=6, pady=6)

        # --- Command Management Frame ---
        cmd_frame = ttk.Frame(popup)
        cmd_frame.grid(row=4, column=0, columnspan=5, pady=10)

        # Quick Commands
        q_frame = ttk.Labelframe(cmd_frame, text="Quick Commands (run on connected)", padding=5)
        q_frame.grid(row=0, column=0, padx=5, sticky="ns")
        q_list = tk.Listbox(q_frame, height=6, selectmode=tk.SINGLE)
        q_list.pack()
        if is_edit:
            for cmd in group.get("commands", []): q_list.insert(tk.END, cmd)

        q_btns = ttk.Frame(q_frame)
        q_btns.pack(pady=4)
        ttk.Button(q_btns, text="Add", command=lambda: self._add_cmd_to_list(popup, q_list)).pack(side=tk.LEFT, padx=2)
        ttk.Button(q_btns, text="Edit", command=lambda: self._edit_cmd_in_list(popup, q_list)).pack(side=tk.LEFT,
                                                                                                    padx=2)
        ttk.Button(q_btns, text="Delete", command=lambda: self._delete_cmd_from_list(q_list)).pack(side=tk.LEFT, padx=2)

        # Batch Commands
        b_frame = ttk.Labelframe(cmd_frame, text="Batch Commands (run on all users)", padding=5)
        b_frame.grid(row=0, column=1, padx=5, sticky="ns")
        b_list = tk.Listbox(b_frame, height=6, selectmode=tk.SINGLE)
        b_list.pack()
        if is_edit:
            for cmd in group.get("batch_commands", []): b_list.insert(tk.END, cmd)

        b_btns = ttk.Frame(b_frame)
        b_btns.pack(pady=4)
        ttk.Button(b_btns, text="Add", command=lambda: self._add_cmd_to_list(popup, b_list)).pack(side=tk.LEFT, padx=2)
        ttk.Button(b_btns, text="Edit", command=lambda: self._edit_cmd_in_list(popup, b_list)).pack(side=tk.LEFT,
                                                                                                    padx=2)
        ttk.Button(b_btns, text="Delete", command=lambda: self._delete_cmd_from_list(b_list)).pack(side=tk.LEFT, padx=2)

        def save():
            name = name_var.get().strip()
            if not name:
                messagebox.showwarning("Warning", "Group name required")
                return
            host = host_var.get().strip()
            port = int(port_var.get().strip() or 22)
            rsa_key = rsa_text.get("1.0", tk.END).strip()
            if not rsa_key.startswith("-----BEGIN"):
                messagebox.showwarning("Warning", "Invalid RSA key.")
                return

            quick_commands = [q_list.get(i) for i in range(q_list.size())]
            batch_commands = [b_list.get(i) for i in range(b_list.size())]

            users_to_keep = previous_users if is_edit else []

            if is_edit and name != self.current_group_name:
                if name in self.groups:
                    messagebox.showwarning("Warning", "Group name already exists")
                    return
                del self.groups[self.current_group_name]

            self.groups[name] = {
                "host": host, "port": port, "rsa_key": rsa_key, "users": users_to_keep,
                "commands": quick_commands, "batch_commands": batch_commands
            }
            save_groups(self.groups)
            self.group_cb.config(values=list(self.groups.keys()))
            self.group_cb.set(name)
            self.load_group(name)
            popup.destroy()

        ttk.Button(popup, text="Save Group", command=save).grid(row=5, column=1, columnspan=3, pady=8)

    def _add_cmd_to_list(self, parent, listbox):
        cmd = simpledialog.askstring("Add Command", "Enter command:", parent=parent)
        if cmd:
            listbox.insert(tk.END, cmd)

    def _edit_cmd_in_list(self, parent, listbox):
        sel = listbox.curselection()
        if not sel: return
        idx = sel[0]
        old_val = listbox.get(idx)
        new_val = simpledialog.askstring("Edit Command", "Enter new command:", initialvalue=old_val, parent=parent)
        if new_val:
            listbox.delete(idx)
            listbox.insert(idx, new_val)

    def _delete_cmd_from_list(self, listbox):
        sel = listbox.curselection()
        if sel:
            listbox.delete(sel[0])

    def delete_current_group(self):
        if not self.current_group_name: return
        if messagebox.askyesno("Confirm", f"Delete group '{self.current_group_name}'?"):
            del self.groups[self.current_group_name]
            save_groups(self.groups)
            names = list(self.groups.keys())
            self.group_cb.config(values=names)
            if names:
                self.group_cb.set(names[0])
                self.load_group(names[0])
            else:
                self.group_cb.set("")
                self.current_group_name = None
                self._current_group_users = []
                self._filter_users()
                self.refresh_quick_cmds()
                self.refresh_batch_cmds()
                self._update_status_bar()

    # ---------------- User operations ----------------
    def add_user_row(self, username):
        row = ttk.Frame(self.checkbox_frame)
        row.pack(fill=tk.X, anchor=tk.W, pady=1, padx=2)
        var = BooleanVar()
        chk = ttk.Checkbutton(row, text=username, variable=var)
        chk.pack(side=tk.LEFT, anchor=tk.W)
        status_label = tk.Label(row, width=2, relief="solid", bg="red")
        status_label.pack(side=tk.RIGHT, padx=4)
        self.user_vars[username] = var
        self.user_status[username] = status_label

    def set_user_status(self, username, color):
        def _set():
            if username in self.user_status:
                self.user_status[username].config(bg=color)

        try:
            self.root.after(0, _set)
        except Exception:
            pass

    def add_user_popup(self):
        if not self.current_group_name:
            messagebox.showwarning("Warning", "Select a group first")
            return
        user = simpledialog.askstring("Add User", "Enter new username:", parent=self.root)
        if not user or not user.strip(): return
        user = user.strip()

        if user in self._current_group_users:
            messagebox.showwarning("Warning", "User already exists in this group")
            return

        self.groups[self.current_group_name]["users"].append(user)
        save_groups(self.groups)
        self.load_group(self.current_group_name)

    def delete_selected_users(self):
        if not self.current_group_name: return
        to_delete = [u for u, var in self.user_vars.items() if var.get()]
        if not to_delete:
            messagebox.showwarning("Warning", "No users selected to delete!")
            return
        if messagebox.askyesno("Confirm", f"Delete {len(to_delete)} user(s)?"):
            group_users = self.groups[self.current_group_name]["users"]
            self.groups[self.current_group_name]["users"] = [u for u in group_users if u not in to_delete]
            save_groups(self.groups)
            self.load_group(self.current_group_name)

    def select_all_users(self):
        for var in self.user_vars.values(): var.set(True)

    def deselect_all_users(self):
        for var in self.user_vars.values(): var.set(False)

    # ---------------- Quick & Batch commands ----------------
    def refresh_quick_cmds(self):
        self.command_widgets = [w for w in self.command_widgets if w.winfo_exists() and w.master != self.quick_frame]
        for child in self.quick_frame.winfo_children(): child.destroy()
        if not self.current_group_name: return

        cmds = self.groups[self.current_group_name].get("commands", [])
        if not cmds:
            tb.Label(self.quick_frame, text="No quick commands for this group.", bootstyle=SECONDARY).pack()
            return

        for cmd in cmds:
            btn = ttk.Button(self.quick_frame, text=cmd, command=lambda c=cmd: self.send_preset(c))
            btn.pack(side=LEFT, padx=2, pady=2)
            self.command_widgets.append(btn)

    def refresh_batch_cmds(self):
        self.command_widgets = [w for w in self.command_widgets if
                                w.winfo_exists() and w.master != self.batch_commands_frame]
        for child in self.batch_commands_frame.winfo_children():
            if child != self.progress_frame:
                child.destroy()

        if not self.current_group_name: return

        cmds = self.groups[self.current_group_name].get("batch_commands", [])
        if not cmds:
            tb.Label(self.batch_commands_frame, text="No batch commands defined.", bootstyle=SECONDARY).pack(fill=X,
                                                                                                             pady=2)
            return

        for cmd in cmds:
            btn = tb.Button(self.batch_commands_frame, text=cmd, command=lambda c=cmd: self.execute_batch_command(c),
                            bootstyle=PRIMARY)
            btn.pack(fill=X, pady=2)
            self.command_widgets.append(btn)

    # ---------------- SSH connect / disconnect / send ----------------
    def connect_selected(self):
        if not self.current_group_name: return
        group = self.groups[self.current_group_name]
        rsa_key = group.get("rsa_key", "")
        if not rsa_key or not rsa_key.startswith("-----BEGIN"):
            messagebox.showwarning("Warning", "Group RSA key missing or invalid")
            return

        selected_users = [u for u, v in self.user_vars.items() if v.get()]
        if not selected_users:
            messagebox.showwarning("Warning", "No users selected")
            return

        servers = [{"host": group["host"], "port": group["port"], "username": u} for u in selected_users]
        self.append_output(f"Connecting to {len(servers)} user(s)...\n", "info")

        def task():
            with ThreadPoolExecutor(max_workers=min(10, len(servers))) as executor:
                future_to_server = {executor.submit(connect_ssh, s, rsa_key): s for s in servers}
                for future in as_completed(future_to_server):
                    server = future_to_server[future]
                    conn, error = future.result()
                    if conn:
                        self.connections.append(conn)
                        self.append_output(f"Connected: {conn['username']}@{conn['host']}\n", "success")
                        self.set_user_status(conn['username'], "green")
                    else:
                        self.append_output(f"Failed to connect: {server['username']}@{server['host']}\n{error}\n",
                                           "error")
                        self.set_user_status(server['username'], "yellow")
            if not self.connections:
                self.root.after(0, lambda: messagebox.showerror("Error", "No active connections!"))
            self.root.after(0, self._update_status_bar)

        threading.Thread(target=task, daemon=True).start()

    def disconnect_all(self):
        if not self.connections: return

        for conn in self.connections:
            try:
                conn["client"].close()
            except Exception:
                pass
            self.set_user_status(conn["username"], "red")

        self.connections.clear()
        self.append_output("Disconnected from all servers.\n", "info")
        self._update_status_bar()

    def send_command(self):
        cmd = self.command_entry.get().strip()
        if not cmd or (hasattr(self.command_entry, 'placeholder') and cmd == self.command_entry.placeholder):
            return
        self._send_to_all(cmd)
        self.command_entry.delete(0, tk.END)
        self._on_placeholder_focus_out(type('event', (), {'widget': self.command_entry})())

    def send_command_in_batch(self):
        cmd = self.command_entry.get().strip()
        if not cmd or (hasattr(self.command_entry, 'placeholder') and cmd == self.command_entry.placeholder):
            return
        self.execute_batch_command(cmd)
        self.command_entry.delete(0, tk.END)
        self._on_placeholder_focus_out(type('event', (), {'widget': self.command_entry})())

    def send_preset(self, cmd):
        self._send_to_all(cmd)

    def _send_to_all(self, cmd):
        if not self._lock_ui_for_command(): return

        if not self.connections:
            messagebox.showwarning("Warning", "No active connections!")
            self._unlock_ui_after_command()
            return
        self.append_output(f">>> {cmd}\n", "command")

        def task(conn):
            try:
                conn["channel"].send(cmd + "\n")
                output = read_output(conn["channel"])
                return conn, output, None
            except Exception as e:
                return conn, "", traceback.format_exc()

        def run():
            with ThreadPoolExecutor(max_workers=len(self.connections)) as executor:
                futures = [executor.submit(task, c) for c in self.connections]
                for future in as_completed(futures):
                    conn, output, error = future.result()
                    if conn:
                        self.append_output(f"\n[{conn['username']}@{conn['host']}]\n", "header")
                        if error:
                            self.append_output(f"{error}\n", "error")
                        else:
                            self.append_output(f"{fix_output(output)}\n")
            self.root.after(0, self._unlock_ui_after_command)

        threading.Thread(target=run, daemon=True).start()

    # ---------------- Batch Command Functionality ----------------
    def execute_batch_command(self, command):
        if not self._lock_ui_for_command(): return

        if not self.current_group_name:
            self._unlock_ui_after_command()
            return
        group = self.groups[self.current_group_name]
        all_users = group.get("users", [])
        rsa_key = group.get("rsa_key", "")

        if not all_users:
            messagebox.showwarning("Warning", "No users in this group to run command on.")
            self._unlock_ui_after_command()
            return
        if not rsa_key or not rsa_key.startswith("-----BEGIN"):
            messagebox.showwarning("Warning", "Group RSA key missing or invalid")
            self._unlock_ui_after_command()
            return

        if not messagebox.askyesno("Confirm Batch Command",
                                   f"Run this command on all {len(all_users)} users?\n\n'{command}'"):
            self._unlock_ui_after_command()
            return

        self.cancel_event.clear()
        self.progress_frame.pack(fill=X, pady=2)

        for child in self.batch_commands_frame.winfo_children():
            if isinstance(child, ttk.Button): child.pack_forget()

        self.progress_bar['value'] = 0

        batch_size = 5
        user_batches = [all_users[i:i + batch_size] for i in range(0, len(all_users), batch_size)]
        self.append_output(f"Starting batch command for {len(all_users)} users...\n", "info")
        self.append_output(f">>> {command}\n", "command")

        threading.Thread(target=self._run_batches, args=(user_batches, group, rsa_key, command), daemon=True).start()

    def _run_batches(self, user_batches, group, rsa_key, command):
        total_users = sum(len(b) for b in user_batches)
        processed_count = 0

        def cleanup_ui(msg, msg_type):
            self.progress_frame.pack_forget()
            self.refresh_batch_cmds()  # Re-draw buttons
            self.append_output(f"{msg}\n", msg_type)
            if msg_type != 'warning':
                messagebox.showinfo("Complete", msg)
            self._unlock_ui_after_command()

        for i, batch in enumerate(user_batches):
            if self.cancel_event.is_set():
                self.root.after(0, cleanup_ui, "Batch command cancelled by user.", "warning")
                return

            self.append_output(f"\n--- Processing Batch {i + 1}/{len(user_batches)} ---\n", "header")

            with ThreadPoolExecutor(max_workers=len(batch)) as executor:
                future_to_user = {executor.submit(self._connect_run_disconnect, user, group, rsa_key, command): user for
                                  user in batch}

                for future in as_completed(future_to_user):
                    processed_count += 1
                    user = future_to_user[future]
                    output, error = future.result()
                    self.append_output(f"\n[{user}@{group['host']}] ({processed_count}/{total_users})\n", "header")
                    if error:
                        self.append_output(f"{error}\n", "error")
                    else:
                        self.append_output(f"{output}\n")
                    self.root.after(0, self.progress_bar.config, {'value': (processed_count / total_users) * 100})

            if i < len(user_batches) - 1: time.sleep(2)

        self.root.after(0, cleanup_ui, "Batch command finished.", "success")

    def _cancel_batch_update(self):
        self.cancel_event.set()

    def _connect_run_disconnect(self, username, group, rsa_key, command):
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        server_info = {"hostname": group["host"], "port": int(group["port"]), "username": username}
        try:
            self.set_user_status(username, "orange")
            pkey = load_pkey_from_string(rsa_key)
            client.connect(**server_info, pkey=pkey, timeout=15)
            self.set_user_status(username, "green")

            channel = client.invoke_shell()
            time.sleep(1)
            while channel.recv_ready(): channel.recv(4096)
            channel.send(command + "\n")
            output = read_output(channel, timeout=30)

            client.close()
            self.set_user_status(username, "red")
            return fix_output(output), None
        except Exception:
            self.set_user_status(username, "yellow")
            error_trace = traceback.format_exc()
            try:
                client.close()
            except:
                pass
            self.root.after(3000, lambda u=username: self.set_user_status(u, "red"))
            return "", error_trace

    # ---------------- SFTP Functionality ----------------
    def open_sftp_browser(self):
        if len(self.connections) != 1:
            messagebox.showwarning("SFTP Browser", "Please connect to exactly one server to open the SFTP browser.")
            return

        conn = self.connections[0]
        try:
            sftp_client = conn['client'].open_sftp()
            SFTPBrowser(self.root, sftp_client, self.append_output)
        except Exception as e:
            messagebox.showerror("SFTP Error", f"Could not open SFTP session:\n{e}")

    # ---------------- UI helpers ----------------
    def append_output(self, text, tag=None):
        try:
            self.output_area.config(state=tk.NORMAL)
            self.output_area.insert(tk.END, text, tag)
            self.output_area.see(tk.END)
            self.output_area.config(state=tk.DISABLED)
        except Exception:
            pass

    def on_exit(self):
        self.disconnect_all()
        self.root.quit()


class SFTPBrowser(tk.Toplevel):
    FILE_EMOJIS = {
        '.py': '🐍', '.js': '📜', '.json': '📦', '.html': '🌐', '.css': '🎨',
        '.php': '🐘', '.java': '☕', '.c': '🇨', '.cpp': '🇨', '.cs': '©️',
        '.txt': '📄', '.md': '📝', '.pdf': '📕', '.docx': '💼', '.xlsx': '📈',
        '.zip': '🤐', '.rar': '🤐', '.gz': '🤐', '.tar': '🤐',
        '.png': '🖼️', '.jpg': '🖼️', '.jpeg': '🖼️', '.gif': '🖼️', '.svg': '📈',
        '.mp3': '🎵', '.wav': '🎵', '.mp4': '🎬', '.mov': '🎬',
        '.git': '🌿', '.gitignore': '🌿', 'dockerfile': '🐳', '.env': '🔒',
    }
    FOLDER_EMOJI = '📁'
    DEFAULT_FILE_EMOJI = '📄'

    def __init__(self, parent, sftp_client, log_callback):
        super().__init__(parent)
        self.title("SFTP Browser")
        self.geometry("1200x700")
        self.sftp = sftp_client
        self.log = log_callback
        self.transient(parent)
        self.grab_set()

        # --- Paned Layout ---
        main_pane = ttk.PanedWindow(self, orient=HORIZONTAL)
        main_pane.pack(fill=BOTH, expand=True, padx=6, pady=6)

        # --- Local Browser ---
        local_frame = tb.Labelframe(main_pane, text="Local Files", padding=5)

        local_nav_frame = tb.Frame(local_frame)
        local_nav_frame.pack(fill=X, pady=2)
        self.local_path_var = tk.StringVar(value=os.path.expanduser("~"))
        local_path_entry = tb.Entry(local_nav_frame, textvariable=self.local_path_var)
        local_path_entry.pack(side=LEFT, fill=X, expand=True)
        local_path_entry.bind("<Return>", lambda e: self._populate_local_tree(self.local_path_var.get()))
        tb.Button(local_nav_frame, text="Browse...", command=self._change_local_directory).pack(side=LEFT, padx=(5, 0))

        local_tree_frame = tb.Frame(local_frame)
        self.local_tree = ttk.Treeview(local_tree_frame, columns=("size", "type"), selectmode="extended")
        self.local_tree.heading("#0", text="Name")
        self.local_tree.heading("size", text="Size")
        self.local_tree.heading("type", text="Type")
        self.local_tree.column("size", width=80, anchor=E)
        self.local_tree.column("type", width=100)
        local_scroll = ttk.Scrollbar(local_tree_frame, orient=VERTICAL, command=self.local_tree.yview)
        self.local_tree.config(yscrollcommand=local_scroll.set)
        self.local_tree.pack(side=LEFT, fill=BOTH, expand=True)
        local_scroll.pack(side=RIGHT, fill=Y)
        local_tree_frame.pack(fill=BOTH, expand=True, pady=(5, 0))
        self.local_tree.bind("<Double-1>", self._on_local_double_click)

        local_action_frame = tb.Frame(local_frame)
        local_action_frame.pack(fill=X, pady=(5, 0))
        tb.Button(local_action_frame, text="Refresh", command=lambda: self._populate_local_tree()).pack(side=LEFT)

        main_pane.add(local_frame, weight=1)

        # --- Transfer Controls ---
        transfer_frame = tb.Frame(main_pane, padding=5)
        tb.Button(transfer_frame, text="Upload ->", command=self._upload_selected, bootstyle=SUCCESS).pack(pady=10,
                                                                                                           fill=X)
        tb.Button(transfer_frame, text="<- Download", command=self._download_selected, bootstyle=SUCCESS).pack(pady=10,
                                                                                                               fill=X)
        main_pane.add(transfer_frame, weight=0)

        # --- Remote Browser ---
        remote_frame = tb.Labelframe(main_pane, text="Remote Files", padding=5)

        remote_nav_frame = tb.Frame(remote_frame)
        remote_nav_frame.pack(fill=X, pady=2)
        self.remote_path_var = tk.StringVar()
        remote_path_entry = tb.Entry(remote_nav_frame, textvariable=self.remote_path_var)
        remote_path_entry.pack(side=LEFT, fill=X, expand=True)
        remote_path_entry.bind("<Return>", lambda e: self._populate_remote_tree(self.remote_path_var.get()))

        remote_tree_frame = tb.Frame(remote_frame)
        self.remote_tree = ttk.Treeview(remote_tree_frame, columns=("size", "type"), selectmode="extended")
        self.remote_tree.heading("#0", text="Name")
        self.remote_tree.heading("size", text="Size")
        self.remote_tree.heading("type", text="Type")
        self.remote_tree.column("size", width=80, anchor=E)
        self.remote_tree.column("type", width=100)
        remote_scroll = ttk.Scrollbar(remote_tree_frame, orient=VERTICAL, command=self.remote_tree.yview)
        self.remote_tree.config(yscrollcommand=remote_scroll.set)
        self.remote_tree.pack(side=LEFT, fill=BOTH, expand=True)
        remote_scroll.pack(side=RIGHT, fill=Y)
        remote_tree_frame.pack(fill=BOTH, expand=True, pady=(5, 0))
        self.remote_tree.bind("<Double-1>", self._on_remote_double_click)

        remote_action_frame = tb.Frame(remote_frame)
        remote_action_frame.pack(fill=X, pady=(5, 0))
        tb.Button(remote_action_frame, text="Refresh", command=lambda: self._populate_remote_tree()).pack(side=LEFT)
        tb.Button(remote_action_frame, text="New Folder", command=self._create_remote_folder).pack(side=LEFT, padx=5)
        tb.Button(remote_action_frame, text="Rename", command=self._rename_remote).pack(side=LEFT)
        tb.Button(remote_action_frame, text="Delete", command=self._delete_remote, bootstyle=DANGER).pack(side=LEFT,
                                                                                                          padx=5)
        tb.Button(remote_action_frame, text="Edit File", command=self._edit_remote_file, bootstyle=INFO).pack(side=LEFT)

        main_pane.add(remote_frame, weight=1)

        # --- Status Bar ---
        self.status_var = tk.StringVar(value="Ready.")
        status_bar = tb.Label(self, textvariable=self.status_var, relief=SUNKEN, anchor=W, padding=5)
        status_bar.pack(side=BOTTOM, fill=X)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Initial population
        self._set_initial_remote_path()
        self._populate_local_tree()
        self._populate_remote_tree()

    def _get_emoji(self, filename, is_dir):
        if is_dir:
            return self.FOLDER_EMOJI

        _, ext = os.path.splitext(filename)
        return self.FILE_EMOJIS.get(ext.lower(), self.DEFAULT_FILE_EMOJI)

    def _set_initial_remote_path(self):
        try:
            # normalize('.') is a reliable way to get the user's home directory
            home_dir = self.sftp.normalize('.')
            self.remote_path_var.set(home_dir)
        except Exception:
            # Fallback if normalize fails
            self.remote_path_var.set('/')

    def _change_local_directory(self):
        new_dir = filedialog.askdirectory(initialdir=self.local_path_var.get())
        if new_dir:
            self._populate_local_tree(new_dir)

    def _populate_local_tree(self, path=None):
        if path is None: path = self.local_path_var.get()
        try:
            if not os.path.isdir(path):
                messagebox.showerror("Error", f"Local path does not exist:\n{path}")
                return
            self.local_path_var.set(path)
            self.local_tree.delete(*self.local_tree.get_children())

            parent_dir = os.path.dirname(path)
            if parent_dir != path:
                self.local_tree.insert("", "end", text="..", values=("", "Parent Directory"), open=True)

            items = os.listdir(path)
            folders = sorted([i for i in items if os.path.isdir(os.path.join(path, i))], key=str.lower)
            files = sorted([i for i in items if not os.path.isdir(os.path.join(path, i))], key=str.lower)

            for item in folders + files:
                full_path = os.path.join(path, item)
                try:
                    stats = os.stat(full_path)
                    size = stats.st_size
                    is_dir = stat.S_ISDIR(stats.st_mode)
                    item_type = "Folder" if is_dir else "File"
                    emoji = self._get_emoji(item, is_dir)
                    display_name = f"{emoji} {item}"
                    self.local_tree.insert("", "end", text=display_name, values=(size if not is_dir else "", item_type))
                except OSError:
                    continue
        except Exception as e:
            messagebox.showerror("Error", f"Could not read local directory:\n{e}")

    def _populate_remote_tree(self, path=None):
        if path is None: path = self.remote_path_var.get()
        try:
            self.sftp.chdir(path)
            self.remote_path_var.set(path)
            self.remote_tree.delete(*self.remote_tree.get_children())

            parent_dir = os.path.dirname(path.rstrip('/'))
            if parent_dir != path and path != '/':
                self.remote_tree.insert("", "end", text="..", values=("", "Parent Directory"), open=True)

            items = self.sftp.listdir_attr('.')
            folders = sorted([i for i in items if stat.S_ISDIR(i.st_mode)], key=lambda a: a.filename.lower())
            files = sorted([i for i in items if not stat.S_ISDIR(i.st_mode)], key=lambda a: a.filename.lower())

            for attr in folders + files:
                is_dir = stat.S_ISDIR(attr.st_mode)
                item_type = "Folder" if is_dir else "File"
                size = attr.st_size if not is_dir else ""
                emoji = self._get_emoji(attr.filename, is_dir)
                display_name = f"{emoji} {attr.filename}"
                self.remote_tree.insert("", "end", text=display_name, values=(size, item_type))
        except Exception as e:
            messagebox.showerror("Error", f"Could not read remote directory '{path}':\n{e}")
            self.remote_path_var.set(self.sftp.getcwd())

    def _on_local_double_click(self, event):
        item_id = self.local_tree.identify_row(event.y)
        if not item_id: return
        item = self.local_tree.item(item_id)
        display_name = item['text']
        item_type = item['values'][1]

        name = display_name.split(' ', 1)[-1] if display_name != ".." else ".."

        if item_type == "Folder" or (name == ".." and item_type == "Parent Directory"):
            current_path = self.local_path_var.get()
            new_path = os.path.normpath(os.path.join(current_path, name))
            self._populate_local_tree(new_path)

    def _on_remote_double_click(self, event):
        item_id = self.remote_tree.identify_row(event.y)
        if not item_id: return
        item = self.remote_tree.item(item_id)
        display_name = item['text']
        item_type = item['values'][1]

        name = display_name.split(' ', 1)[-1] if display_name != ".." else ".."

        if item_type == "Folder" or (name == ".." and item_type == "Parent Directory"):
            current_path = self.remote_path_var.get()
            if name == "..":
                new_path = os.path.dirname(current_path.rstrip('/'))
                if not new_path: new_path = '/'
            else:
                new_path = os.path.join(current_path, name)

            self._populate_remote_tree(new_path.replace('\\', '/'))

    def _upload_selected(self):
        selected_items = self.local_tree.selection()
        if not selected_items:
            messagebox.showwarning("No Selection", "Please select local files or folders to upload.")
            return

        remote_dir = self.remote_path_var.get()
        local_dir = self.local_path_var.get()

        for item_id in selected_items:
            item = self.local_tree.item(item_id)
            display_name = item['text']
            name = display_name.split(' ', 1)[-1]
            item_type = item['values'][1]
            local_path = os.path.join(local_dir, name)
            remote_path = os.path.join(remote_dir, name).replace('\\', '/')

            if item_type == "File":
                threading.Thread(target=self._transfer_file, args=('put', local_path, remote_path), daemon=True).start()
            elif item_type == "Folder":
                threading.Thread(target=self._transfer_directory, args=('put', local_path, remote_path),
                                 daemon=True).start()

    def _download_selected(self):
        selected_items = self.remote_tree.selection()
        if not selected_items:
            messagebox.showwarning("No Selection", "Please select remote files or folders to download.")
            return

        remote_dir = self.remote_path_var.get()
        local_dir = self.local_path_var.get()

        for item_id in selected_items:
            item = self.remote_tree.item(item_id)
            display_name = item['text']
            name = display_name.split(' ', 1)[-1]
            item_type = item['values'][1]
            remote_path = os.path.join(remote_dir, name).replace('\\', '/')
            local_path = os.path.join(local_dir, name)

            if item_type == "File":
                threading.Thread(target=self._transfer_file, args=('get', local_path, remote_path), daemon=True).start()
            elif item_type == "Folder":
                threading.Thread(target=self._transfer_directory, args=('get', local_path, remote_path),
                                 daemon=True).start()

    def _transfer_file(self, mode, local_path, remote_path):
        filename = os.path.basename(local_path if mode == 'get' else remote_path)

        def progress_callback(transferred, to_be_transferred):
            percent = (transferred / to_be_transferred) * 100 if to_be_transferred > 0 else 100
            self.status_var.set(f"Transferring {filename}: {percent:.2f}%")

        try:
            if mode == 'put':
                self.sftp.put(local_path, remote_path, callback=progress_callback)
                self.log(f"Upload SUCCESS: {local_path} -> {remote_path}\n", 'success')
                self.after(0, self._populate_remote_tree)
            elif mode == 'get':
                self.sftp.get(remote_path, local_path, callback=progress_callback)
                self.log(f"Download SUCCESS: {remote_path} -> {local_path}\n", 'success')
                self.after(0, self._populate_local_tree)

            self.status_var.set(f"Transfer of {filename} complete.")
        except Exception as e:
            self.status_var.set(f"Error transferring {filename}.")
            self.log(f"SFTP {mode.upper()} FAILED: {filename}\n{e}\n", 'error')

    def _transfer_directory(self, mode, local_path, remote_path):
        if mode == 'put':
            try:
                self.sftp.mkdir(remote_path)
            except Exception:  # Ignore if dir already exists
                pass
            for item in os.listdir(local_path):
                local_item_path = os.path.join(local_path, item)
                remote_item_path = os.path.join(remote_path, item).replace('\\', '/')
                if os.path.isdir(local_item_path):
                    self._transfer_directory('put', local_item_path, remote_item_path)
                else:
                    self._transfer_file('put', local_item_path, remote_item_path)
        elif mode == 'get':
            if not os.path.exists(local_path):
                os.makedirs(local_path)
            for item_attr in self.sftp.listdir_attr(remote_path):
                remote_item_path = os.path.join(remote_path, item_attr.filename).replace('\\', '/')
                local_item_path = os.path.join(local_path, item_attr.filename)
                if stat.S_ISDIR(item_attr.st_mode):
                    self._transfer_directory('get', local_item_path, remote_item_path)
                else:
                    self._transfer_file('get', local_item_path, remote_item_path)

    def _create_remote_folder(self):
        folder_name = simpledialog.askstring("New Folder", "Enter new folder name:", parent=self)
        if not folder_name: return

        remote_path = self.remote_path_var.get()
        new_folder_path = os.path.join(remote_path, folder_name).replace('\\', '/')
        try:
            self.sftp.mkdir(new_folder_path)
            self.log(f"Created remote folder: {new_folder_path}\n", 'success')
            self._populate_remote_tree()
        except Exception as e:
            messagebox.showerror("Error", f"Could not create folder:\n{e}")

    def _rename_remote(self):
        selected = self.remote_tree.selection()
        if len(selected) != 1:
            messagebox.showwarning("Rename", "Please select exactly one file or folder to rename.")
            return

        item = self.remote_tree.item(selected[0])
        display_name = item['text']
        old_name = display_name.split(' ', 1)[-1]

        new_name = simpledialog.askstring("Rename", f"Enter new name for '{old_name}':", initialvalue=old_name,
                                          parent=self)
        if not new_name or new_name == old_name: return

        current_dir = self.remote_path_var.get()
        old_path = os.path.join(current_dir, old_name).replace('\\', '/')
        new_path = os.path.join(current_dir, new_name).replace('\\', '/')

        try:
            self.sftp.rename(old_path, new_path)
            self.log(f"Renamed '{old_name}' to '{new_name}'\n", 'success')
            self._populate_remote_tree()
        except Exception as e:
            messagebox.showerror("Error", f"Could not rename item:\n{e}")

    def _delete_remote(self):
        selected_items = self.remote_tree.selection()
        if not selected_items:
            messagebox.showwarning("Delete", "Please select items to delete.")
            return

        item_names = [self.remote_tree.item(i)['text'] for i in selected_items]
        if not messagebox.askyesno("Confirm Delete",
                                   f"Are you sure you want to permanently delete:\n\n" + "\n".join(item_names)):
            return

        current_dir = self.remote_path_var.get()
        for item_id in selected_items:
            item = self.remote_tree.item(item_id)
            display_name = item['text']
            name = display_name.split(' ', 1)[-1]
            item_type = item['values'][1]
            path = os.path.join(current_dir, name).replace('\\', '/')

            try:
                if item_type == "Folder":
                    self._delete_remote_folder_recursive(path)
                else:
                    self.sftp.remove(path)
                self.log(f"Deleted: {path}\n", 'success')
            except Exception as e:
                self.log(f"Failed to delete {path}:\n{e}\n", 'error')

        self._populate_remote_tree()

    def _delete_remote_folder_recursive(self, path):
        """Recursively delete a remote folder and its contents."""
        for attr in self.sftp.listdir_attr(path):
            item_path = os.path.join(path, attr.filename).replace('\\', '/')
            if stat.S_ISDIR(attr.st_mode):
                self._delete_remote_folder_recursive(item_path)
            else:
                self.sftp.remove(item_path)
        self.sftp.rmdir(path)

    def _edit_remote_file(self):
        selected = self.remote_tree.selection()
        if len(selected) != 1:
            messagebox.showwarning("Edit File", "Please select exactly one file to edit.")
            return

        item = self.remote_tree.item(selected[0])
        display_name = item['text']
        name = display_name.split(' ', 1)[-1]
        item_type = item['values'][1]

        if item_type != "File":
            messagebox.showwarning("Edit File", "Only files can be edited.")
            return

        _, ext = os.path.splitext(name)
        editable_extensions = ['.py', '.js', '.json', '.html', '.css', '.php', '.txt', '.md', '.env', '.yml', '.yaml',
                               '.sh', '.xml']
        if ext.lower() not in editable_extensions and not name.lower().endswith(('.conf', '.cfg', '.ini')):
            if not messagebox.askyesno("Edit File",
                                       "This file may not be text-based. Are you sure you want to try to edit it?"):
                return

        current_dir = self.remote_path_var.get()
        remote_path = os.path.join(current_dir, name).replace('\\', '/')
        FileEditor(self, self.sftp, remote_path, self.log)

    def _on_close(self):
        self.sftp.close()
        self.log("SFTP session closed.\n", 'info')
        self.destroy()


class FileEditor(tk.Toplevel):
    def __init__(self, parent, sftp_client, remote_path, log_callback):
        super().__init__(parent)
        self.sftp = sftp_client
        self.remote_path = remote_path
        self.log = log_callback
        self.is_dirty = False

        self.title(f"Editing: {os.path.basename(remote_path)}")
        self.geometry("900x700")
        self.transient(parent)
        self.grab_set()

        # --- Toolbar ---
        toolbar = tb.Frame(self, padding=(5, 2))
        toolbar.pack(side=TOP, fill=X)

        self.save_btn = tb.Button(toolbar, text="Save", command=self._save_file_content, bootstyle=SUCCESS)
        self.save_btn.pack(side=LEFT, padx=2)

        tb.Button(toolbar, text="Find", command=self._open_find_dialog).pack(side=LEFT, padx=2)
        tb.Button(toolbar, text="Go To", command=self._go_to_line).pack(side=LEFT, padx=2)

        tb.Separator(toolbar, orient=HORIZONTAL).pack(side=LEFT, padx=5, fill=Y)

        tb.Button(toolbar, text="Undo", command=self._undo).pack(side=LEFT, padx=2)
        tb.Button(toolbar, text="Redo", command=self._redo).pack(side=LEFT, padx=2)

        tb.Separator(toolbar, orient=HORIZONTAL).pack(side=LEFT, padx=5, fill=Y)

        tb.Button(toolbar, text="Cut", command=self._cut).pack(side=LEFT, padx=2)
        tb.Button(toolbar, text="Copy", command=self._copy).pack(side=LEFT, padx=2)
        tb.Button(toolbar, text="Paste", command=self._paste).pack(side=LEFT, padx=2)

        # --- Text Area ---
        self.text_area = scrolledtext.ScrolledText(self, wrap="word", font=("Consolas", 10), undo=True)
        self.text_area.pack(fill=BOTH, expand=True)
        self.text_area.bind("<<Modified>>", self._on_text_modified)

        # --- Status Bar ---
        status_bar_frame = tb.Frame(self, padding=(5, 2))
        status_bar_frame.pack(side=BOTTOM, fill=X)
        self.status_var = tk.StringVar(value=f"Loading {remote_path}...")
        self.line_col_var = tk.StringVar(value="Ln 1, Col 1")
        tb.Label(status_bar_frame, textvariable=self.status_var).pack(side=LEFT)
        tb.Label(status_bar_frame, textvariable=self.line_col_var).pack(side=RIGHT)

        self.text_area.bind("<KeyRelease>", self._update_status)
        self.text_area.bind("<ButtonRelease-1>", self._update_status)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind_shortcuts()

        threading.Thread(target=self._load_file_content, daemon=True).start()

    def bind_shortcuts(self):
        self.text_area.bind("<Control-z>", self._undo)
        self.text_area.bind("<Control-y>", self._redo)
        self.text_area.bind("<Control-f>", self._open_find_dialog)
        self.text_area.bind("<Control-g>", self._go_to_line)
        self.text_area.bind("<Control-s>", self._save_file_content)

    def _update_status(self, event=None):
        row, col = self.text_area.index(tk.INSERT).split('.')
        self.line_col_var.set(f"Ln {row}, Col {int(col) + 1}")

    def _on_text_modified(self, event=None):
        if self.text_area.edit_modified():
            self.is_dirty = True
            self.title(f"Editing: {os.path.basename(self.remote_path)} *")
        self.text_area.edit_modified(False)  # Reset the flag

    def _undo(self, event=None):
        try:
            self.text_area.edit_undo()
        except tk.TclError:
            pass
        return "break"

    def _redo(self, event=None):
        try:
            self.text_area.edit_redo()
        except tk.TclError:
            pass
        return "break"

    def _cut(self):
        self.text_area.event_generate("<<Cut>>")

    def _copy(self):
        self.text_area.event_generate("<<Copy>>")

    def _paste(self):
        self.text_area.event_generate("<<Paste>>")

    def _go_to_line(self, event=None):
        line = simpledialog.askinteger("Go To Line", "Enter line number:", parent=self)
        if line:
            self.text_area.mark_set(tk.INSERT, f"{line}.0")
            self.text_area.see(tk.INSERT)
            self.text_area.focus_set()
        return "break"

    def _open_find_dialog(self, event=None):
        FindDialog(self, self.text_area)
        return "break"

    def _load_file_content(self):
        try:
            with self.sftp.open(self.remote_path, 'r') as f:
                content = f.read().decode('utf-8')

            self.after(0, lambda: self.text_area.insert("1.0", content))
            self.after(0, self._update_status)
            self.after(0, lambda: self.status_var.set("File loaded successfully."))
            self.after(0, lambda: self.text_area.edit_reset())
            self.after(0, lambda: self.text_area.edit_modified(False))
        except Exception as e:
            self.after(0, lambda: messagebox.showerror("Error", f"Failed to load file: {e}", parent=self))
            self.after(0, self.destroy)

    def _save_file_content(self, event=None):
        self.save_btn.config(state=tk.DISABLED)
        self.status_var.set("Saving...")
        threading.Thread(target=self._save_in_thread, daemon=True).start()
        return "break"

    def _save_in_thread(self):
        try:
            content = self.text_area.get("1.0", "end-1c")  # Exclude final newline
            with self.sftp.open(self.remote_path, 'w') as f:
                f.write(content)
            self.is_dirty = False
            self.after(0, lambda: self.title(f"Editing: {os.path.basename(self.remote_path)}"))
            self.after(0, lambda: self.status_var.set("File saved successfully."))
            self.log(f"Edited and saved file: {self.remote_path}\n", 'success')
        except Exception as e:
            self.after(0, lambda: messagebox.showerror("Save Error", f"Failed to save file: {e}", parent=self))
            self.after(0, lambda: self.status_var.set("Save failed!"))
        finally:
            self.after(0, lambda: self.save_btn.config(state=tk.NORMAL))

    def _on_close(self):
        if self.is_dirty:
            if not messagebox.askyesno("Unsaved Changes", "You have unsaved changes. Are you sure you want to close?",
                                       parent=self):
                return
        self.destroy()


class FindDialog(tk.Toplevel):
    def __init__(self, parent, text_widget):
        super().__init__(parent)
        self.transient(parent)
        self.grab_set()
        self.title("Find & Replace")
        self.text_widget = text_widget

        # --- Widgets ---
        find_label = tb.Label(self, text="Find:")
        self.find_entry = tb.Entry(self)
        self.find_entry.focus_set()

        replace_label = tb.Label(self, text="Replace:")
        self.replace_entry = tb.Entry(self)

        find_btn = tb.Button(self, text="Find Next", command=self._find_next)
        replace_btn = tb.Button(self, text="Replace", command=self._replace)
        replace_all_btn = tb.Button(self, text="Replace All", command=self._replace_all)

        # --- Layout ---
        find_label.grid(row=0, column=0, padx=5, pady=5, sticky="w")
        self.find_entry.grid(row=0, column=1, padx=5, pady=5, columnspan=2)
        replace_label.grid(row=1, column=0, padx=5, pady=5, sticky="w")
        self.replace_entry.grid(row=1, column=1, padx=5, pady=5, columnspan=2)
        find_btn.grid(row=0, column=3, padx=5, pady=5)
        replace_btn.grid(row=1, column=3, padx=5, pady=5)
        replace_all_btn.grid(row=2, column=3, padx=5, pady=5, sticky="e")

        self.text_widget.tag_remove("found", "1.0", tk.END)
        self.text_widget.tag_configure("found", background="yellow", foreground="black")

    def _find_next(self, start_index=None):
        self.text_widget.tag_remove("found", "1.0", tk.END)
        query = self.find_entry.get()
        if not query: return

        start = start_index or self.text_widget.index(tk.INSERT)
        pos = self.text_widget.search(query, start, stopindex=tk.END)

        if pos:
            end_pos = f"{pos}+{len(query)}c"
            self.text_widget.mark_set(tk.INSERT, end_pos)
            self.text_widget.see(tk.INSERT)
            self.text_widget.tag_add("found", pos, end_pos)
            self.find_entry.focus_set()
            return pos, end_pos
        else:
            messagebox.showinfo("Not Found", "No more occurrences found.", parent=self)
            return None, None

    def _replace(self):
        query = self.find_entry.get()
        replace_text = self.replace_entry.get()

        if not query: return

        # Check if there is a selection matching "found"
        if self.text_widget.tag_ranges("found"):
            start, end = self.text_widget.tag_ranges("found")
            self.text_widget.delete(start, end)
            self.text_widget.insert(start, replace_text)
            self._find_next(start_index=f"{start}+{len(replace_text)}c")
        else:
            self._find_next()

    def _replace_all(self):
        query = self.find_entry.get()
        replace_text = self.replace_entry.get()
        if not query: return

        content = self.text_widget.get("1.0", tk.END)
        new_content, count = content.replace(query, replace_text), content.count(query)

        if count > 0:
            self.text_widget.delete("1.0", tk.END)
            self.text_widget.insert("1.0", new_content)
            messagebox.showinfo("Replace All", f"Replaced {count} occurrence(s).", parent=self)
        else:
            messagebox.showinfo("Replace All", "No occurrences found.", parent=self)


if __name__ == "__main__":
    root = tb.Window(themename="superhero")
    SSHManagerApp(root)
    root.mainloop()

