import os
import subprocess


def pick_folder():
    """Open the native folder picker on this machine; returns "" if cancelled or unavailable."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        return filedialog.askdirectory(title="Select build folder", parent=root) or ""
    finally:
        root.destroy()


def open_in_explorer(path, select=False):
    """Open a folder in Explorer, or open the folder holding `path` with that file selected."""
    if select:
        subprocess.Popen(["explorer", f"/select,{os.path.normpath(path)}"])
    else:
        os.startfile(os.path.normpath(path))
