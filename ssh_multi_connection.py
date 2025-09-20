import os
import json
import io
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import scrolledtext, messagebox, BooleanVar
from tkinter import ttk

import paramiko

GROUPS_FILE = "groups.json"


def default_groups():
    return {
        "Default": {
            "host": "srv.example.com",
            "port": 22,
            "rsa_key": "-----BEGIN RSA PRIVATE KEY-----\nPASTE YOUR KEY HERE\n-----END RSA PRIVATE KEY-----",
            "users": ["demo"],
            "commands": ["cd hamsan && git pull", "php artisan migrate"]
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
        self.root.title("Multi-SSH Manager (Groups with Inline Keys & Commands)")
        self.root.geometry("1200x700")

        self.groups = load_groups()
        self.current_group_name = None
        self.connections = []  # list of connection dicts

        style = ttk.Style()
        style.theme_use("clam")

        # Top: group selector and send box
        top_frame = ttk.Frame(root, padding=6)
        top_frame.pack(fill=tk.X)

        ttk.Label(top_frame, text="Group:").pack(side=tk.LEFT, padx=(0, 6))
        self.group_cb = ttk.Combobox(top_frame, values=list(self.groups.keys()), state="readonly", width=30)
        self.group_cb.pack(side=tk.LEFT)
        self.group_cb.bind("<<ComboboxSelected>>", lambda e: self.load_group(self.group_cb.get()))

        ttk.Button(top_frame, text="Add Group", command=self.add_group_popup).pack(side=tk.LEFT, padx=6)
        ttk.Button(top_frame, text="Edit Group", command=self.edit_group_popup).pack(side=tk.LEFT)
        ttk.Button(top_frame, text="Delete Group", command=self.delete_current_group).pack(side=tk.LEFT, padx=6)

        # command entry on the right
        self.command_entry = ttk.Entry(top_frame, font=("Consolas", 12))
        self.command_entry.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=6)
        self.command_entry.bind("<Return>", lambda e: self.send_command())
        ttk.Button(top_frame, text="Send", command=self.send_command).pack(side=tk.RIGHT, padx=(0, 6))

        # Left: users + controls
        left_frame = ttk.Frame(root, padding=6)
        left_frame.pack(side=tk.LEFT, fill=tk.Y)

        ttk.Label(left_frame, text="Users:", font=("Arial", 10, "bold")).pack(anchor=tk.W)

        canvas = tk.Canvas(left_frame, height=380)
        scrollbar = ttk.Scrollbar(left_frame, orient="vertical", command=canvas.yview)
        self.checkbox_frame = ttk.Frame(canvas)
        self.checkbox_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.checkbox_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        controls_frame = ttk.Frame(left_frame)
        controls_frame.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(controls_frame, text="Add User", command=self.add_user_popup).pack(fill=tk.X, pady=2)
        ttk.Button(controls_frame, text="Delete Selected", command=self.delete_selected_users).pack(fill=tk.X, pady=2)
        ttk.Button(controls_frame, text="Select All", command=self.select_all_users).pack(fill=tk.X, pady=2)
        ttk.Button(controls_frame, text="Deselect All", command=self.deselect_all_users).pack(fill=tk.X, pady=2)

        ttk.Separator(left_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=8)
        ttk.Button(left_frame, text="Connect", command=self.connect_selected).pack(fill=tk.X, pady=2)
        ttk.Button(left_frame, text="Disconnect", command=self.disconnect_all).pack(fill=tk.X, pady=2)
        ttk.Button(left_frame, text="Exit", command=self.on_exit).pack(fill=tk.X, pady=(12, 2))

        # Quick commands per-group container
        self.quick_frame = ttk.Frame(left_frame)
        self.quick_frame.pack(fill=tk.X, pady=(10, 0))

        # Right: output
        right_frame = ttk.Frame(root, padding=6)
        right_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)
        self.output_area = scrolledtext.ScrolledText(right_frame, wrap=tk.WORD, font=("Consolas", 10), state=tk.DISABLED)
        self.output_area.pack(fill=tk.BOTH, expand=True)

        # maps for current group's user UI
        self.user_vars = {}    # username -> BooleanVar
        self.user_status = {}  # username -> tk.Label status box

        # initialize with first group (if any)
        if self.groups:
            first = list(self.groups.keys())[0]
            self.group_cb.set(first)
            self.load_group(first)

    # ---------------- Group operations ----------------
    def load_group(self, group_name):
        """Load a group's users into the UI and refresh quick commands."""
        if group_name not in self.groups:
            return
        self.current_group_name = group_name
        group = self.groups[group_name]

        # clear users UI
        for child in self.checkbox_frame.winfo_children():
            child.destroy()
        self.user_vars.clear()
        self.user_status.clear()

        # populate users
        for user in group.get("users", []):
            self.add_user_row(user)
            # default disconnected (red)
            self.set_user_status(user, "red")

        self.append_output(f"[INFO] Loaded group '{group_name}' (host={group.get('host')} port={group.get('port')})\n")
        self.refresh_quick_cmds()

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
        rsa_text = tk.Text(popup, width=60, height=10)
        commands_list = tk.Listbox(popup, height=6, selectmode=tk.SINGLE)

        previous_users = []
        if is_edit:
            group = self.groups[self.current_group_name]
            name_var.set(self.current_group_name)
            host_var.set(group.get("host", ""))
            port_var.set(str(group.get("port", 22)))
            rsa_text.insert("1.0", group.get("rsa_key", ""))
            for cmd in group.get("commands", []):
                commands_list.insert(tk.END, cmd)
            previous_users = list(group.get("users", []))

        # layout
        ttk.Label(popup, text="Group name:").grid(row=0, column=0, sticky=tk.W, padx=6, pady=6)
        name_entry = ttk.Entry(popup, textvariable=name_var)
        name_entry.grid(row=0, column=1, padx=6, pady=6)

        ttk.Label(popup, text="Host:").grid(row=1, column=0, sticky=tk.W, padx=6, pady=6)
        host_entry = ttk.Entry(popup, textvariable=host_var)
        host_entry.grid(row=1, column=1, padx=6, pady=6)

        ttk.Label(popup, text="Port:").grid(row=2, column=0, sticky=tk.W, padx=6, pady=6)
        port_entry = ttk.Entry(popup, textvariable=port_var)
        port_entry.grid(row=2, column=1, padx=6, pady=6)

        ttk.Label(popup, text="RSA Key:").grid(row=3, column=0, sticky=tk.NW, padx=6, pady=6)
        rsa_text.grid(row=3, column=1, columnspan=2, padx=6, pady=6)

        ttk.Label(popup, text="Commands:").grid(row=4, column=0, sticky=tk.NW, padx=6, pady=6)
        commands_list.grid(row=4, column=1, padx=6, pady=6)

        # command management helpers
        def add_cmd():
            cmd_win = tk.Toplevel(popup)
            cmd_win.title("Add Command")
            cmd_win.transient(popup)
            tk.Label(cmd_win, text="Command:").pack(pady=4)
            entry = ttk.Entry(cmd_win, width=60)
            entry.pack(pady=4)
            def save_cmd():
                val = entry.get().strip()
                if val:
                    commands_list.insert(tk.END, val)
                cmd_win.destroy()
            ttk.Button(cmd_win, text="Save", command=save_cmd).pack(pady=4)
            entry.focus_set()

        def edit_cmd():
            sel = commands_list.curselection()
            if not sel:
                return
            idx = sel[0]
            old_val = commands_list.get(idx)
            cmd_win = tk.Toplevel(popup)
            cmd_win.title("Edit Command")
            cmd_win.transient(popup)
            tk.Label(cmd_win, text="Command:").pack(pady=4)
            entry = ttk.Entry(cmd_win, width=60)
            entry.insert(0, old_val)
            entry.pack(pady=4)
            def save_cmd():
                val = entry.get().strip()
                if val:
                    commands_list.delete(idx)
                    commands_list.insert(idx, val)
                cmd_win.destroy()
            ttk.Button(cmd_win, text="Save", command=save_cmd).pack(pady=4)
            entry.focus_set()

        def delete_cmd():
            sel = commands_list.curselection()
            if sel:
                commands_list.delete(sel[0])

        cmd_btns = ttk.Frame(popup)
        cmd_btns.grid(row=5, column=1, pady=4)
        ttk.Button(cmd_btns, text="Add", command=add_cmd).pack(side=tk.LEFT, padx=2)
        ttk.Button(cmd_btns, text="Edit", command=edit_cmd).pack(side=tk.LEFT, padx=2)
        ttk.Button(cmd_btns, text="Delete", command=delete_cmd).pack(side=tk.LEFT, padx=2)

        def save():
            name = name_var.get().strip()
            if not name:
                messagebox.showwarning("Warning", "Group name required")
                return
            host = host_var.get().strip()
            port = int(port_var.get().strip() or 22)
            rsa_key = rsa_text.get("1.0", tk.END).strip()
            if not rsa_key.startswith("-----BEGIN"):
                messagebox.showwarning("Warning", "Invalid RSA key. Make sure you pasted the whole private key.")
                return
            commands = [commands_list.get(i) for i in range(commands_list.size())]

            # if renaming, keep previous users
            users_to_keep = previous_users if is_edit else []

            if is_edit and name != self.current_group_name:
                if name in self.groups:
                    messagebox.showwarning("Warning", "Group name already exists")
                    return
                # delete old entry after we read previous users
                del self.groups[self.current_group_name]

            self.groups[name] = {
                "host": host,
                "port": port,
                "rsa_key": rsa_key,
                "users": users_to_keep,
                "commands": commands
            }
            save_groups(self.groups)
            # refresh combobox values and load the new/edited group
            self.group_cb.config(values=list(self.groups.keys()))
            self.group_cb.set(name)
            self.load_group(name)
            popup.destroy()

        ttk.Button(popup, text="Save", command=save).grid(row=6, column=1, pady=8)

    def delete_current_group(self):
        if not self.current_group_name:
            return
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
                for c in self.checkbox_frame.winfo_children():
                    c.destroy()
                self.refresh_quick_cmds()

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
        # schedule on main thread
        try:
            self.root.after(0, _set)
        except Exception:
            # if root is destroyed, ignore
            pass

    def add_user_popup(self):
        if not self.current_group_name:
            messagebox.showwarning("Warning", "Select a group first")
            return
        popup = tk.Toplevel(self.root)
        popup.title("Add User")
        popup.transient(self.root)
        popup.grab_set()
        ttk.Label(popup, text="Username:").pack(padx=6, pady=6)
        entry = ttk.Entry(popup)
        entry.pack(padx=6, pady=6)
        def save():
            user = entry.get().strip()
            if not user:
                messagebox.showwarning("Warning", "Username required")
                return
            if user in self.user_vars:
                messagebox.showwarning("Warning", "User already exists in this group")
                return
            self.add_user_row(user)
            self.groups[self.current_group_name]["users"].append(user)
            save_groups(self.groups)
            popup.destroy()
        ttk.Button(popup, text="Save", command=save).pack(pady=6)
        entry.focus_set()

    def delete_selected_users(self):
        if not self.current_group_name:
            messagebox.showwarning("Warning", "Select a group first")
            return
        to_delete = [u for u, var in self.user_vars.items() if var.get()]
        if not to_delete:
            messagebox.showwarning("Warning", "No users selected to delete!")
            return
        if not messagebox.askyesno("Confirm", f"Delete {len(to_delete)} user(s) from group '{self.current_group_name}'?"):
            return
        for user in to_delete:
            # remove UI row
            for child in list(self.checkbox_frame.winfo_children()):
                for sub in child.winfo_children():
                    try:
                        if isinstance(sub, ttk.Checkbutton) and sub.cget("text") == user:
                            child.destroy()
                            break
                    except Exception:
                        pass
            self.user_vars.pop(user, None)
            self.user_status.pop(user, None)
            if user in self.groups[self.current_group_name]["users"]:
                self.groups[self.current_group_name]["users"].remove(user)
        save_groups(self.groups)

    def select_all_users(self):
        for var in self.user_vars.values():
            var.set(True)

    def deselect_all_users(self):
        for var in self.user_vars.values():
            var.set(False)

    # ---------------- Quick commands (per group) ----------------
    def refresh_quick_cmds(self):
        for child in self.quick_frame.winfo_children():
            child.destroy()
        if not self.current_group_name:
            return
        cmds = self.groups[self.current_group_name].get("commands", [])
        if not cmds:
            return
        ttk.Label(self.quick_frame, text="Quick Commands:", font=("Arial", 10, "bold")).pack(anchor=tk.W)
        for cmd in cmds:
            # capture cmd in default arg
            ttk.Button(self.quick_frame, text=cmd, command=lambda c=cmd: self.send_preset(c)).pack(fill=tk.X, pady=1)

    # ---------------- SSH connect / disconnect / send ----------------
    def connect_selected(self):
        if not self.current_group_name:
            messagebox.showwarning("Warning", "Select a group first")
            return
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
        self.append_output(f"[INFO] Connecting to {len(servers)} user(s) in group '{self.current_group_name}'...\n")

        def task():
            with ThreadPoolExecutor(max_workers=min(10, len(servers))) as executor:
                future_to_server = {executor.submit(connect_ssh, s, rsa_key): s for s in servers}
                for future in as_completed(future_to_server):
                    server = future_to_server[future]
                    try:
                        conn, error = future.result()
                    except Exception:
                        conn = None
                        error = traceback.format_exc()
                    if conn:
                        self.connections.append(conn)
                        self.append_output(f"[OK] Connected: {conn['username']}@{conn['host']}\n")
                        self.set_user_status(conn['username'], "green")
                    else:
                        # show error trace
                        self.append_output(f"[FAIL] {server['username']}@{server['host']} → {error}\n")
                        self.set_user_status(server['username'], "yellow")
            # if none connected, popup error but do it on main thread
            if not self.connections:
                self.root.after(0, lambda: messagebox.showerror("Error", "No active connections!"))

        threading.Thread(target=task, daemon=True).start()

    def disconnect_all(self):
        if not self.connections:
            messagebox.showinfo("Info", "No active connections to disconnect.")
            return
        for conn in list(self.connections):
            try:
                conn["client"].close()
            except Exception:
                pass
            self.set_user_status(conn["username"], "red")
        self.connections.clear()
        self.append_output("[INFO] Disconnected from all servers.\n")

    def send_command(self):
        cmd = self.command_entry.get().strip()
        if not cmd:
            return
        self._send_to_all(cmd)
        self.command_entry.delete(0, tk.END)

    def send_preset(self, cmd):
        self._send_to_all(cmd)

    def _send_to_all(self, cmd):
        if not self.connections:
            messagebox.showwarning("Warning", "No active connections!")
            return
        self.append_output(f"\n>>> {cmd}\n")

        def task(conn):
            try:
                conn["channel"].send(cmd + "\n")
                output = read_output(conn["channel"])
                return conn, output, None
            except Exception:
                return conn, "", traceback.format_exc()

        def run():
            with ThreadPoolExecutor(max_workers=len(self.connections)) as executor:
                futures = [executor.submit(task, c) for c in self.connections]
                for future in as_completed(futures):
                    try:
                        conn, output, error = future.result()
                    except Exception:
                        conn = None
                        output = ""
                        error = traceback.format_exc()
                    if conn:
                        self.append_output(f"\n[{conn['username']}@{conn['host']}]\n")
                        self.append_output("=" * 80 + "\n")
                        if error:
                            self.append_output(f"[ERROR]\n{error}\n")
                        else:
                            try:
                                self.append_output(fix_output(output) + "\n")
                            except Exception:
                                self.append_output(output + "\n")
                        self.append_output("=" * 80 + "\n")
                    else:
                        # shouldn't happen often, but print error
                        self.append_output(f"[ERROR] Unknown connection error:\n{error}\n")

        threading.Thread(target=run, daemon=True).start()

    # ---------------- UI helpers ----------------
    def append_output(self, text):
        try:
            self.output_area.config(state=tk.NORMAL)
            self.output_area.insert(tk.END, text)
            self.output_area.see(tk.END)
            self.output_area.config(state=tk.DISABLED)
        except Exception:
            # ignore if UI is shutting down
            pass

    def on_exit(self):
        for conn in self.connections:
            try:
                conn["client"].close()
            except Exception:
                pass
        try:
            self.root.quit()
        except Exception:
            pass


if __name__ == "__main__":
    root = tk.Tk()
    app = SSHManagerApp(root)
    root.mainloop()
