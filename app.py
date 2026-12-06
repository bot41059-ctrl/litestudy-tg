import os
import json
import time
import uuid
import asyncio
import datetime
import base64
import urllib.parse
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
import re
import traceback
import shutil
from flask import Flask, render_template_string, request, jsonify

try:
    import tkinter as tk
    from tkinter import filedialog
    TK_AVAILABLE = True
except Exception:
    tk = None
    filedialog = None
    TK_AVAILABLE = False

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

app = Flask(__name__)

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, ngrok-skip-browser-warning"
    return response

@app.before_request
def handle_options_preflight():
    if request.method == "OPTIONS":
        return ("", 204)

# --- CONFIGURATION ---
AUTH_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJtb2JpbGUiOiI5ODQzMTI4NTI0NzEiLCJuYW1lIjoiUFdUaG9yIFVzZXIgNWVkN2I2NGUiLCJyYW5kb21JZCI6IjVlZDdiNjRlLTI4NjktNDBkMS1hZGRlLWM4YWQ5YjkxY2Y5NSIsImF1dGhUeXBlIjoiZGlyZWN0X2xvZ2luIiwiZGlyZWN0TG9naW4iOnRydWUsImlhdCI6MTc5MTA0MTc2NCwiZXhwIjoxNzk4ODE3NzY0fQ.SD6vrDnCWquB6HDNbHlbxmSSqOt-4YRe9iwh2h4HOO8"

APP_DIR = os.path.dirname(os.path.abspath(__file__))
TG_CONFIG_PATH = os.path.join(APP_DIR, "tg_config.json")

state_lock = threading.Lock()
ext_queue_lock = threading.Lock()
ext_queue = []
ext_max_concurrent = 3
default_ext_base_path = os.path.join(os.path.expanduser("~"), "Downloads", "PW_Downloads")
if os.path.exists("/content"):
    default_ext_base_path = "/content/PW_Downloads"

tg_config = {
    "enabled": False,
    "api_id": "",
    "api_hash": "",
    "bot_token": "",
    "chat_id": "",
    "delete_after_upload": False,
}

def load_tg_config():
    global tg_config
    if os.path.exists(TG_CONFIG_PATH):
        try:
            with open(TG_CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict):
                    tg_config.update(saved)
        except Exception:
            pass
    if os.environ.get("TG_API_ID"): tg_config["api_id"] = os.environ["TG_API_ID"].strip()
    if os.environ.get("TG_API_HASH"): tg_config["api_hash"] = os.environ["TG_API_HASH"].strip()
    if os.environ.get("TG_BOT_TOKEN"): tg_config["bot_token"] = os.environ["TG_BOT_TOKEN"].strip()
    if os.environ.get("TG_CHAT_ID"): tg_config["chat_id"] = os.environ["TG_CHAT_ID"].strip()
    if os.environ.get("TG_ENABLED") is not None:
        tg_config["enabled"] = os.environ["TG_ENABLED"].strip().lower() in ("1", "true", "yes")
    elif tg_config["api_id"] and tg_config["api_hash"] and tg_config["bot_token"] and tg_config["chat_id"]:
        tg_config["enabled"] = True
    if os.environ.get("TG_DELETE_AFTER_UPLOAD") is not None:
        tg_config["delete_after_upload"] = os.environ["TG_DELETE_AFTER_UPLOAD"].strip().lower() in ("1", "true", "yes")

def save_tg_config():
    try:
        with open(TG_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(tg_config, f, indent=2)
    except Exception:
        pass

load_tg_config()

def resolve_tool(name):
    for cand in (
        os.path.join(APP_DIR, f"{name}.exe"),
        os.path.join(APP_DIR, name),
        shutil.which(name),
    ):
        if cand and os.path.exists(cand):
            return cand
    return name

_nm3u8_caps_cache = {}

def get_nm3u8_caps(nm_path):
    if nm_path in _nm3u8_caps_cache:
        return _nm3u8_caps_cache[nm_path]
    caps = {"http_timeout": False, "decryption_engine": False, "realtime_decrypt": False}
    try:
        res = subprocess.run([nm_path, "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=8)
        out = res.stdout or ""
        caps["http_timeout"] = "--http-request-timeout" in out
        caps["decryption_engine"] = "--decryption-engine" in out
        caps["realtime_decrypt"] = "--mp4-real-time-decryption" in out
    except Exception:
        pass
    _nm3u8_caps_cache[nm_path] = caps
    return caps

def has_gui_display():
    if not TK_AVAILABLE:
        return False
    if os.name != "nt" and not os.environ.get("DISPLAY"):
        return False
    return True

def sanitize_base_path(raw_path):
    p = (raw_path or "").strip()
    if not p:
        return default_ext_base_path
    if os.name != "nt":
        if re.match(r'^[A-Za-z]:[\\/]', p) or ('\\' in p and not p.startswith('/')):
            return default_ext_base_path
    return p

# Global State Engine
dl_state = {
    "is_downloading": False,
    "is_paused": False,
    "skip_current": False,
    "cancel_requested": False,
    "current_pid": None,
    "active_task": None, 
    "file_progress": 0.0,
    "overall_progress": 0.0,
    "speed": "0 KB/s",
    "eta": "00:00:00",
    "elapsed": "00:00:00",
    "total_selected": 0,
    "completed_items": 0,
    "disk_free_gb": 0.0,
    "logs": []
}

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>PW Pro | Ultra Engine</title>
    <!-- Fonts -->
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
    <!-- Font Awesome -->
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
    <style>
        :root {
            --bg-void: #070913;
            --bg-panel: rgba(15, 23, 42, 0.75);
            --bg-card: rgba(20, 29, 53, 0.65);
            --bg-card-hover: rgba(30, 43, 77, 0.8);
            --bg-input: rgba(10, 15, 30, 0.85);
            --border-subtle: rgba(255, 255, 255, 0.08);
            --border-hover: rgba(99, 102, 241, 0.4);
            --border-focus: rgba(99, 102, 241, 0.7);
            --primary: #6366f1;
            --primary-hover: #4f46e5;
            --primary-glow: rgba(99, 102, 241, 0.35);
            --primary-gradient: linear-gradient(135deg, #6366f1 0%, #8b5cf6 50%, #ec4899 100%);
            --accent-cyan: #06b6d4;
            --accent-emerald: #10b981;
            --accent-amber: #f59e0b;
            --accent-rose: #f43f5e;
            --text-title: #ffffff;
            --text-main: #e2e8f0;
            --text-muted: #94a3b8;
            --text-dim: #64748b;
            --radius-lg: 16px;
            --radius-md: 10px;
            --radius-sm: 6px;
            --transition-smooth: all 0.25s cubic-bezier(0.4, 0, 0.2, 1);
        }

        * { box-sizing: border-box; margin: 0; padding: 0; }

        body {
            font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
            background-color: var(--bg-void);
            background-image:
                radial-gradient(circle at 10% 15%, rgba(99, 102, 241, 0.12) 0px, transparent 45%),
                radial-gradient(circle at 90% 85%, rgba(236, 72, 153, 0.09) 0px, transparent 45%),
                radial-gradient(circle at 50% 50%, rgba(6, 182, 212, 0.06) 0px, transparent 55%);
            color: var(--text-main);
            font-size: 13px;
            height: 100vh;
            display: flex;
            flex-direction: column;
            padding: 16px 22px;
            overflow: hidden;
            user-select: none;
        }

        /* Modern Scrollbars */
        ::-webkit-scrollbar { width: 6px; height: 6px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.12); border-radius: 999px; }
        ::-webkit-scrollbar-thumb:hover { background: rgba(99, 102, 241, 0.5); }

        /* Header */
        .app-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 0 4px 14px 4px;
            border-bottom: 1px solid var(--border-subtle);
            margin-bottom: 16px;
            flex-shrink: 0;
        }

        .brand-logo {
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .brand-icon {
            width: 38px;
            height: 38px;
            border-radius: 10px;
            background: var(--primary-gradient);
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 0 16px var(--primary-glow);
            font-size: 18px;
            color: #fff;
            animation: pulse-ring 3s infinite;
        }

        @keyframes pulse-ring {
            0% { box-shadow: 0 0 0 0 rgba(99, 102, 241, 0.6); }
            70% { box-shadow: 0 0 0 8px rgba(99, 102, 241, 0); }
            100% { box-shadow: 0 0 0 0 rgba(99, 102, 241, 0); }
        }

        .brand-title {
            font-size: 18px;
            font-weight: 800;
            color: var(--text-title);
            letter-spacing: -0.3px;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .badge-pro {
            font-size: 10px;
            font-weight: 700;
            padding: 2px 7px;
            border-radius: 999px;
            background: linear-gradient(135deg, rgba(99, 102, 241, 0.2), rgba(236, 72, 153, 0.2));
            border: 1px solid rgba(99, 102, 241, 0.4);
            color: #a5b4fc;
            letter-spacing: 0.5px;
            text-transform: uppercase;
        }

        .header-actions {
            display: flex;
            align-items: center;
            gap: 14px;
        }

        .storage-pill {
            display: flex;
            align-items: center;
            gap: 9px;
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            padding: 6px 14px;
            border-radius: 999px;
            font-size: 11px;
            color: var(--text-muted);
            backdrop-filter: blur(12px);
        }

        .storage-mini-bar {
            width: 48px;
            height: 5px;
            background: rgba(255, 255, 255, 0.1);
            border-radius: 999px;
            overflow: hidden;
        }

        .storage-mini-fill {
            height: 100%;
            background: var(--accent-emerald);
            border-radius: 999px;
            transition: width 0.4s ease;
        }

        .status-pill {
            display: flex;
            align-items: center;
            gap: 8px;
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            padding: 6px 14px;
            border-radius: 999px;
            font-size: 11px;
            font-weight: 600;
            color: var(--text-main);
        }

        .pulse-indicator {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: var(--text-dim);
            transition: var(--transition-smooth);
        }

        .pulse-indicator.active {
            background: var(--accent-emerald);
            box-shadow: 0 0 10px var(--accent-emerald);
            animation: pulse-glow 1.5s infinite;
        }

        .pulse-indicator.paused {
            background: var(--accent-amber);
            box-shadow: 0 0 10px var(--accent-amber);
        }

        @keyframes pulse-glow {
            0%, 100% { opacity: 1; transform: scale(1); }
            50% { opacity: 0.5; transform: scale(1.2); }
        }

        /* Layout Grid */
        .main-container {
            display: grid;
            grid-template-columns: 1.55fr 1fr;
            gap: 18px;
            flex: 1;
            min-height: 0;
        }

        /* Glass Panel */
        .glass-panel {
            background: var(--bg-panel);
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg);
            padding: 16px;
            display: flex;
            flex-direction: column;
            min-height: 0;
            box-shadow: 0 20px 40px -15px rgba(0, 0, 0, 0.65), inset 0 1px 0 rgba(255, 255, 255, 0.08);
            position: relative;
        }

        /* Drop Zone */
        .drop-zone {
            border: 1.5px dashed rgba(99, 102, 241, 0.35);
            border-radius: var(--radius-md);
            padding: 14px;
            text-align: center;
            background: rgba(10, 15, 30, 0.6);
            position: relative;
            cursor: pointer;
            transition: var(--transition-smooth);
            margin-bottom: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 12px;
        }

        .drop-zone:hover, .drop-zone.dragover {
            border-color: var(--primary);
            background: rgba(99, 102, 241, 0.08);
            box-shadow: 0 0 16px rgba(99, 102, 241, 0.15);
        }

        .drop-zone-badge {
            font-size: 11px;
            font-weight: 600;
            padding: 5px 12px;
            border-radius: var(--radius-sm);
            background: rgba(99, 102, 241, 0.15);
            border: 1px solid rgba(99, 102, 241, 0.35);
            color: #c7d2fe;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            transition: var(--transition-smooth);
            flex-shrink: 0;
            pointer-events: none;
        }

        .drop-zone:hover .drop-zone-badge {
            background: rgba(99, 102, 241, 0.3);
            border-color: var(--primary);
            color: #fff;
            box-shadow: 0 0 12px rgba(99, 102, 241, 0.4);
            transform: translateY(-1px);
        }

        .drop-zone-icon {
            width: 36px;
            height: 36px;
            border-radius: 8px;
            background: rgba(99, 102, 241, 0.15);
            display: flex;
            align-items: center;
            justify-content: center;
            color: var(--primary);
            font-size: 16px;
            flex-shrink: 0;
        }

        .drop-zone-content {
            text-align: left;
            flex: 1;
        }

        .drop-zone-content h4 {
            color: var(--text-title);
            font-size: 13px;
            font-weight: 600;
            margin-bottom: 2px;
        }

        .drop-zone-content p {
            color: var(--text-muted);
            font-size: 11px;
        }

        /* Config Row */
        .config-row {
            display: grid;
            grid-template-columns: 1fr 140px;
            gap: 10px;
            margin-bottom: 12px;
        }

        .form-group {
            display: flex;
            flex-direction: column;
            gap: 5px;
        }

        .form-label {
            font-size: 10px;
            font-weight: 700;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.6px;
            display: flex;
            align-items: center;
            gap: 5px;
        }

        .input-group {
            display: flex;
            gap: 6px;
        }

        input[type="text"], input[type="number"], select {
            width: 100%;
            background: var(--bg-input);
            border: 1px solid var(--border-subtle);
            color: var(--text-main);
            padding: 8px 12px;
            border-radius: var(--radius-sm);
            font-size: 12px;
            font-family: inherit;
            outline: none;
            transition: var(--transition-smooth);
        }

        input[type="text"]:focus, input[type="number"]:focus, select:focus {
            border-color: var(--border-focus);
            box-shadow: 0 0 0 3px rgba(99, 102, 241, 0.2);
            background: rgba(14, 20, 42, 0.95);
        }

        /* Buttons */
        .btn {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 7px;
            padding: 8px 14px;
            border-radius: var(--radius-sm);
            font-size: 12px;
            font-weight: 600;
            font-family: inherit;
            cursor: pointer;
            border: none;
            outline: none;
            transition: var(--transition-smooth);
            white-space: nowrap;
            color: #fff;
        }

        .btn:active { transform: scale(0.97); }

        .btn-primary {
            background: var(--primary-gradient);
            box-shadow: 0 4px 12px var(--primary-glow);
        }

        .btn-primary:hover {
            box-shadow: 0 6px 18px rgba(99, 102, 241, 0.5);
            transform: translateY(-1px);
        }

        .btn-success {
            background: linear-gradient(135deg, #10b981, #059669);
            box-shadow: 0 4px 12px rgba(16, 185, 129, 0.3);
        }

        .btn-warning {
            background: linear-gradient(135deg, #f59e0b, #d97706);
            color: #000;
            font-weight: 700;
        }

        .btn-danger {
            background: linear-gradient(135deg, #f43f5e, #e11d48);
            box-shadow: 0 4px 12px rgba(244, 63, 94, 0.3);
        }

        .btn-ghost {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            color: var(--text-main);
        }

        .btn-ghost:hover {
            background: var(--bg-card-hover);
            border-color: var(--border-hover);
            color: #fff;
        }

        .btn:disabled {
            opacity: 0.45;
            cursor: not-allowed;
            transform: none !important;
            box-shadow: none !important;
        }

        /* Search & Filter Bar */
        .tree-toolbar {
            display: flex;
            flex-direction: column;
            gap: 8px;
            background: rgba(10, 15, 30, 0.7);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 9px 12px;
            margin-bottom: 10px;
        }

        .search-box-wrap {
            display: flex;
            align-items: center;
            gap: 8px;
            background: var(--bg-input);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-sm);
            padding: 4px 10px;
        }

        .search-box-wrap i {
            color: var(--text-dim);
            font-size: 11px;
        }

        .search-box-wrap input {
            border: none;
            background: transparent;
            padding: 3px 0;
            font-size: 12px;
            color: var(--text-title);
            width: 100%;
        }

        .search-box-wrap input:focus { box-shadow: none; }

        .search-clear {
            cursor: pointer;
            color: var(--text-dim);
            font-size: 11px;
            display: none;
        }

        .search-clear:hover { color: var(--text-title); }

        .filter-chips-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 6px;
            flex-wrap: wrap;
        }

        .filter-chips {
            display: flex;
            gap: 5px;
        }

        .chip {
            font-size: 10px;
            font-weight: 600;
            padding: 3px 9px;
            border-radius: 999px;
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            color: var(--text-muted);
            cursor: pointer;
            transition: var(--transition-smooth);
        }

        .chip:hover, .chip.active {
            background: rgba(99, 102, 241, 0.2);
            border-color: var(--primary);
            color: #fff;
        }

        .batch-quick-actions {
            display: flex;
            gap: 5px;
        }

        .btn-mini {
            padding: 3px 7px;
            font-size: 10px;
            border-radius: 4px;
        }

        /* Tree Explorer Container */
        .tree-container {
            flex: 1;
            overflow-y: auto;
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            background: rgba(8, 12, 24, 0.75);
            padding: 10px;
            min-height: 0;
        }

        .tree-empty {
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            height: 100%;
            color: var(--text-dim);
            gap: 10px;
            padding: 40px 20px;
            text-align: center;
        }

        .tree-empty i {
            font-size: 36px;
            color: rgba(99, 102, 241, 0.3);
        }

        /* Accordion Node Hierarchy */
        .subject-card {
            background: rgba(17, 24, 48, 0.55);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-sm);
            margin-bottom: 8px;
            overflow: hidden;
            transition: var(--transition-smooth);
        }

        .subject-card:hover {
            border-color: rgba(99, 102, 241, 0.25);
        }

        .subject-header {
            padding: 9px 12px;
            display: flex;
            align-items: center;
            gap: 9px;
            background: rgba(22, 33, 62, 0.4);
            cursor: pointer;
            transition: var(--transition-smooth);
        }

        .subject-header:hover {
            background: rgba(30, 44, 82, 0.6);
        }

        .chevron {
            font-size: 11px;
            color: var(--text-dim);
            transition: transform 0.2s ease;
            width: 14px;
            text-align: center;
        }

        .chevron.open { transform: rotate(90deg); color: var(--primary); }

        .subject-title {
            font-weight: 700;
            color: var(--text-title);
            font-size: 13px;
            flex: 1;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .node-counter {
            font-size: 10px;
            padding: 2px 7px;
            border-radius: 999px;
            background: rgba(255, 255, 255, 0.07);
            color: var(--text-muted);
            font-weight: 600;
        }

        .subject-body {
            display: none;
            padding: 6px 6px 6px 18px;
        }

        .subject-body.open { display: block; }

        .topic-card {
            background: rgba(13, 19, 36, 0.5);
            border: 1px solid rgba(255, 255, 255, 0.05);
            border-radius: var(--radius-sm);
            margin-bottom: 6px;
            overflow: hidden;
        }

        .topic-header {
            padding: 7px 10px;
            display: flex;
            align-items: center;
            gap: 8px;
            cursor: pointer;
            transition: var(--transition-smooth);
        }

        .topic-header:hover { background: rgba(25, 36, 68, 0.5); }

        .topic-title {
            font-size: 12px;
            font-weight: 600;
            color: var(--text-main);
            flex: 1;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .topic-body {
            display: none;
            padding: 4px 6px 6px 20px;
        }

        .topic-body.open { display: block; }

        /* Item Row (Lectures & Notes) */
        .item-row {
            display: flex;
            align-items: center;
            gap: 9px;
            padding: 6px 8px;
            border-radius: 4px;
            transition: var(--transition-smooth);
            font-size: 12px;
        }

        .item-row:hover { background: rgba(99, 102, 241, 0.1); }
        .item-row.disabled { opacity: 0.6; }

        .item-icon {
            width: 18px;
            text-align: center;
            font-size: 13px;
        }

        .icon-video { color: var(--accent-cyan); }
        .icon-pdf { color: var(--accent-rose); }

        .item-title {
            flex: 1;
            color: var(--text-main);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .badge-duration {
            font-size: 10px;
            font-family: 'JetBrains Mono', monospace;
            background: rgba(6, 182, 212, 0.12);
            border: 1px solid rgba(6, 182, 212, 0.25);
            color: #67e8f9;
            padding: 1px 6px;
            border-radius: 4px;
        }

        .badge-lib {
            font-size: 10px;
            font-weight: 700;
            background: rgba(16, 185, 129, 0.15);
            border: 1px solid rgba(16, 185, 129, 0.3);
            color: #34d399;
            padding: 1px 6px;
            border-radius: 4px;
            display: inline-flex;
            align-items: center;
            gap: 3px;
        }

        /* Checkbox Styling */
        input[type="checkbox"] {
            accent-color: var(--primary);
            width: 15px;
            height: 15px;
            cursor: pointer;
            border-radius: 4px;
        }

        /* Sticky Tree Bottom Bar */
        .tree-footer-bar {
            margin-top: 10px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: rgba(10, 15, 30, 0.85);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 8px 14px;
        }

        .selected-summary {
            font-size: 12px;
            color: var(--text-muted);
        }

        .selected-summary strong {
            color: var(--text-title);
            font-size: 14px;
        }

        /* RIGHT PANEL: Stats & Telemetry */
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 10px;
            margin-bottom: 14px;
            flex-shrink: 0;
        }

        .stat-card {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 11px 14px;
            display: flex;
            align-items: center;
            gap: 12px;
            transition: var(--transition-smooth);
            position: relative;
            overflow: hidden;
        }

        .stat-card:hover {
            border-color: var(--border-hover);
            transform: translateY(-1px);
        }

        .stat-icon-wrap {
            width: 38px;
            height: 38px;
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 16px;
            flex-shrink: 0;
        }

        .stat-icon-vid { background: rgba(6, 182, 212, 0.15); color: var(--accent-cyan); }
        .stat-icon-pdf { background: rgba(244, 63, 94, 0.15); color: var(--accent-rose); }
        .stat-icon-queue { background: rgba(99, 102, 241, 0.15); color: #818cf8; }
        .stat-icon-lib { background: rgba(16, 185, 129, 0.15); color: var(--accent-emerald); }

        .stat-details {
            display: flex;
            flex-direction: column;
        }

        .stat-value {
            font-size: 20px;
            font-weight: 800;
            color: var(--text-title);
            line-height: 1.1;
        }

        .stat-label {
            font-size: 10px;
            font-weight: 600;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.6px;
            margin-top: 2px;
        }

        /* Mission Control Card */
        .mission-control {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 14px;
            margin-bottom: 14px;
            flex-shrink: 0;
            box-shadow: 0 8px 24px -6px rgba(0, 0, 0, 0.4);
        }

        .mc-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 10px;
        }

        .mc-title {
            font-size: 11px;
            font-weight: 800;
            color: var(--primary);
            text-transform: uppercase;
            letter-spacing: 0.8px;
            display: flex;
            align-items: center;
            gap: 7px;
        }

        .mc-current-task {
            background: var(--bg-input);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-sm);
            padding: 8px 12px;
            display: flex;
            align-items: center;
            gap: 9px;
            margin-bottom: 12px;
        }

        .mc-task-name {
            font-size: 12px;
            font-weight: 600;
            color: #fff;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            flex: 1;
        }

        /* Shimmer Progress Bars */
        .prog-section {
            margin-bottom: 10px;
        }

        .prog-labels {
            display: flex;
            justify-content: space-between;
            font-size: 11px;
            margin-bottom: 5px;
            color: var(--text-muted);
        }

        .prog-labels strong {
            color: #fff;
            font-family: 'JetBrains Mono', monospace;
        }

        .prog-bar-wrap {
            height: 10px;
            background: rgba(10, 15, 30, 0.9);
            border: 1px solid var(--border-subtle);
            border-radius: 999px;
            overflow: hidden;
            box-shadow: inset 0 2px 4px rgba(0, 0, 0, 0.5);
        }

        .prog-bar-fill {
            height: 100%;
            width: 0%;
            border-radius: 999px;
            background: linear-gradient(90deg, #6366f1, #8b5cf6, #ec4899, #6366f1);
            background-size: 200% 100%;
            animation: shimmer 2.5s linear infinite;
            transition: width 0.35s cubic-bezier(0.4, 0, 0.2, 1);
            box-shadow: 0 0 12px rgba(99, 102, 241, 0.5);
        }

        .prog-bar-fill.overall {
            background: linear-gradient(90deg, #059669, #10b981, #06b6d4, #059669);
            background-size: 200% 100%;
            animation: shimmer 2.5s linear infinite;
            box-shadow: 0 0 12px rgba(16, 185, 129, 0.4);
        }

        @keyframes shimmer {
            0% { background-position: 100% 0; }
            100% { background-position: -100% 0; }
        }

        /* Telemetry Metrics Bar */
        .telemetry-row {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 8px;
            background: var(--bg-input);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-sm);
            padding: 8px 10px;
            margin-top: 10px;
        }

        .tel-item {
            display: flex;
            flex-direction: column;
            gap: 2px;
        }

        .tel-label {
            font-size: 9px;
            font-weight: 700;
            color: var(--text-dim);
            text-transform: uppercase;
            letter-spacing: 0.5px;
            display: flex;
            align-items: center;
            gap: 4px;
        }

        .tel-value {
            font-size: 11px;
            font-family: 'JetBrains Mono', monospace;
            font-weight: 600;
            color: var(--text-title);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .speed-pill {
            color: var(--accent-cyan) !important;
            text-shadow: 0 0 8px rgba(6, 182, 212, 0.4);
        }

        /* Action Buttons Row */
        .mc-controls-row {
            display: flex;
            gap: 8px;
            margin-top: 12px;
        }

        .mc-controls-row .btn {
            flex: 1;
            padding: 8px 10px;
            font-size: 11px;
        }

        /* Terminal Console */
        .terminal-panel {
            flex: 1;
            display: flex;
            flex-direction: column;
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            background: #04060c;
            overflow: hidden;
            min-height: 0;
            box-shadow: inset 0 2px 8px rgba(0, 0, 0, 0.6);
        }

        .terminal-titlebar {
            background: rgba(15, 23, 42, 0.95);
            border-bottom: 1px solid var(--border-subtle);
            padding: 7px 12px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            font-size: 11px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.7px;
            color: var(--text-muted);
        }

        .mac-dots {
            display: flex;
            gap: 6px;
        }

        .mac-dot {
            width: 10px;
            height: 10px;
            border-radius: 50%;
        }

        .mac-dot.red { background: #ef4444; }
        .mac-dot.yellow { background: #f59e0b; }
        .mac-dot.green { background: #10b981; }

        .terminal-actions {
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .term-btn {
            background: transparent;
            border: none;
            color: var(--text-muted);
            cursor: pointer;
            font-size: 11px;
            display: flex;
            align-items: center;
            gap: 4px;
            padding: 2px 6px;
            border-radius: 4px;
            transition: var(--transition-smooth);
        }

        .term-btn:hover {
            color: #fff;
            background: rgba(255, 255, 255, 0.08);
        }

        .terminal-body {
            flex: 1;
            padding: 10px 12px;
            overflow-y: auto;
            font-family: 'JetBrains Mono', 'Consolas', monospace;
            font-size: 11px;
            line-height: 1.6;
            color: #94a3b8;
            margin: 0;
            white-space: pre-wrap;
            word-break: break-all;
        }

        /* Syntax Highlight in Logs */
        .log-success { color: #34d399; font-weight: 600; }
        .log-error { color: #f87171; font-weight: 600; }
        .log-warn { color: #fbbf24; }
        .log-info { color: #38bdf8; }
        .log-cmd { color: #a78bfa; font-weight: 500; }

        /* Modal Overlay */
        .modal-overlay {
            position: fixed;
            inset: 0;
            background: rgba(4, 6, 12, 0.75);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            display: none;
            align-items: center;
            justify-content: center;
            z-index: 1000;
            opacity: 0;
            transition: opacity 0.25s ease;
        }

        .modal-overlay.active {
            display: flex;
            opacity: 1;
        }

        .modal-card {
            background: rgba(17, 24, 48, 0.95);
            border: 1px solid rgba(99, 102, 241, 0.3);
            border-radius: var(--radius-lg);
            width: 440px;
            padding: 24px;
            box-shadow: 0 25px 60px -15px rgba(0, 0, 0, 0.8), 0 0 30px rgba(99, 102, 241, 0.15);
            transform: scale(0.95);
            transition: transform 0.25s cubic-bezier(0.4, 0, 0.2, 1);
        }

        .modal-overlay.active .modal-card {
            transform: scale(1);
        }

        .modal-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding-bottom: 14px;
            border-bottom: 1px solid var(--border-subtle);
            margin-bottom: 18px;
        }

        .modal-title {
            font-size: 16px;
            font-weight: 700;
            color: var(--text-title);
            display: flex;
            align-items: center;
            gap: 9px;
        }

        .modal-close {
            background: transparent;
            border: none;
            color: var(--text-muted);
            cursor: pointer;
            font-size: 16px;
            padding: 4px;
            border-radius: 4px;
            transition: var(--transition-smooth);
        }

        .modal-close:hover { color: #fff; background: rgba(255, 255, 255, 0.08); }

        .modal-body {
            display: flex;
            flex-direction: column;
            gap: 14px;
        }

        .switch-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 8px 0;
        }

        .switch-label {
            font-size: 12px;
            color: var(--text-main);
        }

        .switch-sublabel {
            font-size: 10px;
            color: var(--text-muted);
        }

        /* Toast Container */
        .toast-container {
            position: fixed;
            bottom: 24px;
            right: 24px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            z-index: 2000;
            pointer-events: none;
        }

        .toast {
            background: rgba(15, 23, 42, 0.95);
            backdrop-filter: blur(12px);
            border: 1px solid var(--border-subtle);
            color: #fff;
            padding: 10px 16px;
            border-radius: 8px;
            font-size: 12px;
            font-weight: 500;
            display: flex;
            align-items: center;
            gap: 10px;
            box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.6);
            transform: translateX(120%);
            transition: transform 0.3s cubic-bezier(0.4, 0, 0.2, 1);
            pointer-events: auto;
        }

        .toast.show { transform: translateX(0); }
        .toast.toast-success { border-color: var(--accent-emerald); }
        .toast.toast-info { border-color: var(--primary); }
        .toast.toast-error { border-color: var(--accent-rose); }

        /* Modal Size Modifier */
        .modal-card.modal-lg {
            width: 620px;
            max-width: 95vw;
        }

        /* Export Modal Components */
        .export-options-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 12px;
            margin-bottom: 8px;
        }

        .export-preview-area {
            width: 100%;
            height: 180px;
            background: rgba(6, 9, 18, 0.95);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-sm);
            color: #38bdf8;
            font-family: 'JetBrains Mono', monospace;
            font-size: 11px;
            padding: 10px;
            resize: vertical;
            white-space: pre;
            overflow-x: auto;
            outline: none;
            line-height: 1.6;
        }

        .export-preview-area:focus {
            border-color: var(--accent-cyan);
            box-shadow: 0 0 10px rgba(6, 182, 212, 0.2);
        }

        .export-meta-bar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            font-size: 11px;
            color: var(--text-muted);
            margin-top: 5px;
            padding: 0 2px;
            flex-wrap: wrap;
            gap: 6px;
        }

        .btn-copy-item {
            background: transparent;
            border: 1px solid transparent;
            color: var(--text-dim);
            cursor: pointer;
            font-size: 11px;
            padding: 3px 6px;
            border-radius: 4px;
            margin-left: 3px;
            transition: var(--transition-smooth);
            display: inline-flex;
            align-items: center;
            gap: 4px;
        }

        .btn-copy-item:hover {
            color: var(--accent-cyan);
            background: rgba(6, 182, 212, 0.12);
            border-color: rgba(6, 182, 212, 0.3);
            transform: scale(1.08);
        }
    </style>
</head>
<body>

    <!-- Header Bar -->
    <header class="app-header">
        <div class="brand-logo">
            <div class="brand-icon">
                <i class="fa-solid fa-bolt"></i>
            </div>
            <div>
                <div class="brand-title">
                    PW Engine
                    <span class="badge-pro">PRO ULTRA</span>
                    <span class="badge-pro" style="background:rgba(6,182,212,0.15); border-color:var(--accent-cyan); color:var(--accent-cyan);"><i class="fa-solid fa-bolt"></i> 100X TURBO</span>
                </div>
            </div>
        </div>

        <div class="header-actions">
            <!-- Storage Meter Pill -->
            <div class="storage-pill" id="storageWidget" title="Available storage space">
                <i class="fa-solid fa-hard-drive" style="color:var(--accent-cyan);"></i>
                <span id="diskSpaceLbl">Checking disk...</span>
                <div class="storage-mini-bar">
                    <div class="storage-mini-fill" id="diskMiniFill" style="width: 50%;"></div>
                </div>
            </div>

            <!-- Engine Live Status -->
            <div class="status-pill">
                <div class="pulse-indicator" id="pulseDot"></div>
                <span id="engineStatusText">Engine Idle</span>
            </div>

            <!-- Settings Button -->
            <button class="btn btn-ghost" onclick="openSettingsModal()" title="Engine Settings">
                <i class="fa-solid fa-sliders"></i> Config
            </button>
        </div>
    </header>

    <!-- Main Workspace Grid -->
    <main class="main-container">

        <!-- LEFT PANEL: Manifest & Content Tree -->
        <section class="glass-panel" style="display: flex; flex-direction: column;">
            
            <!-- Mode Switcher Tabs -->
            <div style="display: flex; gap: 8px; margin-bottom: 14px; background: rgba(10, 15, 30, 0.7); padding: 5px; border-radius: 12px; border: 1px solid var(--border-subtle);">
                <button type="button" class="btn btn-ghost" id="tabBatchBtn" onclick="switchMode('batch')" style="flex: 1; padding: 8px 14px; font-size: 12px; font-weight: 700; border-radius: 8px; border: none; background: var(--primary-gradient); color: #fff; box-shadow: 0 2px 10px var(--primary-glow); transition: var(--transition-smooth);">
                    <i class="fa-solid fa-layer-group"></i> Batch Manifest (.json)
                </button>
                <button type="button" class="btn btn-ghost" id="tabDirectBtn" onclick="switchMode('direct')" style="flex: 1; padding: 8px 14px; font-size: 12px; font-weight: 600; border-radius: 8px; border: none; background: transparent; color: var(--text-muted); transition: var(--transition-smooth);">
                    <i class="fa-solid fa-link"></i> Direct Single Link
                </button>
            </div>

            <!-- BATCH MANIFEST MODE CONTAINER -->
            <div id="batchModeContainer" style="display: flex; flex-direction: column; flex: 1; min-height: 0;">
                <!-- Drag & Drop & Click to Browse Manifest Zone -->
                <div class="drop-zone" id="dropZone" onclick="openFilePicker()" title="Click to browse file or drag & drop JSON here">
                    <input type="file" id="jsonFileInput" accept=".json,application/json" style="display:none;" onchange="handleFileSelected(event)">
                    <div class="drop-zone-icon">
                        <i class="fa-solid fa-cloud-arrow-up"></i>
                    </div>
                    <div class="drop-zone-content" id="dropZoneText">
                        <h4>Drop Manifest JSON or Click to Browse</h4>
                        <p>Select .json file from File Manager or Drag & Drop here (Ctrl+V supported)</p>
                    </div>
                    <span class="drop-zone-badge">
                        <i class="fa-regular fa-folder-open"></i> Browse File
                    </span>
                </div>

                <!-- Path & Resolution Toolbar -->
                <div class="config-row">
                    <div class="form-group">
                        <label class="form-label"><i class="fa-regular fa-folder"></i> Save Destination</label>
                        <div class="input-group">
                            <input type="text" id="basePath" placeholder="Choose download directory..." readonly>
                            <button class="btn btn-ghost" onclick="selectFolder()" title="Browse Directory">
                                <i class="fa-regular fa-folder-open"></i>
                            </button>
                        </div>
                    </div>
                    <div class="form-group">
                        <label class="form-label"><i class="fa-solid fa-display"></i> Quality</label>
                        <select id="videoQuality" onchange="saveSettings()">
                            <option value="720">720p HD</option>
                            <option value="480">480p SD</option>
                            <option value="360">360p Low</option>
                            <option value="240">240p Lowest</option>
                        </select>
                    </div>
                </div>

                <!-- Search & Filters Toolbar -->
                <div class="tree-toolbar">
                    <div class="search-box-wrap">
                        <i class="fa-solid fa-magnifying-glass"></i>
                        <input type="text" id="treeSearch" placeholder="Search lectures, topics, notes..." oninput="handleSearch(this.value)">
                        <i class="fa-solid fa-xmark search-clear" id="searchClearBtn" onclick="clearSearch()"></i>
                    </div>
                    <div class="filter-chips-row">
                        <div class="filter-chips">
                            <span class="chip active" data-filter="all" onclick="setFilter('all', this)">All</span>
                            <span class="chip" data-filter="video" onclick="setFilter('video', this)"><i class="fa-solid fa-play" style="font-size:9px;"></i> Videos</span>
                            <span class="chip" data-filter="note" onclick="setFilter('note', this)"><i class="fa-solid fa-file-pdf" style="font-size:9px;"></i> PDFs</span>
                            <span class="chip" data-filter="pending" onclick="setFilter('pending', this)">Pending</span>
                            <span class="chip" data-filter="library" onclick="setFilter('library', this)">In Lib</span>
                        </div>
                        <div class="batch-quick-actions">
                            <button class="btn btn-ghost btn-mini" onclick="selectAllVisible(true)" title="Select all visible">Select All</button>
                            <button class="btn btn-ghost btn-mini" onclick="selectAllVisible(false)" title="Clear all selections">Clear</button>
                            <button class="btn btn-ghost btn-mini" onclick="openExportModal()" title="Export .txt for Telegram Bot" style="color:#38bdf8; border-color:rgba(56,189,248,0.5); background:rgba(0,136,204,0.18); font-weight:700;"><i class="fa-brands fa-telegram"></i> TXT Export</button>
                            <button class="btn btn-ghost btn-mini" onclick="toggleTreeExpand(true)" title="Expand all folders"><i class="fa-solid fa-angles-down"></i></button>
                            <button class="btn btn-ghost btn-mini" onclick="toggleTreeExpand(false)" title="Collapse all folders"><i class="fa-solid fa-angles-up"></i></button>
                        </div>
                    </div>
                </div>

                <!-- Interactive Accordion Tree -->
                <div class="tree-container" id="treeContainer">
                    <div class="tree-empty" id="treeEmptyState">
                        <i class="fa-solid fa-folder-tree"></i>
                        <div>
                            <strong style="color:var(--text-title); display:block; margin-bottom:4px;">No Batch Loaded</strong>
                            Drop your PWThor manifest JSON file above to explore lectures & notes
                        </div>
                    </div>
                </div>

                <!-- Sticky Bottom Summary & Start -->
                <div class="tree-footer-bar">
                    <div class="selected-summary">
                        Queued: <strong id="queueCount">0 items</strong>
                    </div>
                    <div style="display:flex; gap:8px; align-items:center;">
                        <button class="btn" onclick="openExportModal()" title="Export .txt for Telegram Bot" style="background: linear-gradient(135deg, #0088cc, #0284c7); color: #fff; box-shadow: 0 4px 14px rgba(0, 136, 204, 0.45); border: 1px solid rgba(56, 189, 248, 0.5); font-weight: 700;">
                            <i class="fa-brands fa-telegram" style="font-size:14px;"></i> Export .txt (Telegram)
                        </button>
                        <button class="btn btn-primary" id="startBtn" onclick="startDownload()">
                            <i class="fa-solid fa-play"></i> Run Engine
                        </button>
                    </div>
                </div>
            </div>

            <!-- DIRECT SINGLE LINK DOWNLOADER CONTAINER -->
            <div id="directModeContainer" style="display: none; flex-direction: column; gap: 14px; flex: 1; min-height: 0; overflow-y: auto; padding-right: 2px;">
                
                <!-- URL Input Card -->
                <div style="background: var(--bg-card); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px;">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                        <label class="form-label" style="font-weight: 700; color: var(--accent-cyan); display: flex; align-items: center; gap: 8px; margin: 0;">
                            <i class="fa-solid fa-link"></i> Direct Stream / Video URL (.m3u8 / .mpd)
                        </label>
                        <button type="button" class="btn btn-ghost btn-mini" onclick="pasteDirectUrl()" title="Paste from clipboard">
                            <i class="fa-regular fa-paste"></i> Paste
                        </button>
                    </div>
                    <textarea id="directUrl" rows="4" placeholder="Paste direct master.m3u8, CloudFront signed link, MPD, Muftukmall, or LiteStudys URL here...&#10;e.g. https://proxy.studywithshahid.site/?url=https://d1d34p8vz63oiq.cloudfront.net/.../master.m3u8?...&#10;or   https://physicswallah.litestudys.site/api/pw-proxy/.../master.m3u8" oninput="autoDetectDirectHeaders(this.value)" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px 12px; color: var(--text-main); font-family: 'JetBrains Mono', monospace; font-size: 11px; resize: vertical; line-height: 1.4; outline: none;"></textarea>
                    <div style="font-size: 11px; color: var(--text-dim); margin-top: 6px;">
                        Supports AWS CloudFront signed M3U8, DASH MPD, <strong>proxy.studywithshahid.site</strong> (Muftukmall), and <strong>physicswallah.litestudys.site</strong> links (auto-resolved).
                    </div>
                </div>

                <!-- Title & Filename -->
                <div style="background: var(--bg-card); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px;">
                    <label class="form-label" style="font-weight: 700; margin-bottom: 8px; display: flex; align-items: center; gap: 8px;">
                        <i class="fa-solid fa-file-pen"></i> Video Title / Filename (Optional)
                    </label>
                    <input type="text" id="directTitle" placeholder="e.g. Computer_Science_Lecture_01 (Leave empty to auto-detect)" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 9px 12px; color: var(--text-main); font-size: 12px; outline: none;">
                </div>

                <!-- Quality, Format & Destination -->
                <div style="background: var(--bg-card); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px; display: flex; flex-direction: column; gap: 12px;">
                    
                    <div class="config-row" style="margin: 0;">
                        <!-- Resolution / Quality Choice -->
                        <div class="form-group" style="flex: 1;">
                            <label class="form-label" style="font-weight: 700;"><i class="fa-solid fa-display"></i> Quality</label>
                            <select id="directQuality" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 8px 10px; color: var(--text-main);">
                                <option value="best">Best Available (Auto Max)</option>
                                <option value="1080">1080p Full HD</option>
                                <option value="720" selected>720p HD</option>
                                <option value="480">480p SD</option>
                                <option value="360">360p Low</option>
                                <option value="240">240p Lowest</option>
                            </select>
                        </div>
                        
                        <!-- Output Format -->
                        <div class="form-group" style="flex: 1;">
                            <label class="form-label" style="font-weight: 700;"><i class="fa-solid fa-file-video"></i> Format</label>
                            <select id="directFormat" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 8px 10px; color: var(--text-main);">
                                <option value="mp4" selected>MP4</option>
                                <option value="mkv">MKV</option>
                            </select>
                        </div>

                        <!-- Headers Mode -->
                        <div class="form-group" style="flex: 1.2;">
                            <label class="form-label" style="font-weight: 700;"><i class="fa-solid fa-shield-halved"></i> Headers</label>
                            <select id="directHeaderMode" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 8px 10px; color: var(--text-main);">
                                <option value="clean" selected>Clean (CloudFront/CDN)</option>
                                <option value="muftukmall">Muftukmall (Mobile UA)</option>
                                <option value="litestudys">LiteStudys (physicswallah.litestudys.site)</option>
                            </select>
                        </div>
                    </div>

                    <!-- Destination Directory -->
                    <div class="form-group" style="margin: 0;">
                        <label class="form-label" style="font-weight: 700;"><i class="fa-regular fa-folder"></i> Save Destination</label>
                        <div class="input-group">
                            <input type="text" id="directBasePath" placeholder="Choose download directory..." readonly style="background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm) 0 0 var(--radius-sm); padding: 8px 12px; color: var(--text-main); font-size: 12px; flex: 1;">
                            <button class="btn btn-ghost" onclick="selectFolderDirect()" title="Browse Directory" style="border-radius: 0 var(--radius-sm) var(--radius-sm) 0;">
                                <i class="fa-regular fa-folder-open"></i> Browse
                            </button>
                        </div>
                    </div>

                    <!-- ClearKey DRM (Optional) -->
                    <div class="form-group" style="margin: 0;">
                        <label class="form-label" style="font-weight: 600; color: var(--text-muted); font-size: 11px;">
                            <i class="fa-solid fa-key"></i> ClearKey Decryption (Optional, e.g. kid:key)
                        </label>
                        <input type="text" id="directKey" placeholder="Leave empty for unencrypted HLS / signed CloudFront" style="width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 7px 10px; color: var(--text-main); font-family: 'JetBrains Mono', monospace; font-size: 11px; outline: none;">
                    </div>

                </div>

                <!-- Action Button -->
                <div style="margin-top: auto; padding-top: 10px;">
                    <button class="btn btn-primary" id="directDownloadBtn" onclick="startDirectDownload()" style="width: 100%; padding: 13px; font-size: 13px; font-weight: 800; border-radius: 10px; display: flex; align-items: center; justify-content: center; gap: 8px; box-shadow: 0 4px 18px var(--primary-glow);">
                        <i class="fa-solid fa-cloud-arrow-down"></i> Start Direct Download
                    </button>
                </div>

            </div>

        </section>

        <!-- RIGHT PANEL: Telemetry & Mission Control -->
        <section class="glass-panel">

            <!-- 4 Modern Stat Cards -->
            <div class="stats-grid">
                <div class="stat-card">
                    <div class="stat-icon-wrap stat-icon-vid">
                        <i class="fa-solid fa-video"></i>
                    </div>
                    <div class="stat-details">
                        <div class="stat-value" id="statVid">0</div>
                        <div class="stat-label">Videos</div>
                    </div>
                </div>
                <div class="stat-card">
                    <div class="stat-icon-wrap stat-icon-pdf">
                        <i class="fa-solid fa-file-lines"></i>
                    </div>
                    <div class="stat-details">
                        <div class="stat-value" id="statPdf">0</div>
                        <div class="stat-label">PDF Notes</div>
                    </div>
                </div>
                <div class="stat-card">
                    <div class="stat-icon-wrap stat-icon-queue">
                        <i class="fa-solid fa-list-check"></i>
                    </div>
                    <div class="stat-details">
                        <div class="stat-value" id="statTotal" style="color:#a5b4fc;">0</div>
                        <div class="stat-label">Total Queue</div>
                    </div>
                </div>
                <div class="stat-card">
                    <div class="stat-icon-wrap stat-icon-lib">
                        <i class="fa-solid fa-circle-check"></i>
                    </div>
                    <div class="stat-details">
                        <div class="stat-value" id="statLibrary" style="color:var(--accent-emerald);">0</div>
                        <div class="stat-label">In Library</div>
                    </div>
                </div>
            </div>

            <!-- Mission Control (Active Download Engine) -->
            <div class="mission-control">
                <div class="mc-header">
                    <div class="mc-title">
                        <i class="fa-solid fa-satellite-dish"></i> Mission Control
                    </div>
                    <div style="font-size: 11px; font-weight:700; color:var(--text-muted); font-family:'JetBrains Mono',monospace;" id="etaLbl">
                        ETA: 00:00:00
                    </div>
                </div>

                <!-- Active File Bar -->
                <div class="mc-current-task">
                    <i class="fa-solid fa-circle-notch fa-spin" style="color:var(--primary); font-size:13px;" id="activeFileSpinner"></i>
                    <span class="mc-task-name" id="currentFileLbl">Awaiting task assignment...</span>
                </div>

                <!-- File Progress Bar -->
                <div class="prog-section">
                    <div class="prog-labels">
                        <span>Current File Progress</span>
                        <strong id="filePercLbl">0%</strong>
                    </div>
                    <div class="prog-bar-wrap">
                        <div class="prog-bar-fill" id="fileBar"></div>
                    </div>
                </div>

                <!-- Overall Batch Progress Bar -->
                <div class="prog-section">
                    <div class="prog-labels">
                        <span>Overall Batch Queue</span>
                        <strong id="overallPercLbl">0%</strong>
                    </div>
                    <div class="prog-bar-wrap">
                        <div class="prog-bar-fill overall" id="overallBar"></div>
                    </div>
                </div>

                <!-- Telemetry Metrics Strip -->
                <div class="telemetry-row">
                    <div class="tel-item">
                        <span class="tel-label"><i class="fa-solid fa-gauge-high"></i> Speed</span>
                        <span class="tel-value speed-pill" id="speedLbl">0 KB/s</span>
                    </div>
                    <div class="tel-item">
                        <span class="tel-label"><i class="fa-regular fa-clock"></i> Elapsed</span>
                        <span class="tel-value" id="elapsedLbl">00:00:00</span>
                    </div>
                    <div class="tel-item">
                        <span class="tel-label"><i class="fa-solid fa-network-wired"></i> Threads</span>
                        <span class="tel-value" id="threadInfoLbl">16/File</span>
                    </div>
                    <div class="tel-item">
                        <span class="tel-label"><i class="fa-solid fa-film"></i> Format</span>
                        <span class="tel-value" id="formatInfoLbl">MP4</span>
                    </div>
                </div>

                <!-- Controls -->
                <div class="mc-controls-row">
                    <button class="btn btn-ghost" id="pauseBtn" onclick="togglePause()">
                        <i class="fa-solid fa-pause"></i> Pause
                    </button>
                    <button class="btn btn-warning" onclick="skipCurrent()" title="Skip currently downloading item">
                        <i class="fa-solid fa-forward-step"></i> Skip
                    </button>
                    <button class="btn btn-danger" onclick="cancelAll()" title="Stop all pending downloads">
                        <i class="fa-solid fa-stop"></i> Abort
                    </button>
                </div>
            </div>

            <!-- Terminal / Telemetry Console -->
            <div class="terminal-panel">
                <div class="terminal-titlebar">
                    <div class="mac-dots">
                        <span class="mac-dot red"></span>
                        <span class="mac-dot yellow"></span>
                        <span class="mac-dot green"></span>
                    </div>
                    <span><i class="fa-solid fa-terminal" style="color:var(--primary); margin-right:4px;"></i> Telemetry Console</span>
                    <div class="terminal-actions">
                        <button class="term-btn" onclick="copyLogs()" title="Copy all logs">
                            <i class="fa-regular fa-copy" id="copyLogIcon"></i> Copy
                        </button>
                        <button class="term-btn" onclick="clearLogs()" title="Clear console view">
                            <i class="fa-solid fa-trash-can"></i> Clear
                        </button>
                    </div>
                </div>
                <pre class="terminal-body" id="termLog">System initialized. Awaiting manifest link...</pre>
            </div>

        </section>

    </main>

    <!-- Advanced Settings Modal -->
    <div class="modal-overlay" id="settingsModal">
        <div class="modal-card">
            <div class="modal-header">
                <div class="modal-title">
                    <i class="fa-solid fa-sliders" style="color:var(--primary);"></i> Engine Settings
                </div>
                <button class="modal-close" onclick="closeSettingsModal()"><i class="fa-solid fa-xmark"></i></button>
            </div>
            
            <div class="modal-body">
                <div class="form-group">
                    <label class="form-label">Parallel Segments Per Video (Threads) <span style="color:var(--accent-cyan); font-weight:bold;"><i class="fa-solid fa-bolt"></i> 100x Turbo</span></label>
                    <input type="number" id="advVideoThreads" value="64" min="1" max="128">
                    <div style="display:flex; gap:6px; margin-top:6px;">
                        <button type="button" class="btn btn-ghost btn-mini" onclick="setThreads(16)">16x</button>
                        <button type="button" class="btn btn-ghost btn-mini" onclick="setThreads(32)">32x</button>
                        <button type="button" class="btn btn-ghost btn-mini" onclick="setThreads(64)">64x Turbo</button>
                        <button type="button" class="btn btn-primary btn-mini" onclick="setThreads(128)">⚡ 128x Extreme (100x)</button>
                    </div>
                    <span style="font-size: 10px; color:var(--text-muted); margin-top:4px;">Downloads multiple video segments simultaneously to saturate network bandwidth.</span>
                </div>

                <div class="form-group">
                    <label class="form-label">Auto-Retry on Drop</label>
                    <input type="number" id="advRetries" value="5" min="1" max="20">
                </div>

                <div class="form-group">
                    <label class="form-label">Container Format</label>
                    <select id="advVideoFormat">
                        <option value="mp4">MP4 (Standard & Compatible)</option>
                        <option value="mkv">MKV (Lossless Stream)</option>
                        <option value="ts">TS (Raw Segments)</option>
                    </select>
                </div>

                <div class="form-group">
                    <label class="form-label">File Size Optimizer <span style="color:var(--accent-emerald); font-weight:bold;"><i class="fa-solid fa-compress"></i> Compact Mode</span></label>
                    <select id="advCompression">
                        <option value="none" selected>Standard (Accurate Selected Quality Stream)</option>
                        <option value="balanced">Balanced Compression (~40% Smaller, Crystal Clear)</option>
                        <option value="compact">Extreme Compact (~60% Smaller, Best for Notes/Blackboard)</option>
                    </select>
                    <span style="font-size: 10px; color:var(--text-muted); margin-top:4px;">Downloads exact resolution and optionally compresses to prevent bloated file sizes.</span>
                </div>

                <div class="switch-row">
                    <div>
                        <div class="switch-label">Sound Effects</div>
                        <div class="switch-sublabel">Audio chimes on completion & actions</div>
                    </div>
                    <input type="checkbox" id="soundToggle" checked>
                </div>

                <div class="switch-row">
                    <div>
                        <div class="switch-label">Desktop Notifications</div>
                        <div class="switch-sublabel">Browser push alert when batch finishes</div>
                    </div>
                    <input type="checkbox" id="notifToggle" checked>
                </div>
            </div>

            <div style="display:flex; justify-content:flex-end; gap:10px; margin-top: 20px;">
                <button class="btn btn-ghost" onclick="closeSettingsModal()">Cancel</button>
                <button class="btn btn-primary" onclick="saveSettings(); closeSettingsModal(); showToast('Settings applied', 'success');">Apply & Save</button>
            </div>
        </div>
    </div>

    <!-- Telegram Bot .txt Exporter Modal -->
    <div class="modal-overlay" id="exportTxtModal">
        <div class="modal-card modal-lg">
            <div class="modal-header">
                <div class="modal-title">
                    <i class="fa-brands fa-telegram" style="color:#0088cc; font-size:18px;"></i>
                    <span>Telegram Bot TXT Exporter</span>
                    <span class="badge-pro" style="background:rgba(0,136,204,0.15); border-color:rgba(0,136,204,0.4); color:#38bdf8; font-size:10px;">BOT READY</span>
                </div>
                <button class="modal-close" onclick="closeExportModal()"><i class="fa-solid fa-xmark"></i></button>
            </div>

            <div class="modal-body">
                <!-- Filters and Scopes -->
                <div class="export-options-grid">
                    <div class="form-group">
                        <label class="form-label"><i class="fa-solid fa-filter"></i> Export Scope</label>
                        <select id="exportScope" onchange="updateExportPreview()">
                            <option value="selected" selected>Queued / Selected Items Only</option>
                            <option value="all">Entire Batch (All Lectures & Notes)</option>
                        </select>
                    </div>
                    <div class="form-group">
                        <label class="form-label"><i class="fa-solid fa-layer-group"></i> Content Type</label>
                        <select id="exportType" onchange="updateExportPreview()">
                            <option value="both" selected>Both (Lectures + PDFs)</option>
                            <option value="video">Lectures Only (Videos / MPD)</option>
                            <option value="note">Notes Only (PDFs)</option>
                        </select>
                    </div>
                </div>

                <div class="export-options-grid">
                    <div class="form-group">
                        <label class="form-label"><i class="fa-solid fa-code"></i> Format Preset for Telegram</label>
                        <select id="exportFormat" onchange="updateExportPreview()">
                            <option value="colon" selected>Title:URL (Standard Telegram Bot)</option>
                            <option value="star">Title*URL (Master / Aria2 Bot)</option>
                            <option value="raw">URL Only (One link per line)</option>
                            <option value="dash">Title - URL (Readable list)</option>
                            <option value="numbered">1. Title: URL (Numbered list)</option>
                        </select>
                    </div>
                    <div class="form-group">
                        <label class="form-label"><i class="fa-solid fa-file-pdf"></i> PDF Link Resolver</label>
                        <select id="exportPdfMode" onchange="updateExportPreview()">
                            <option value="drago" selected>DragoAPI Direct Link (Bypass 403 / No Auth)</option>
                            <option value="direct">Direct PW CDN URL (Original static.pw.live)</option>
                        </select>
                    </div>
                </div>

                <!-- Live Preview Section -->
                <div class="form-group" style="margin-top:4px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
                        <label class="form-label" style="margin-bottom:0;"><i class="fa-regular fa-file-lines"></i> .txt File Preview</label>
                        <span style="font-size:10px; color:var(--accent-emerald);" id="exportItemCountBadge">0 items selected</span>
                    </div>
                    <textarea class="export-preview-area" id="exportPreviewArea" readonly placeholder="No links to export..."></textarea>
                    <div class="export-meta-bar">
                        <span id="exportLinesCount">Lines: 0</span>
                        <span id="exportCharsCount">Size: 0 bytes</span>
                        <span style="color:var(--accent-cyan);"><i class="fa-solid fa-circle-info"></i> Direct importable in Telegram Downloader bots</span>
                    </div>
                </div>
            </div>

            <div style="display:flex; justify-content:space-between; align-items:center; margin-top:16px;">
                <button class="btn btn-ghost" onclick="closeExportModal()">Close</button>
                <div style="display:flex; gap:8px;">
                    <button class="btn btn-ghost" onclick="copyExportTxt()" title="Copy all text to clipboard">
                        <i class="fa-regular fa-copy" id="exportCopyIcon"></i> Copy All
                    </button>
                    <button class="btn btn-success" onclick="downloadTxtFile()" title="Download .txt file for Telegram">
                        <i class="fa-solid fa-download"></i> Download .txt File
                    </button>
                </div>
            </div>
        </div>
    </div>

    <!-- Floating Toast Container -->
    <div class="toast-container" id="toastContainer"></div>

    <script>
        let parsedData = null;
        let pollInterval = null;
        let downloadedCache = [];
        let systemCheckInterval = null;
        let currentFilter = 'all';
        let searchQuery = '';
        let audioCtx = null;

        window.onload = () => {
            const fields = ['basePath', 'videoQuality', 'advVideoThreads', 'advVideoFormat', 'advRetries'];
            fields.forEach(f => {
                const val = localStorage.getItem(f);
                if (val && document.getElementById(f)) document.getElementById(f).value = val;
            });

            const soundPref = localStorage.getItem('soundToggle');
            if (soundPref !== null && document.getElementById('soundToggle')) {
                document.getElementById('soundToggle').checked = soundPref === 'true';
            }

            const savedBase = localStorage.getItem('basePath');
            if (savedBase && document.getElementById('directBasePath')) {
                document.getElementById('directBasePath').value = savedBase;
            }

            fetchSystemStats();
            systemCheckInterval = setInterval(fetchSystemStats, 5000);
            
            if ("Notification" in window && Notification.permission !== "granted" && Notification.permission !== "denied") {
                Notification.requestPermission();
            }

            updateFormatPill();
        };

        function updateFormatPill() {
            const fmt = document.getElementById('advVideoFormat')?.value || 'mp4';
            const fmtEl = document.getElementById('formatInfoLbl');
            if (fmtEl) fmtEl.innerText = fmt.toUpperCase();
        }

        function setThreads(num) {
            const el = document.getElementById('advVideoThreads');
            if (el) el.value = num;
            const threadLbl = document.getElementById('threadInfoLbl');
            if (threadLbl) threadLbl.innerText = `${num}/File`;
            saveSettings();
            showToast(`Speed Preset: ${num} Threads (Turbo) Active`, 'success');
        }

        // Web Audio Feedback (Makkhan Touch)
        function playChime(type = 'complete') {
            const soundEnabled = document.getElementById('soundToggle')?.checked;
            if (!soundEnabled) return;
            try {
                if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
                if (audioCtx.state === 'suspended') audioCtx.resume();
                
                const osc = audioCtx.createOscillator();
                const gain = audioCtx.createGain();
                osc.connect(gain);
                gain.connect(audioCtx.destination);
                
                if (type === 'complete') {
                    osc.frequency.setValueAtTime(523.25, audioCtx.currentTime); // C5
                    osc.frequency.exponentialRampToValueAtTime(659.25, audioCtx.currentTime + 0.15); // E5
                    osc.frequency.exponentialRampToValueAtTime(783.99, audioCtx.currentTime + 0.3); // G5
                    gain.gain.setValueAtTime(0.12, audioCtx.currentTime);
                    gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.5);
                    osc.start();
                    osc.stop(audioCtx.currentTime + 0.5);
                } else if (type === 'start') {
                    osc.frequency.setValueAtTime(440, audioCtx.currentTime);
                    osc.frequency.exponentialRampToValueAtTime(880, audioCtx.currentTime + 0.12);
                    gain.gain.setValueAtTime(0.08, audioCtx.currentTime);
                    gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.2);
                    osc.start();
                    osc.stop(audioCtx.currentTime + 0.2);
                }
            } catch (e) {}
        }

        // Floating Toast Alerts
        function showToast(message, type = 'info') {
            const container = document.getElementById('toastContainer');
            const toast = document.createElement('div');
            toast.className = `toast toast-${type}`;
            const icon = type === 'success' ? 'fa-circle-check' : (type === 'error' ? 'fa-triangle-exclamation' : 'fa-circle-info');
            toast.innerHTML = `<i class="fa-solid ${icon}"></i> <span>${message}</span>`;
            container.appendChild(toast);

            setTimeout(() => toast.classList.add('show'), 20);
            setTimeout(() => {
                toast.classList.remove('show');
                setTimeout(() => toast.remove(), 300);
            }, 3200);
        }

        function notifyUser(msg) {
            const notifEnabled = document.getElementById('notifToggle')?.checked;
            if (notifEnabled && "Notification" in window && Notification.permission === "granted") {
                new Notification("PWThor Pro Engine", {
                    body: msg,
                    icon: "https://cdn-icons-png.flaticon.com/512/2908/2908224.png"
                });
            }
        }

        async function fetchSystemStats() {
            try {
                const res = await fetch('/sys_stats');
                const data = await res.json();
                const freeGb = data.free_gb || 0;
                const totalGb = data.total_gb || 0;
                const percentUsed = data.percent_used || (totalGb ? Math.round(((totalGb - freeGb) / totalGb) * 100) : 0);

                const diskLbl = document.getElementById('diskSpaceLbl');
                const diskFill = document.getElementById('diskMiniFill');
                
                if (diskLbl) {
                    diskLbl.innerHTML = `Free: <strong style="color:${freeGb < 10 ? 'var(--accent-rose)' : '#fff'}">${freeGb} GB</strong>`;
                }
                if (diskFill) {
                    diskFill.style.width = Math.min(100, Math.max(0, percentUsed)) + '%';
                    diskFill.style.background = freeGb < 10 ? 'var(--accent-rose)' : (freeGb < 25 ? 'var(--accent-amber)' : 'var(--accent-emerald)');
                }
            } catch (e) {}
        }

        function openSettingsModal() {
            document.getElementById('settingsModal').classList.add('active');
        }

        function closeSettingsModal() {
            document.getElementById('settingsModal').classList.remove('active');
        }

        function saveSettings() {
            const fields = ['basePath', 'videoQuality', 'advVideoThreads', 'advVideoFormat', 'advRetries'];
            fields.forEach(f => {
                if (document.getElementById(f)) localStorage.setItem(f, document.getElementById(f).value);
            });
            const soundToggle = document.getElementById('soundToggle');
            if (soundToggle) localStorage.setItem('soundToggle', soundToggle.checked);

            updateFormatPill();
            const threadsVal = document.getElementById('advVideoThreads')?.value || 16;
            const threadLbl = document.getElementById('threadInfoLbl');
            if (threadLbl) threadLbl.innerText = `${threadsVal}/File`;

            loadStateAndRender();
        }

        async function selectFolder() {
            const res = await fetch('/select_folder');
            const data = await res.json();
            if (data.folder) {
                document.getElementById('basePath').value = data.folder;
                if (document.getElementById('directBasePath')) {
                    document.getElementById('directBasePath').value = data.folder;
                }
                saveSettings();
                fetchSystemStats();
                showToast(`Folder set: ${data.folder}`, 'success');
            }
        }

        async function selectFolderDirect() {
            const res = await fetch('/select_folder');
            const data = await res.json();
            if (data.folder) {
                if (document.getElementById('directBasePath')) {
                    document.getElementById('directBasePath').value = data.folder;
                }
                document.getElementById('basePath').value = data.folder;
                saveSettings();
                fetchSystemStats();
                showToast(`Folder set: ${data.folder}`, 'success');
            }
        }

        function openFilePicker() {
            const fileInput = document.getElementById('jsonFileInput');
            if (fileInput) fileInput.click();
        }

        function handleFileSelected(event) {
            const file = event.target.files && event.target.files[0];
            if (file) {
                const reader = new FileReader();
                reader.onload = (ev) => tryParse(ev.target.result);
                reader.readAsText(file);
                event.target.value = ''; // Reset so same file can be selected again if needed
            }
        }

        const dropZone = document.getElementById('dropZone');
        if (dropZone) {
            dropZone.addEventListener('dragover', (e) => {
                e.preventDefault();
                e.stopPropagation();
                dropZone.classList.add('dragover');
            });
            dropZone.addEventListener('dragleave', (e) => {
                e.preventDefault();
                e.stopPropagation();
                dropZone.classList.remove('dragover');
            });
            dropZone.addEventListener('drop', (e) => {
                e.preventDefault();
                e.stopPropagation();
                dropZone.classList.remove('dragover');
                if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                    const reader = new FileReader();
                    reader.onload = (ev) => tryParse(ev.target.result);
                    reader.readAsText(e.dataTransfer.files[0]);
                }
            });
        }

        // Global paste listener: user can paste JSON directly anywhere on screen
        window.addEventListener('paste', (e) => {
            const text = (e.clipboardData || window.clipboardData)?.getData('text');
            if (text && text.trim().startsWith('{') && (text.includes('batch') || text.includes('subjects'))) {
                tryParse(text);
                showToast('Manifest JSON pasted from clipboard', 'success');
            }
        });

        function tryParse(jsonText) {
            try {
                parsedData = JSON.parse(jsonText);
                const batchTitle = parsedData.batch?.name || 'PWThor Batch';
                const subCount = parsedData.subjects?.length || 0;
                let lecCount = 0;
                parsedData.subjects?.forEach(s => s.topics?.forEach(t => lecCount += (t.lectures?.length || 0)));

                document.getElementById('dropZoneText').innerHTML = `
                    <h4 style="color:var(--accent-emerald);"><i class="fa-solid fa-circle-check"></i> ${batchTitle}</h4>
                    <p style="color:#cbd5e1;">${subCount} Subjects &bull; ${lecCount} Lectures Linked &bull; Ready to queue</p>
                `;
                showToast(`Manifest loaded: ${batchTitle}`, 'success');
                loadStateAndRender();
            } catch (e) {
                document.getElementById('dropZoneText').innerHTML = `
                    <h4 style="color:var(--accent-rose);"><i class="fa-solid fa-triangle-exclamation"></i> Invalid JSON Structure</h4>
                    <p>Make sure you copied the entire PWThor batch manifest correctly.</p>
                `;
                showToast('Failed to parse JSON file', 'error');
            }
        }

        async function loadStateAndRender() {
            if (!parsedData) return;
            const basePath = document.getElementById('basePath').value;
            
            if (basePath) {
                const batchName = (parsedData.batch?.name || 'Custom_Batch').replace(/[^a-zA-Z0-9 \-_]/g, '').trim();
                try {
                    const res = await fetch('/check_state', {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({ basePath, batchName })
                    });
                    const data = await res.json();
                    downloadedCache = data.downloaded || [];
                } catch (e) { downloadedCache = []; }
            } else {
                downloadedCache = [];
            }
            renderTree();
            updateStats();
        }

        // Live Search & Filter Controls
        function handleSearch(val) {
            searchQuery = (val || '').toLowerCase().trim();
            const clearBtn = document.getElementById('searchClearBtn');
            if (clearBtn) clearBtn.style.display = searchQuery ? 'block' : 'none';
            applyFilterAndSearch();
        }

        function clearSearch() {
            document.getElementById('treeSearch').value = '';
            handleSearch('');
        }

        function setFilter(filterType, elem) {
            currentFilter = filterType;
            document.querySelectorAll('.filter-chips .chip').forEach(c => c.classList.remove('active'));
            elem.classList.add('active');
            applyFilterAndSearch();
        }

        function applyFilterAndSearch() {
            const subjects = document.querySelectorAll('.subject-card');
            subjects.forEach(sub => {
                let subHasMatch = false;
                const topics = sub.querySelectorAll('.topic-card');

                topics.forEach(top => {
                    let topHasMatch = false;
                    const items = top.querySelectorAll('.item-row');

                    items.forEach(item => {
                        const title = (item.dataset.title || '').toLowerCase();
                        const type = item.dataset.type;
                        const isLib = item.dataset.lib === 'true';

                        let matchesFilter = true;
                        if (currentFilter === 'video' && type !== 'video') matchesFilter = false;
                        if (currentFilter === 'note' && type !== 'note') matchesFilter = false;
                        if (currentFilter === 'pending' && isLib) matchesFilter = false;
                        if (currentFilter === 'library' && !isLib) matchesFilter = false;

                        const matchesSearch = !searchQuery || title.includes(searchQuery);

                        if (matchesFilter && matchesSearch) {
                            item.style.display = 'flex';
                            topHasMatch = true;
                            subHasMatch = true;
                        } else {
                            item.style.display = 'none';
                        }
                    });

                    if (topHasMatch) {
                        top.style.display = 'block';
                        if (searchQuery) {
                            top.querySelector('.topic-body')?.classList.add('open');
                            top.querySelector('.chevron')?.classList.add('open');
                        }
                    } else {
                        top.style.display = 'none';
                    }
                });

                if (subHasMatch) {
                    sub.style.display = 'block';
                    if (searchQuery) {
                        sub.querySelector('.subject-body')?.classList.add('open');
                        sub.querySelector('.chevron')?.classList.add('open');
                    }
                } else {
                    sub.style.display = 'none';
                }
            });
        }

        function toggleTreeExpand(open) {
            document.querySelectorAll('.subject-body').forEach(el => el.classList.toggle('open', open));
            document.querySelectorAll('.subject-header .chevron').forEach(el => el.classList.toggle('open', open));
            document.querySelectorAll('.topic-body').forEach(el => el.classList.toggle('open', open));
            document.querySelectorAll('.topic-header .chevron').forEach(el => el.classList.toggle('open', open));
        }

        function selectAllVisible(select) {
            document.querySelectorAll('.item-row').forEach(row => {
                if (row.style.display !== 'none') {
                    const cb = row.querySelector('.item-check:not([disabled])');
                    if (cb) cb.checked = select;
                }
            });
            // Update parent checkboxes
            document.querySelectorAll('.subject-card, .topic-card').forEach(node => {
                const visibleChilds = node.querySelectorAll('.item-check:not([disabled])');
                const checkedChilds = node.querySelectorAll('.item-check:checked:not([disabled])');
                const nodeCb = node.querySelector('input[type="checkbox"]:not(.item-check)');
                if (nodeCb) nodeCb.checked = (visibleChilds.length > 0 && visibleChilds.length === checkedChilds.length);
            });
            updateStats();
        }

        function renderTree() {
            const container = document.getElementById('treeContainer');
            if (!parsedData || !parsedData.subjects) {
                container.innerHTML = `
                    <div class="tree-empty">
                        <i class="fa-solid fa-folder-tree"></i>
                        <div>
                            <strong style="color:var(--text-title); display:block; margin-bottom:4px;">No Batch Loaded</strong>
                            Drop your PWThor manifest JSON file above to explore lectures & notes
                        </div>
                    </div>`;
                return;
            }

            container.innerHTML = '';

            parsedData.subjects.forEach((subject, s_idx) => {
                const subCard = document.createElement('div');
                subCard.className = 'subject-card';

                let totalSubItems = 0;
                subject.topics?.forEach(t => {
                    totalSubItems += (t.lectures?.length || 0) + (t.notes?.length || 0);
                });

                const subHeader = document.createElement('div');
                subHeader.className = 'subject-header';
                subHeader.innerHTML = `
                    <i class="fa-solid fa-chevron-right chevron"></i>
                    <input type="checkbox" onchange="toggleSubjectChildren(this)">
                    <i class="fa-solid fa-folder" style="color:#818cf8; font-size:13px;"></i>
                    <span class="subject-title">${subject.subject}</span>
                    <span class="node-counter">${totalSubItems} items</span>
                `;

                const subBody = document.createElement('div');
                subBody.className = 'subject-body';

                subHeader.addEventListener('click', (e) => {
                    if (e.target.tagName === 'INPUT') return;
                    const isOpen = subBody.classList.toggle('open');
                    subHeader.querySelector('.chevron').classList.toggle('open', isOpen);
                });

                subject.topics?.forEach((topic, t_idx) => {
                    const topCard = document.createElement('div');
                    topCard.className = 'topic-card';

                    const totalTopItems = (topic.lectures?.length || 0) + (topic.notes?.length || 0);

                    const topHeader = document.createElement('div');
                    topHeader.className = 'topic-header';
                    topHeader.innerHTML = `
                        <i class="fa-solid fa-chevron-right chevron"></i>
                        <input type="checkbox" onchange="toggleTopicChildren(this)">
                        <i class="fa-regular fa-folder-open" style="color:var(--text-muted); font-size:12px;"></i>
                        <span class="topic-title">${topic.name}</span>
                        <span class="node-counter" style="font-size:9px;">${totalTopItems}</span>
                    `;

                    const topBody = document.createElement('div');
                    topBody.className = 'topic-body';

                    topHeader.addEventListener('click', (e) => {
                        if (e.target.tagName === 'INPUT') return;
                        const isOpen = topBody.classList.toggle('open');
                        topHeader.querySelector('.chevron').classList.toggle('open', isOpen);
                    });

                    // Lectures
                    topic.lectures?.forEach((lec, l_idx) => {
                        const isDownloaded = downloadedCache.includes(lec.videoId);
                        const row = document.createElement('div');
                        row.className = `item-row ${isDownloaded ? 'disabled' : ''}`;
                        row.dataset.title = lec.title;
                        row.dataset.type = 'video';
                        row.dataset.lib = isDownloaded ? 'true' : 'false';

                        const durationHtml = lec.duration ? `<span class="badge-duration"><i class="fa-regular fa-clock"></i> ${lec.duration}</span>` : '';
                        const libHtml = isDownloaded ? `<span class="badge-lib"><i class="fa-solid fa-check"></i> Library</span>` : '';
                        const copyBtnHtml = `<button class="btn-copy-item" onclick="event.stopPropagation(); copySingleItem('video', ${s_idx}, ${t_idx}, ${l_idx})" title="Copy link for Telegram bot (Title:URL)"><i class="fa-regular fa-copy"></i></button>`;

                        row.innerHTML = `
                            <input type="checkbox" class="item-check" onchange="updateStats()" 
                                   value='{"type":"video", "s_idx":${s_idx}, "t_idx":${t_idx}, "l_idx":${l_idx}, "id":"v_${lec.videoId}"}'
                                   ${isDownloaded ? 'disabled checked' : ''}>
                            <i class="fa-solid fa-circle-play item-icon icon-video"></i>
                            <span class="item-title" title="${lec.title}">${lec.title}</span>
                            ${durationHtml}
                            ${copyBtnHtml}
                            ${libHtml}
                        `;
                        topBody.appendChild(row);
                    });

                    // Notes
                    topic.notes?.forEach((note, n_idx) => {
                        const isDownloaded = downloadedCache.includes(note.url);
                        const row = document.createElement('div');
                        row.className = `item-row ${isDownloaded ? 'disabled' : ''}`;
                        row.dataset.title = note.name;
                        row.dataset.type = 'note';
                        row.dataset.lib = isDownloaded ? 'true' : 'false';

                        const libHtml = isDownloaded ? `<span class="badge-lib"><i class="fa-solid fa-check"></i> Library</span>` : '';
                        const proxyPdfLink = note.url ? `https://dragoapi.vercel.app/pdf/${encodeURI(note.url)}` : '#';
                        const copyBtnHtml = `<button class="btn-copy-item" onclick="event.stopPropagation(); copySingleItem('note', ${s_idx}, ${t_idx}, ${n_idx})" title="Copy PDF link for Telegram bot"><i class="fa-regular fa-copy"></i></button>`;

                        row.innerHTML = `
                            <input type="checkbox" class="item-check" onchange="updateStats()" 
                                   value='{"type":"note", "s_idx":${s_idx}, "t_idx":${t_idx}, "n_idx":${n_idx}, "id":"n_${n_idx}"}'
                                   ${isDownloaded ? 'disabled checked' : ''}>
                            <i class="fa-solid fa-file-pdf item-icon icon-pdf"></i>
                            <span class="item-title" title="${note.name}">${note.name}</span>
                            <a href="${proxyPdfLink}" target="_blank" rel="noreferrer" title="Open via DragoAPI" style="color:var(--text-muted); font-size:12px; margin-left:auto; margin-right:4px; text-decoration:none; padding:2px 6px; border-radius:4px; background:rgba(255,255,255,0.03);" onclick="event.stopPropagation();"><i class="fa-solid fa-arrow-up-right-from-square"></i></a>
                            <span class="badge-duration" style="color:#f472b6; background:rgba(244,63,94,0.1); border-color:rgba(244,63,94,0.2);">PDF</span>
                            ${copyBtnHtml}
                            ${libHtml}
                        `;
                        topBody.appendChild(row);
                    });

                    topCard.appendChild(topHeader);
                    topCard.appendChild(topBody);
                    subBody.appendChild(topCard);
                });

                subCard.appendChild(subHeader);
                subCard.appendChild(subBody);
                container.appendChild(subCard);
            });

            // By default expand first subject
            const firstSub = container.querySelector('.subject-card');
            if (firstSub) {
                firstSub.querySelector('.subject-body')?.classList.add('open');
                firstSub.querySelector('.subject-header .chevron')?.classList.add('open');
                const firstTop = firstSub.querySelector('.topic-card');
                if (firstTop) {
                    firstTop.querySelector('.topic-body')?.classList.add('open');
                    firstTop.querySelector('.topic-header .chevron')?.classList.add('open');
                }
            }

            applyFilterAndSearch();
        }

        function toggleSubjectChildren(source) {
            const card = source.closest('.subject-card');
            card.querySelectorAll('input[type="checkbox"]:not([disabled])').forEach(cb => cb.checked = source.checked);
            updateStats();
        }

        function toggleTopicChildren(source) {
            const card = source.closest('.topic-card');
            card.querySelectorAll('input[type="checkbox"]:not([disabled])').forEach(cb => cb.checked = source.checked);
            updateStats();
        }

        function updateStats() {
            let vid = 0, pdf = 0, lib = 0;
            document.querySelectorAll('.item-check').forEach(cb => {
                const data = JSON.parse(cb.value);
                if (cb.disabled) {
                    lib++;
                } else if (cb.checked) {
                    if (data.type === 'video') vid++;
                    if (data.type === 'note') pdf++;
                }
            });
            const total = vid + pdf;
            document.getElementById('statVid').innerText = vid;
            document.getElementById('statPdf').innerText = pdf;
            document.getElementById('statTotal').innerText = total;
            document.getElementById('statLibrary').innerText = lib;
            document.getElementById('queueCount').innerText = `${total} items`;
        }

        function copyLogs() {
            const term = document.getElementById('termLog');
            navigator.clipboard.writeText(term.innerText).then(() => {
                showToast('Console logs copied to clipboard', 'success');
                const icon = document.getElementById('copyLogIcon');
                if (icon) {
                    icon.className = 'fa-solid fa-check';
                    setTimeout(() => icon.className = 'fa-regular fa-copy', 1500);
                }
            });
        }

        function clearLogs() {
            document.getElementById('termLog').innerHTML = '<span style="color:var(--text-dim)">Console buffer cleared.</span>';
            showToast('Console cleared', 'info');
        }

        function startDownload() {
            if (!parsedData) return showToast('Please drop or paste manifest JSON first', 'error');
            const basePath = document.getElementById('basePath').value;
            if (!basePath) return showToast('Please select a base save directory', 'error');

            const selectedItems = Array.from(document.querySelectorAll('.item-check:checked:not([disabled])'))
                                       .map(cb => JSON.parse(cb.value));
            
            if (selectedItems.length === 0) return showToast('No pending items selected for download', 'error');

            const config = {
                items: selectedItems,
                basePath: basePath,
                quality: document.getElementById('videoQuality').value,
                threadsPerVideo: parseInt(document.getElementById('advVideoThreads').value) || 16,
                format: document.getElementById('advVideoFormat').value,
                compression: document.getElementById('advCompression') ? document.getElementById('advCompression').value : 'none',
                retries: document.getElementById('advRetries').value || '5',
                data: parsedData,
                batchId: parsedData.batch.id
            };

            playChime('start');

            fetch('/download', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(config)
            }).then(r => r.json()).then(data => {
                if (data.status === 'started') {
                    document.getElementById('startBtn').disabled = true;
                    document.getElementById('pulseDot').className = "pulse-indicator active";
                    document.getElementById('engineStatusText').innerText = "Engine Running";
                    document.getElementById('threadInfoLbl').innerText = `${config.threadsPerVideo}/File`;
                    showToast(`Starting batch: ${selectedItems.length} items queued`, 'success');
                    if (!pollInterval) pollInterval = setInterval(fetchStatus, 300);
                } else {
                    showToast('Engine already running', 'error');
                }
            }).catch(e => {
                showToast(`Failed to dispatch: ${e}`, 'error');
            });
        }

        function switchMode(mode) {
            const batchBtn = document.getElementById('tabBatchBtn');
            const directBtn = document.getElementById('tabDirectBtn');
            const batchCont = document.getElementById('batchModeContainer');
            const directCont = document.getElementById('directModeContainer');

            if (mode === 'direct') {
                batchCont.style.display = 'none';
                directCont.style.display = 'flex';
                directBtn.style.background = 'var(--primary-gradient)';
                directBtn.style.color = '#fff';
                directBtn.style.boxShadow = '0 2px 10px var(--primary-glow)';
                batchBtn.style.background = 'transparent';
                batchBtn.style.color = 'var(--text-muted)';
                batchBtn.style.boxShadow = 'none';

                const bp = document.getElementById('basePath').value;
                if (bp && !document.getElementById('directBasePath').value) {
                    document.getElementById('directBasePath').value = bp;
                }
            } else {
                directCont.style.display = 'none';
                batchCont.style.display = 'flex';
                batchBtn.style.background = 'var(--primary-gradient)';
                batchBtn.style.color = '#fff';
                batchBtn.style.boxShadow = '0 2px 10px var(--primary-glow)';
                directBtn.style.background = 'transparent';
                directBtn.style.color = 'var(--text-muted)';
                directBtn.style.boxShadow = 'none';
            }
        }

        function autoDetectDirectHeaders(rawUrl) {
            const url = (rawUrl || '').toLowerCase();
            const hm = document.getElementById('directHeaderMode');
            if (!hm) return;
            if (url.includes('litestudys.site')) {
                hm.value = 'litestudys';
            } else if (url.includes('muftukmall.in')) {
                hm.value = 'muftukmall';
            }
        }

        async function pasteDirectUrl() {
            try {
                const text = await navigator.clipboard.readText();
                if (text) {
                    const trimmed = text.trim();
                    document.getElementById('directUrl').value = trimmed;
                    autoDetectDirectHeaders(trimmed);
                    showToast('Pasted URL from clipboard', 'info');
                }
            } catch (err) {
                showToast('Clipboard access denied, please paste with Ctrl+V', 'warn');
            }
        }

        function startDirectDownload() {
            const url = document.getElementById('directUrl').value.trim();
            if (!url) return showToast('Please enter or paste a video URL', 'error');
            const basePath = document.getElementById('directBasePath').value || document.getElementById('basePath').value;
            if (!basePath) return showToast('Please select a save destination directory', 'error');

            autoDetectDirectHeaders(url);
            if (url.toLowerCase().includes('litestudys.site')) {
                showToast('LiteStudys link detected: applying physicswallah.litestudys.site headers...', 'info');
            } else if (url.includes('proxy.studywithshahid.site') || url.includes('?url=http')) {
                showToast('Proxy link detected: auto-resolving stream...', 'info');
            }

            const payload = {
                url: url,
                title: document.getElementById('directTitle').value.trim(),
                quality: document.getElementById('directQuality').value,
                format: document.getElementById('directFormat').value,
                headerMode: document.getElementById('directHeaderMode') ? document.getElementById('directHeaderMode').value : 'clean',
                basePath: basePath,
                key: document.getElementById('directKey').value.trim(),
                threads: parseInt(document.getElementById('advVideoThreads')?.value) || 16,
                retries: parseInt(document.getElementById('advRetries')?.value) || 10
            };

            playChime('start');

            fetch('/download_single', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            }).then(r => r.json()).then(data => {
                if (data.status === 'started') {
                    if (document.getElementById('directDownloadBtn')) document.getElementById('directDownloadBtn').disabled = true;
                    if (document.getElementById('startBtn')) document.getElementById('startBtn').disabled = true;
                    document.getElementById('pulseDot').className = "pulse-indicator active";
                    document.getElementById('engineStatusText').innerText = "Engine Running (Direct)";
                    document.getElementById('threadInfoLbl').innerText = `${payload.threads}/File`;
                    showToast(`Starting direct download (${payload.quality}p)...`, 'success');
                    if (!pollInterval) pollInterval = setInterval(fetchStatus, 300);
                } else {
                    showToast(data.message || 'Engine already running', 'error');
                }
            }).catch(e => {
                showToast(`Failed to dispatch direct download: ${e}`, 'error');
            });
        }

        async function togglePause() {
            const res = await fetch('/pause', { method: 'POST' });
            const data = await res.json();
            const btn = document.getElementById('pauseBtn');
            const pulse = document.getElementById('pulseDot');
            const statusText = document.getElementById('engineStatusText');

            if (data.is_paused) {
                btn.innerHTML = '<i class="fa-solid fa-play"></i> Resume';
                btn.className = "btn btn-warning";
                pulse.className = "pulse-indicator paused";
                statusText.innerText = "Engine Paused";
                showToast('Engine paused', 'info');
            } else {
                btn.innerHTML = '<i class="fa-solid fa-pause"></i> Pause';
                btn.className = "btn btn-ghost";
                pulse.className = "pulse-indicator active";
                statusText.innerText = "Engine Running";
                showToast('Engine resumed', 'info');
            }
        }

        async function skipCurrent() {
            await fetch('/skip', { method: 'POST' });
            showToast('Skipping active file...', 'info');
        }

        async function cancelAll() {
            await fetch('/cancel', { method: 'POST' });
            showToast('Aborting engine...', 'error');
        }

        function formatLogText(text) {
            if (text.includes("[SUCCESS]")) return `<span class="log-success">${escapeHtml(text)}</span>`;
            if (text.includes("[ERROR]") || text.includes("[FATAL")) return `<span class="log-error">${escapeHtml(text)}</span>`;
            if (text.includes("[SKIP]")) return `<span class="log-warn">${escapeHtml(text)}</span>`;
            if (text.includes("[RESOLVER]")) return `<span style="color:#c084fc; font-weight:600;"><i class="fa-solid fa-bolt"></i> ${escapeHtml(text)}</span>`;
            if (text.includes("[FOLDER]")) return `<span style="color:var(--accent-cyan); font-weight:600;"><i class="fa-solid fa-folder-tree"></i> ${escapeHtml(text)}</span>`;
            if (text.includes("[AUDIO]")) return `<span style="color:var(--accent-amber); font-weight:600;"><i class="fa-solid fa-volume-high"></i> ${escapeHtml(text)}</span>`;
            if (text.includes("[DRM]")) return `<span style="color:#38bdf8; font-weight:600;"><i class="fa-solid fa-key"></i> ${escapeHtml(text)}</span>`;
            if (text.includes("[OPTIMIZER]")) return `<span style="color:var(--accent-emerald); font-weight:600;"><i class="fa-solid fa-compress"></i> ${escapeHtml(text)}</span>`;
            if (text.includes("--->") || text.includes("[COMMAND")) return `<span class="log-cmd">${escapeHtml(text)}</span>`;
            if (text.includes("Engine Started") || text.includes("Dispatching")) return `<span class="log-info">${escapeHtml(text)}</span>`;
            return escapeHtml(text);
        }

        function escapeHtml(str) {
            return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        }

        async function fetchStatus() {
            try {
                const res = await fetch('/status');
                const state = await res.json();

                const fileLbl = document.getElementById('currentFileLbl');
                const spinner = document.getElementById('activeFileSpinner');
                if (fileLbl) fileLbl.innerText = state.current_file || "Awaiting task assignment...";
                
                if (spinner) {
                    spinner.style.display = state.is_downloading && !state.is_paused ? 'inline-block' : 'none';
                }

                const filePerc = Math.min(100, Math.max(0, state.file_progress || 0));
                const overallPerc = Math.min(100, Math.max(0, state.overall_progress || 0));

                document.getElementById('filePercLbl').innerText = filePerc + "%";
                const fileBar = document.getElementById('fileBar');
                if (fileBar) {
                    const currentBarWidth = parseFloat(fileBar.style.width || '0');
                    if (filePerc < currentBarWidth && filePerc === 0) {
                        fileBar.style.transition = 'none';
                        fileBar.style.width = '0%';
                        setTimeout(() => { if (fileBar) fileBar.style.transition = ''; }, 50);
                    } else {
                        fileBar.style.width = filePerc + "%";
                    }
                }

                document.getElementById('overallPercLbl').innerText = overallPerc + "%";
                const overallBar = document.getElementById('overallBar');
                if (overallBar) {
                    overallBar.style.width = overallPerc + "%";
                }
                document.getElementById('elapsedLbl').innerText = state.elapsed;
                document.getElementById('etaLbl').innerText = "ETA: " + state.eta;
                document.getElementById('speedLbl').innerText = state.speed;

                // Log Box
                const logBox = document.getElementById('termLog');
                if (logBox && state.logs) {
                    const isAtBottom = logBox.scrollHeight - logBox.clientHeight <= logBox.scrollTop + 20;
                    logBox.innerHTML = state.logs.map(formatLogText).join('\\n');
                    if (isAtBottom) logBox.scrollTop = logBox.scrollHeight;
                }

                // Halted / Done handling
                const isEngineBusy = document.getElementById('startBtn').disabled || (document.getElementById('directDownloadBtn') && document.getElementById('directDownloadBtn').disabled);
                if (!state.is_downloading && isEngineBusy) {
                    document.getElementById('startBtn').disabled = false;
                    if (document.getElementById('directDownloadBtn')) document.getElementById('directDownloadBtn').disabled = false;
                    document.getElementById('pulseDot').className = "pulse-indicator";
                    document.getElementById('engineStatusText').innerText = "Engine Idle";
                    
                    const finishedMsg = state.cancel_requested ? "Download Aborted" : "Download Complete!";
                    if (fileLbl) fileLbl.innerText = finishedMsg;
                    
                    clearInterval(pollInterval);
                    pollInterval = null;
                    
                    playChime('complete');
                    notifyUser(finishedMsg);
                    showToast(finishedMsg, state.cancel_requested ? 'error' : 'success');
                    loadStateAndRender(); // Lock downloaded items in tree
                }
            } catch (e) {
                console.error("Telemetry fetch error: ", e);
            }
        }

        // --- Telegram Bot .txt Exporter Engine ---
        function openExportModal() {
            if (!parsedData || !parsedData.subjects) {
                return showToast('Please load a batch manifest first', 'error');
            }
            document.getElementById('exportTxtModal').classList.add('active');
            updateExportPreview();
        }

        function closeExportModal() {
            document.getElementById('exportTxtModal').classList.remove('active');
        }

        function getExportItems(scope, type) {
            if (!parsedData || !parsedData.subjects) return [];
            var items = [];

            if (scope === 'selected') {
                var checkedBoxes = Array.from(document.querySelectorAll('.item-check:checked:not([disabled])'));
                checkedBoxes.forEach(function(cb) {
                    try {
                        var info = JSON.parse(cb.value);
                        var sub = parsedData.subjects[info.s_idx];
                        var topic = sub && sub.topics ? sub.topics[info.t_idx] : null;
                        if (!topic) return;

                        if (info.type === 'video' && (type === 'both' || type === 'video')) {
                            var lec = topic.lectures ? topic.lectures[info.l_idx] : null;
                            if (lec && (lec.url || lec.videoId)) {
                                items.push({
                                    title: lec.title || 'Untitled Lecture',
                                    url: lec.url || ('https://pwthor.live/watch?videoId=' + lec.videoId),
                                    type: 'video',
                                    duration: lec.duration || ''
                                });
                            }
                        } else if (info.type === 'note' && (type === 'both' || type === 'note')) {
                            var note = topic.notes ? topic.notes[info.n_idx] : null;
                            if (note && note.url) {
                                items.push({
                                    title: note.name || 'Untitled Note',
                                    url: note.url,
                                    type: 'note'
                                });
                            }
                        }
                    } catch (e) {}
                });
            } else {
                // Entire batch
                parsedData.subjects.forEach(function(sub) {
                    if (!sub || !sub.topics) return;
                    sub.topics.forEach(function(topic) {
                        if (!topic) return;
                        if (type === 'both' || type === 'video') {
                            if (topic.lectures) {
                                topic.lectures.forEach(function(lec) {
                                    if (lec && (lec.url || lec.videoId)) {
                                        items.push({
                                            title: lec.title || 'Untitled Lecture',
                                            url: lec.url || ('https://pwthor.live/watch?videoId=' + lec.videoId),
                                            type: 'video',
                                            duration: lec.duration || ''
                                        });
                                    }
                                });
                            }
                        }
                        if (type === 'both' || type === 'note') {
                            if (topic.notes) {
                                topic.notes.forEach(function(note) {
                                    if (note && note.url) {
                                        items.push({
                                            title: note.name || 'Untitled Note',
                                            url: note.url,
                                            type: 'note'
                                        });
                                    }
                                });
                            }
                        }
                    });
                });
            }
            return items;
        }

        function generateTxtContent(items, format, pdfMode) {
            if (!items || items.length === 0) return '';
            var nl = String.fromCharCode(10);
            var cr = String.fromCharCode(13);
            return items.map(function(item, idx) {
                var url = item.url;
                if (item.type === 'note') {
                    if (pdfMode === 'drago') {
                        if (!url.startsWith('https://dragoapi.vercel.app/pdf/')) {
                            url = 'https://dragoapi.vercel.app/pdf/' + encodeURI(url);
                        }
                    }
                }
                var rawTitle = item.title || 'Item';
                var cleanTitle = rawTitle.split(nl).join(' ').split(cr).join(' ').trim();

                if (format === 'colon') return cleanTitle + ':' + url;
                if (format === 'star') return cleanTitle + '*' + url;
                if (format === 'raw') return url;
                if (format === 'dash') return cleanTitle + ' - ' + url;
                if (format === 'numbered') return (idx + 1) + '. ' + cleanTitle + ': ' + url;
                return cleanTitle + ':' + url;
            }).join(nl);
        }

        function updateExportPreview() {
            var scope = document.getElementById('exportScope').value;
            var type = document.getElementById('exportType').value;
            var format = document.getElementById('exportFormat').value;
            var pdfMode = document.getElementById('exportPdfMode').value;

            var items = getExportItems(scope, type);
            var content = generateTxtContent(items, format, pdfMode);

            var textarea = document.getElementById('exportPreviewArea');
            textarea.value = content;

            var badge = document.getElementById('exportItemCountBadge');
            if (badge) badge.innerText = items.length + ' items ready';

            var linesCount = document.getElementById('exportLinesCount');
            if (linesCount) linesCount.innerText = 'Lines: ' + items.length;

            var charsCount = document.getElementById('exportCharsCount');
            if (charsCount) {
                var bytes = new Blob([content]).size;
                charsCount.innerText = 'Size: ' + (bytes / 1024).toFixed(1) + ' KB (' + bytes + ' bytes)';
            }
        }

        function downloadTxtFile() {
            var textarea = document.getElementById('exportPreviewArea');
            var content = textarea.value;
            if (!content.trim()) {
                return showToast('No links available to export', 'error');
            }
            var rawName = (parsedData && parsedData.batch && parsedData.batch.name) ? parsedData.batch.name : 'PWThor_Batch';
            var batchName = rawName.replace(/[^a-zA-Z0-9_-]/g, '_');
            var type = document.getElementById('exportType').value;
            var typeSuffix = type === 'video' ? '_Lectures' : (type === 'note' ? '_PDFs' : '_Links');
            var filename = batchName + typeSuffix + '_Telegram.txt';

            var blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
            var url = URL.createObjectURL(blob);
            var a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);

            showToast('Downloaded .txt file: ' + filename, 'success');
        }

        function copyExportTxt() {
            var textarea = document.getElementById('exportPreviewArea');
            var content = textarea.value;
            if (!content.trim()) return showToast('No links to copy', 'error');

            navigator.clipboard.writeText(content).then(function() {
                showToast('All links copied to clipboard for Telegram bot!', 'success');
                var icon = document.getElementById('exportCopyIcon');
                if (icon) {
                    icon.className = 'fa-solid fa-check';
                    setTimeout(function() { icon.className = 'fa-regular fa-copy'; }, 1500);
                }
            }).catch(function() {
                textarea.select();
                document.execCommand('copy');
                showToast('Copied to clipboard!', 'success');
            });
        }

        function copySingleItem(type, s_idx, t_idx, item_idx) {
            if (!parsedData || !parsedData.subjects) return;
            var sub = parsedData.subjects[s_idx];
            var top = sub && sub.topics ? sub.topics[t_idx] : null;
            if (!top) return;

            var title = '';
            var url = '';
            if (type === 'video') {
                var lec = top.lectures ? top.lectures[item_idx] : null;
                if (!lec) return;
                title = (lec.title || 'Lecture').trim();
                url = lec.url || ('https://pwthor.live/watch?videoId=' + lec.videoId);
            } else {
                var note = top.notes ? top.notes[item_idx] : null;
                if (!note) return;
                title = (note.name || 'Note').trim();
                url = note.url || '';
                if (url && !url.startsWith('https://dragoapi.vercel.app/pdf/')) {
                    url = 'https://dragoapi.vercel.app/pdf/' + encodeURI(url);
                }
            }

            if (!url) return showToast('No URL available for this item', 'error');
            var textToCopy = title + ':' + url;
            navigator.clipboard.writeText(textToCopy).then(function() {
                showToast('Copied for Telegram: ' + title, 'success');
            }).catch(function() {
                showToast('Clipboard copy failed', 'error');
            });
        }
    </script>
</body>
</html>
"""

def log(msg):
    with state_lock:
        print(msg, flush=True)
        dl_state["logs"].append(msg)
        if len(dl_state["logs"]) > 250: dl_state["logs"].pop(0)

def format_time(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"

# --- OS Process Control ---
def suspend_process(pid):
    if not PSUTIL_AVAILABLE: return
    try:
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True): child.suspend()
        parent.suspend()
    except Exception: pass

def resume_process(pid):
    if not PSUTIL_AVAILABLE: return
    try:
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True): child.resume()
        parent.resume()
    except Exception: pass

def kill_process(pid):
    if not PSUTIL_AVAILABLE: return
    try:
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True): child.kill()
        parent.kill()
    except Exception: pass

# --- Endpoints ---
@app.route('/')
def index(): return render_template_string(HTML_TEMPLATE)

@app.route('/select_folder')
def select_folder():
    if not has_gui_display():
        return jsonify({"folder": default_ext_base_path, "headless": True})
    root = tk.Tk()
    root.attributes("-topmost", True)
    root.withdraw()
    folder_path = filedialog.askdirectory(title="Select Base Download Folder")
    root.destroy()
    return jsonify({"folder": os.path.normpath(folder_path) if folder_path else ""})

@app.route('/sys_stats')
def sys_stats():
    default_root = 'C:\\' if os.name == 'nt' else '/'
    base = request.args.get('path', default_root)
    if not os.path.exists(base):
        base = default_root
    try:
        total, used, free = shutil.disk_usage(base)
        return jsonify({
            "free_gb": round(free / (2**30), 1),
            "total_gb": round(total / (2**30), 1),
            "used_gb": round(used / (2**30), 1),
            "percent_used": round((used / total) * 100, 1)
        })
    except:
        return jsonify({"free_gb": 0.0, "total_gb": 0.0, "used_gb": 0.0, "percent_used": 0.0})

@app.route('/check_state', methods=['POST'])
def check_state():
    req = request.json
    state_file = os.path.join(req.get('basePath'), req.get('batchName'), "download_state.json")
    if os.path.exists(state_file):
        with open(state_file, 'r') as f: return jsonify({"downloaded": json.load(f)})
    return jsonify({"downloaded": []})

@app.route('/status')
def status():
    with state_lock: return jsonify(dl_state)

@app.route('/pause', methods=['POST'])
def pause_resume():
    with state_lock: dl_state["is_paused"] = not dl_state["is_paused"]
    if dl_state["current_pid"]:
        if dl_state["is_paused"]: suspend_process(dl_state["current_pid"])
        else: resume_process(dl_state["current_pid"])
    log(f"---> [{'ENGINE PAUSED' if dl_state['is_paused'] else 'ENGINE RESUMED'}]")
    return jsonify({"is_paused": dl_state["is_paused"]})

@app.route('/skip', methods=['POST'])
def skip_current():
    with state_lock:
        dl_state["skip_current"] = True
        if dl_state["current_pid"]: kill_process(dl_state["current_pid"])
    log("---> [COMMAND: SKIP CURRENT FILE]")
    return jsonify({"status": "skipped"})

@app.route('/cancel', methods=['POST'])
def cancel():
    with state_lock:
        dl_state["cancel_requested"] = True
        if dl_state["current_pid"]: kill_process(dl_state["current_pid"])
    log("---> [COMMAND: ABORT ENGINE]")
    return jsonify({"status": "cancelling"})

# --- Sequential File, Parallel Segment Engine ---
def orchestrator(payload):
    global dl_state
    with state_lock:
        dl_state.update({
            "is_downloading": True, "cancel_requested": False, "is_paused": False, 
            "skip_current": False, "elapsed": "00:00:00", "eta": "00:00:00", 
            "speed": "0 KB/s", "completed_items": 0, "logs": [], 
            "overall_progress": 0.0, "file_progress": 0.0, "current_pid": None
        })
    
    start_time = time.time()
    selected_items = payload['items']
    base_path = payload['basePath']
    quality = payload['quality']  # Strictly 240, 360, 480, or 720
    threads = str(payload['threadsPerVideo'])
    format_type = payload['format']
    compression_mode = payload.get('compression', 'none')
    retry_count = str(payload['retries'])
    full_data = payload['data']
    batch_id = payload['batchId']
    
    with state_lock: dl_state["total_selected"] = len(selected_items)

    batch_name = "".join(c for c in full_data['batch']['name'] if c.isalnum() or c in " -_").strip()
    batch_dir = os.path.join(base_path, batch_name)
    os.makedirs(batch_dir, exist_ok=True)
    state_file = os.path.join(batch_dir, "download_state.json")
    
    downloaded_state = []
    if os.path.exists(state_file):
        with open(state_file, 'r') as f: downloaded_state = json.load(f)

    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=25, pool_maxsize=100)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.cookies.set("auth_token", AUTH_TOKEN)
    session.headers.update({
        "accept": "*/*",
        "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
        "origin": "https://pw.muftukmall.in",
        "referer": "https://pw.muftukmall.in/",
        "sec-ch-ua": '"Not-A.Brand";v="99", "Android WebView";v="157", "Chromium";v="157"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": "Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36",
        "x-requested-with": "com.unixshells.devbrowser"
    })

    log("=========================================")
    log(f"100x Turbo Engine Active | {threads} Threads/File | Hardware Muxing")
    log("=========================================")

    ffmpeg_path = resolve_tool("ffmpeg")
    mp4decrypt_path = resolve_tool("mp4decrypt")
    nm3u8_path = resolve_tool("N_m3u8DL-RE")

    try:
        for item in selected_items:
            with state_lock:
                if dl_state["cancel_requested"]: break
                dl_state["skip_current"] = False 

            subject = full_data['subjects'][item['s_idx']]
            topic = subject['topics'][item['t_idx']]
            
            subj_clean = "".join(c for c in subject['subject'] if c.isalnum() or c in " -_").strip() or "General"
            top_clean = "".join(c for c in topic['name'] if c.isalnum() or c in " -_").strip()
            topic_dir = os.path.join(batch_dir, subj_clean, top_clean) if top_clean else os.path.join(batch_dir, subj_clean)

            # ---------------- VIDEO PROCESSING ----------------
            if item['type'] == 'video':
                save_dir = os.path.join(topic_dir, "Lectures")
                os.makedirs(save_dir, exist_ok=True)
                
                video_info = topic['lectures'][item['l_idx']]
                title = "".join(c for c in video_info['title'] if c.isalnum() or c in " -_").strip()
                
                with state_lock:
                    dl_state["current_file"] = f"🎥 {title}.{format_type}"
                    dl_state["file_progress"] = 0.0
                    dl_state["speed"] = "Connecting..."
                    dl_state["eta"] = "Calculating..."

                log(f"\n---> Orchestrating Video: {title}")
                log(f"[FOLDER] Saved in: {save_dir}")
                try:
                    session.get(f"https://pwthor.live/watch?batchId={batch_id}&SubjectId={subject['subjectId']}&ChildId={video_info['videoId']}&Type=penpencilvdo&VideoUrl=&isLocked=true")
                    api_resp = session.get("https://pwthor.live/api/get-video-url")
                    
                    if api_resp.status_code == 200 and api_resp.json().get('success'):
                        api_data = api_resp.json()
                        mpd_url = api_data['data']['url']
                        
                        # Resilient multi-format ClearKey parser (strings, dicts, lists)
                        parsed_keys = []
                        raw_keys = api_data['data'].get('clearKeys') or api_data['data'].get('keys') or api_data['data'].get('key') or []
                        if isinstance(raw_keys, str):
                            if ":" in raw_keys: parsed_keys.append(raw_keys.strip())
                        elif isinstance(raw_keys, dict):
                            for kid, kval in raw_keys.items():
                                parsed_keys.append(f"{str(kid).strip()}:{str(kval).strip()}")
                        elif isinstance(raw_keys, list):
                            for item_k in raw_keys:
                                if isinstance(item_k, str):
                                    if ":" in item_k: parsed_keys.append(item_k.strip())
                                elif isinstance(item_k, dict):
                                    kid = item_k.get('keyId') or item_k.get('kid') or item_k.get('kId') or item_k.get('id')
                                    kval = item_k.get('key') or item_k.get('k') or item_k.get('value')
                                    if kid and kval: parsed_keys.append(f"{str(kid).strip()}:{str(kval).strip()}")

                        # Audio keys check
                        audio_raw_keys = api_data['data'].get('audioKeys') or api_data['data'].get('audioClearKeys') or []
                        if isinstance(audio_raw_keys, list):
                            for ak in audio_raw_keys:
                                if isinstance(ak, str) and ":" in ak and ak.strip() not in parsed_keys:
                                    parsed_keys.append(ak.strip())
                                elif isinstance(ak, dict):
                                    ak_id = ak.get('keyId') or ak.get('kid')
                                    ak_val = ak.get('key') or ak.get('k')
                                    if ak_id and ak_val and f"{ak_id}:{ak_val}" not in parsed_keys:
                                        parsed_keys.append(f"{ak_id}:{ak_val}")

                        log(f"[AUDIO] Audio Track Selector: Single Best Stream (No Duplicate Tracks)")
                        if parsed_keys:
                            log(f"[DRM] Injected {len(parsed_keys)} ClearKey(s) for Audio & Video Decryption")
                        
                        is_litestudys = "litestudys.site" in (mpd_url or "").lower()
                        stream_origin = "https://physicswallah.litestudys.site" if is_litestudys else "https://pw.muftukmall.in"
                        stream_referer = "https://physicswallah.litestudys.site/" if is_litestudys else "https://pw.muftukmall.in/"

                        cmd = [
                            nm3u8_path, mpd_url,
                            "-H", "User-Agent: Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36",
                            "-H", f"Origin: {stream_origin}",
                            "-H", f"Referer: {stream_referer}",
                            "-H", 'sec-ch-ua: "Not-A.Brand";v="99", "Android WebView";v="157", "Chromium";v="157"',
                            "-H", "sec-ch-ua-mobile: ?1",
                            "-H", 'sec-ch-ua-platform: "Android"',
                            "-H", "x-requested-with: com.unixshells.devbrowser",
                            "--select-video", f"res=.*{quality}.*:for=best",
                            "--select-audio", "for=best",
                            "-M", f"format={format_type}", 
                            "--thread-count", str(threads),
                            "--download-retry-count", str(retry_count),
                            "--check-segments-count", "false",
                            "--no-log",
                            "--del-after-done",
                            "--append-url-params", 
                            "--save-dir", save_dir, 
                            "--save-name", title
                        ]
                        
                        nm_caps = get_nm3u8_caps(nm3u8_path)
                        if os.path.exists(ffmpeg_path):
                            cmd.extend(["--ffmpeg-binary-path", ffmpeg_path])
                        if os.path.exists(mp4decrypt_path):
                            cmd.extend(["--decryption-binary-path", mp4decrypt_path])
                        elif parsed_keys and not shutil.which("mp4decrypt") and nm_caps.get("decryption_engine"):
                            cmd.extend(["--decryption-engine", "FFMPEG"])
                        if parsed_keys and nm_caps.get("realtime_decrypt"):
                            cmd.append("--mp4-real-time-decryption")
                        for k in parsed_keys:
                            cmd.extend(["--key", k])
                        
                        log(f"---> Dispatching {threads} segment workers for {quality}p (Strict Resolution Target)...")
                        
                        process = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=8192)
                        with state_lock: dl_state["current_pid"] = process.pid
                        
                        current_vid_perc = 0.0
                        current_aud_perc = 0.0
                        has_seen_audio = False
                        last_reported_file_prog = 0.0
                        remainder = ""
                        while True:
                            with state_lock:
                                if dl_state["cancel_requested"] or dl_state["skip_current"]:
                                    kill_process(process.pid)
                                    break
                            while dl_state["is_paused"]: time.sleep(0.5)

                            chunk = process.stdout.read(1024)
                            if not chunk and process.poll() is not None:
                                if remainder.strip(): log(remainder.strip())
                                break
                                
                            if not chunk:
                                time.sleep(0.02)
                                continue
                                
                            data = remainder + chunk
                            parts = re.split(r'[\r\n]+', data)
                            remainder = parts.pop()
                            
                            for cl in parts:
                                cl = cl.strip()
                                if not cl: continue
                                perc = re.search(r'(\d{1,3}(?:\.\d{1,2})?)%', cl)
                                spd = re.search(r'(\d+(?:\.\d+)?\s*[KMGT]?Bps)', cl, re.IGNORECASE)
                                times = re.findall(r'\d{2}:\d{2}:\d{2}', cl)
                                
                                if perc:
                                    raw_val = float(perc.group(1))
                                    raw_val = max(0.0, min(100.0, raw_val))
                                    cl_lower = cl.lower()
                                    
                                    is_audio = any(k in cl_lower for k in ['aud', 'audio', 'sound', 'aac', 'opus', 'm4a'])
                                    is_video = any(k in cl_lower for k in ['vid', 'video', 'avc', 'hevc', 'h264', 'h265', 'res=', 'x264']) or (str(quality) in cl_lower)
                                    
                                    if is_audio:
                                        has_seen_audio = True
                                        current_aud_perc = max(current_aud_perc, raw_val)
                                    elif is_video:
                                        current_vid_perc = max(current_vid_perc, raw_val)
                                    else:
                                        # Intelligent fallback routing when stream label is omitted
                                        if current_vid_perc >= 95.0 and raw_val < 60.0:
                                            has_seen_audio = True
                                            current_aud_perc = max(current_aud_perc, raw_val)
                                        elif not has_seen_audio:
                                            current_vid_perc = max(current_vid_perc, raw_val)
                                        else:
                                            if abs(raw_val - current_aud_perc) < abs(raw_val - current_vid_perc):
                                                current_aud_perc = max(current_aud_perc, raw_val)
                                            else:
                                                current_vid_perc = max(current_vid_perc, raw_val)
                                    
                                    if has_seen_audio:
                                        calc_progress = round((current_vid_perc * 0.88) + (current_aud_perc * 0.12), 1)
                                    else:
                                        calc_progress = round(current_vid_perc, 1)
                                    
                                    # Monotonic guarantee: Progress for this file NEVER moves backward
                                    calc_progress = max(last_reported_file_prog, min(100.0, calc_progress))
                                    last_reported_file_prog = calc_progress
                                    
                                    with state_lock:
                                        dl_state["file_progress"] = calc_progress
                                        dl_state["overall_progress"] = round(((dl_state["completed_items"] + (calc_progress / 100.0)) / dl_state["total_selected"]) * 100.0, 1)
                                
                                with state_lock:
                                    if spd: dl_state["speed"] = spd.group(1)
                                    if len(times) > 1: dl_state["eta"] = times[-1]
                                    dl_state["elapsed"] = format_time(time.time() - start_time)
                                    
                                if "%" not in cl or "[ERROR]" in cl or "[WARN]" in cl or "[SUCCESS]" in cl or "Done" in cl:
                                    log(cl)
                                
                        process.wait()
                        with state_lock: dl_state["current_pid"] = None
                        
                        if not dl_state["cancel_requested"] and not dl_state["skip_current"] and process.returncode == 0:
                            with state_lock:
                                dl_state["file_progress"] = 100.0
                                dl_state["overall_progress"] = round(((dl_state["completed_items"] + 1.0) / dl_state["total_selected"]) * 100.0, 1)
                            target_video = os.path.join(save_dir, f"{title}.{format_type}")
                            
                            # 1. Non-duplicating Audio Mux Safety Check
                            try:
                                if os.path.exists(ffmpeg_path):
                                    dir_items = os.listdir(save_dir) if os.path.exists(save_dir) else []
                                    audio_files = [f for f in dir_items if f.startswith(title) and any(f.lower().endswith(ext) for ext in ['.m4a', '.aac', '.audio.mp4', '_audio.mp4', '.audio.mkv'])]
                                    
                                    has_audio = False
                                    if os.path.exists(target_video):
                                        probe_res = subprocess.run([ffmpeg_path, "-i", target_video], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                                        if "Audio:" in probe_res.stderr:
                                            has_audio = True
                                    
                                    # ONLY merge if target video is silent AND separate audio exists
                                    if not has_audio and audio_files and os.path.exists(target_video):
                                        audio_path = os.path.join(save_dir, audio_files[0])
                                        log(f"[AUDIO MUXER] Merging missing audio stream into video container...")
                                        temp_out = os.path.join(save_dir, f"{title}_mux.{format_type}")
                                        merge_cmd = [
                                            ffmpeg_path, "-y",
                                            "-i", target_video,
                                            "-i", audio_path,
                                            "-c:v", "copy",
                                            "-c:a", "copy",
                                            "-movflags", "+faststart",
                                            temp_out
                                        ]
                                        res = subprocess.run(merge_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                                        if res.returncode == 0 and os.path.exists(temp_out) and os.path.getsize(temp_out) > 1000:
                                            try: os.remove(target_video)
                                            except: pass
                                            try: os.remove(audio_path)
                                            except: pass
                                            os.replace(temp_out, target_video)
                                            log(f"[SUCCESS] Audio track merged cleanly via FFmpeg.")
                                    elif has_audio and audio_files:
                                        # Video already has audio! Delete leftover audio tracks to free up space
                                        for af in audio_files:
                                            try: os.remove(os.path.join(save_dir, af))
                                            except: pass
                            except Exception as emux:
                                log(f"[WARN] Audio mux verification notice: {str(emux)}")

                            # 2. Optional Size Optimizer (Compresses size by 40%-60% without text loss)
                            if compression_mode in ['balanced', 'compact'] and os.path.exists(ffmpeg_path) and os.path.exists(target_video):
                                try:
                                    crf_val = "26" if compression_mode == 'balanced' else "29"
                                    log(f"[OPTIMIZER] Compacting video size ({compression_mode.title()} Mode)...")
                                    orig_sz = os.path.getsize(target_video)
                                    compressed_temp = os.path.join(save_dir, f"{title}_opt.{format_type}")
                                    
                                    comp_cmd = [
                                        ffmpeg_path, "-y",
                                        "-i", target_video,
                                        "-c:v", "libx264",
                                        "-crf", crf_val,
                                        "-preset", "veryfast",
                                        "-c:a", "copy",
                                        "-movflags", "+faststart",
                                        compressed_temp
                                    ]
                                    comp_res = subprocess.run(comp_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                    if comp_res.returncode == 0 and os.path.exists(compressed_temp) and os.path.getsize(compressed_temp) > 1000:
                                        new_sz = os.path.getsize(compressed_temp)
                                        if new_sz < orig_sz:
                                            saved_mb = round((orig_sz - new_sz) / (1024 * 1024), 1)
                                            pct = round(((orig_sz - new_sz) / orig_sz) * 100, 1)
                                            os.replace(compressed_temp, target_video)
                                            log(f"[OPTIMIZER] Video compressed: saved {saved_mb} MB ({pct}% reduction)!")
                                        else:
                                            try: os.remove(compressed_temp)
                                            except: pass
                                except Exception as eopt:
                                    log(f"[WARN] Optimizer notice: {str(eopt)}")

                            downloaded_state.append(video_info['videoId'])
                            final_mb = round(os.path.getsize(target_video) / (1024 * 1024), 1) if os.path.exists(target_video) else 0
                            log(f"[SUCCESS] Video stored: {title}.{format_type} ({final_mb} MB)")
                            if tg_config.get("enabled") and os.path.exists(target_video):
                                upload_to_telegram(target_video, caption=f"🎥 {title} ({final_mb} MB)")
                        elif process.returncode != 0 and not dl_state["skip_current"] and not dl_state["cancel_requested"]:
                            log(f"[ERROR] Engine returned exit code {process.returncode}")
                    else:
                        log(f"[ERROR] Stream block / Token expiration.")
                except Exception as e: log(f"[EXCEPTION] {title}: {str(e)}")

            # ---------------- PDF PROCESSING ----------------
            elif item['type'] == 'note':
                save_dir = os.path.join(topic_dir, "PDFs")
                os.makedirs(save_dir, exist_ok=True)
                
                note_info = topic['notes'][item['n_idx']]
                title = "".join(c for c in note_info['name'] if c.isalnum() or c in " -_").strip()
                
                with state_lock:
                    dl_state["current_file"] = f"📄 {title}.pdf"
                    dl_state["file_progress"] = 0.0
                    dl_state["speed"] = "DragoAPI Turbo"
                    dl_state["eta"] = "N/A"
                
                raw_url = (note_info.get('url') or "").strip()
                if not raw_url or raw_url == "https://static.pw.live/":
                    log(f"[ERROR] Dead PDF URL: {title}")
                else:
                    log(f"\n---> Pulling Document: {title}")
                    log(f"[FOLDER] Saved in: {save_dir}")
                    
                    # Route through DragoAPI: https://dragoapi.vercel.app/pdf/{url}
                    if raw_url.startswith("https://dragoapi.vercel.app/pdf/"):
                        drago_url = raw_url
                    else:
                        drago_url = f"https://dragoapi.vercel.app/pdf/{raw_url}"
                    
                    log(f"[RESOLVER] DragoAPI Route: {drago_url}")
                    
                    pdf_req = None
                    try:
                        pdf_req = session.get(drago_url, stream=True, timeout=45, allow_redirects=True)
                        
                        # Detect if response is JSON containing a direct redirect/download URL
                        if pdf_req.status_code == 200:
                            content_type = pdf_req.headers.get('content-type', '').lower()
                            if 'application/json' in content_type:
                                try:
                                    j_data = pdf_req.json()
                                    resolved = j_data.get('url') or j_data.get('pdf') or j_data.get('link') or (j_data.get('data', {}) if isinstance(j_data.get('data'), dict) else {}).get('url')
                                    if resolved:
                                        log(f"[RESOLVER] Stream Target: {resolved}")
                                        pdf_req = session.get(resolved, stream=True, timeout=40, allow_redirects=True)
                                except Exception:
                                    pass
                        elif pdf_req.status_code != 200:
                            log(f"[WARN] DragoAPI HTTP {pdf_req.status_code}. Retrying directly...")
                            pdf_req = session.get(raw_url, stream=True, timeout=30, allow_redirects=True)
                    except Exception as e_drago:
                        log(f"[WARN] DragoAPI unreachable ({str(e_drago)}). Falling back to direct URL...")
                        try:
                            pdf_req = session.get(raw_url, stream=True, timeout=30, allow_redirects=True)
                        except Exception as e_dir:
                            log(f"[EXCEPTION] Direct PDF Request Failed: {str(e_dir)}")
                            pdf_req = None

                    if pdf_req and pdf_req.status_code == 200:
                        try:
                            total_sz = int(pdf_req.headers.get('content-length', 0))
                            dl_sz = 0
                            pdf_path = os.path.join(save_dir, f"{title}.pdf")
                            last_pdf_prog = 0.0
                            
                            with open(pdf_path, 'wb') as f:
                                for chunk in pdf_req.iter_content(chunk_size=1048576): # 1MB unthrottled buffer
                                    with state_lock:
                                        if dl_state["cancel_requested"] or dl_state["skip_current"]: break
                                    while dl_state["is_paused"]: time.sleep(0.5)
                                    
                                    if chunk:
                                        f.write(chunk)
                                        dl_sz += len(chunk)
                                        if total_sz > 0:
                                            calc_p = round((dl_sz / total_sz) * 100.0, 1)
                                            calc_p = max(last_pdf_prog, min(100.0, calc_p))
                                            last_pdf_prog = calc_p
                                            with state_lock:
                                                dl_state["file_progress"] = calc_p
                                                dl_state["overall_progress"] = round(((dl_state["completed_items"] + (calc_p / 100.0)) / dl_state["total_selected"]) * 100.0, 1)
                                                dl_state["elapsed"] = format_time(time.time() - start_time)
                                                
                            if not dl_state["cancel_requested"] and not dl_state["skip_current"]:
                                with state_lock:
                                    dl_state["file_progress"] = 100.0
                                    dl_state["overall_progress"] = round(((dl_state["completed_items"] + 1.0) / dl_state["total_selected"]) * 100.0, 1)
                                downloaded_state.append(note_info['url'])
                                log(f"[SUCCESS] PDF Stored: {title}.pdf")
                                if tg_config.get("enabled") and os.path.exists(pdf_path):
                                    upload_to_telegram(pdf_path, caption=f"📄 {title}.pdf")
                        except Exception as e:
                            log(f"[EXCEPTION] PDF write error: {str(e)}")
                    elif pdf_req:
                        log(f"[ERROR] PDF Download failed with HTTP {pdf_req.status_code}")
                    else:
                        log(f"[ERROR] Could not connect to PDF source for: {title}")

            # Checkpoint Progress
            with state_lock:
                if not dl_state["cancel_requested"]:
                    dl_state["completed_items"] += 1
                    dl_state["overall_progress"] = round((dl_state["completed_items"] / dl_state["total_selected"]) * 100, 1)
                    with open(state_file, 'w') as f: json.dump(downloaded_state, f)

    except Exception as e:
        log(f"[FATAL ENGINE ERROR] {str(e)}")
        log(traceback.format_exc())
    finally:
        with state_lock:
            dl_state["is_downloading"] = False
            if not dl_state["cancel_requested"]: dl_state["overall_progress"] = 100.0
        log("\n[SYSTEM HALTED]")

# --- Single Direct Stream Download Engine ---
def orchestrator_single(payload, queue_item=None):
    global dl_state

    def _is_cancelled():
        if queue_item is not None:
            return bool(queue_item.get("cancel_requested"))
        return bool(dl_state["cancel_requested"])

    def _is_skipped():
        if queue_item is not None:
            return bool(queue_item.get("skip_requested"))
        return bool(dl_state["skip_current"])

    def _is_paused():
        if queue_item is not None:
            return bool(queue_item.get("is_paused"))
        return bool(dl_state["is_paused"])

    def _set_pid(pid):
        if queue_item is not None:
            queue_item["pid"] = pid
        else:
            with state_lock:
                dl_state["current_pid"] = pid

    with state_lock:
        dl_state["is_downloading"] = True
        if queue_item is None:
            dl_state.update({
                "cancel_requested": False, "is_paused": False,
                "skip_current": False, "elapsed": "00:00:00", "eta": "00:00:00",
                "speed": "0 KB/s", "completed_items": 0, "logs": [],
                "overall_progress": 0.0, "file_progress": 0.0, "current_pid": None,
                "total_selected": 1
            })
        else:
            queue_item["status"] = "downloading"
            queue_item["progress"] = 0.0
            queue_item["speed"] = "Connecting..."
            queue_item["eta"] = "Calculating..."
            queue_item["error"] = ""
            queue_item["cancel_requested"] = False
            queue_item["skip_requested"] = False
            queue_item["is_paused"] = False
            queue_item["pid"] = None

    start_time = time.time()
    url = (payload.get('url') or '').strip()
    drm_key = (payload.get('key') or '').strip()
    custom_origin = (payload.get('origin') or '').strip()
    custom_referer = (payload.get('referer') or '').strip()
    custom_ua = (payload.get('userAgent') or '').strip()
    custom_cookie = (payload.get('cookie') or '').strip()
    header_mode = str(payload.get('headerMode', 'clean')).lower()
    if "litestudys.site" in url.lower() and header_mode != 'litestudys':
        header_mode = 'litestudys'
        log("[AUTO-DETECT] physicswallah.litestudys.site URL detected -> using LiteStudys headers.")

    sig_key_url = None   # Stored for auto token refresh on expiry
    is_litestudys_mode = (header_mode == 'litestudys') or ("litestudys.site" in url.lower())
    site_origin = custom_origin if (header_mode == 'custom' and custom_origin) else ("https://physicswallah.litestudys.site" if is_litestudys_mode else "https://pw.muftukmall.in")
    site_referer = custom_referer if (header_mode == 'custom' and custom_referer) else ("https://physicswallah.litestudys.site/" if is_litestudys_mode else "https://pw.muftukmall.in/")
    refresh_headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
        "origin": site_origin,
        "referer": site_referer,
        "user-agent": (
            custom_ua if (header_mode == 'custom' and custom_ua)
            else (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                if is_litestudys_mode
                else "Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36"
            )
        ),
    }
    if not is_litestudys_mode and header_mode != 'custom':
        refresh_headers["x-requested-with"] = "com.unixshells.devbrowser"

    # ============================================================
    # STEP 1: get-signature-key resolver — MUST run BEFORE proxy unwrap
    # Because get-signature-key URL itself contains ?url= param which
    # would confuse the proxy unwrapper below.
    # ============================================================
    if "get-signature-key" in url or (("api-pw.muftukmall.in" in url or "litestudys.site" in url) and "get-signature" in url):
        sig_key_url = url   # Store for token refresh later!
        try:
            source_lbl = "LiteStudys" if "litestudys.site" in url.lower() else "Muftukmall"
            log(f"[RESOLVER] {source_lbl} get-signature-key endpoint detected...")
            sig_session = requests.Session()
            sig_session.headers.update(refresh_headers)
            # Use the original URL directly — don't let proxy unwrap touch it
            sig_resp = sig_session.get(sig_key_url, timeout=15)
            if sig_resp.status_code == 200:
                sig_data = sig_resp.json()
                if sig_data.get("success"):
                    fresh_url = sig_data.get("videoUrl") or sig_data.get("url") or ""
                    video_key = sig_data.get("videoKey") or ""
                    expires_in = sig_data.get("expiresInSeconds", "?")
                    if fresh_url:
                        url = fresh_url  # Direct CloudFront URL — no proxy!
                        log(f"[RESOLVER] Fresh direct stream URL obtained! Expires in: {expires_in}s")
                        log(f"[RESOLVER] VideoKey: {video_key}")
                    # Check if key/clearKeys were returned directly in response
                    if not drm_key:
                        inline_keys = sig_data.get("clearKeys") or sig_data.get("keys") or sig_data.get("key")
                        if isinstance(inline_keys, str) and inline_keys.strip():
                            drm_key = inline_keys.strip()
                        elif isinstance(inline_keys, dict) and inline_keys:
                            k0, v0 = next(iter(inline_keys.items()))
                            drm_key = f"{str(k0).strip()}:{str(v0).strip()}"
                    # Fetch AES-128 decryption key
                    if video_key and not drm_key:
                        key_base = "https://physicswallah.litestudys.site" if "litestudys.site" in sig_key_url.lower() else "https://api-pw.muftukmall.in"
                        key_resp = sig_session.get(
                            f"{key_base}/api/videos/key?videoKey={video_key}",
                            timeout=10
                        )
                        if key_resp.status_code == 200 and len(key_resp.content) == 16:
                            drm_key = key_resp.content.hex()
                            log(f"[AES-128] Decryption key injected: {drm_key}")
                        else:
                            log(f"[WARN] Key fetch returned HTTP {key_resp.status_code}, size={len(key_resp.content)}")
                else:
                    log(f"[WARN] get-signature-key API returned success=false: {sig_resp.text[:200]}")
            else:
                log(f"[WARN] get-signature-key API HTTP {sig_resp.status_code}")
        except Exception as e_sig:
            log(f"[WARN] get-signature-key resolver error: {str(e_sig)}")

    # ============================================================
    # STEP 2: Proxy unwrap — only for non-get-signature-key URLs
    # ============================================================
    elif "proxy.studywithshahid.site" in url or ("?url=http" in url.lower() and "get-signature" not in url.lower()):
        match = re.search(r'[?&]url=(.+)', url, re.IGNORECASE)
        if match:
            extracted = match.group(1).strip()
            if extracted.startswith('http%3A') or extracted.startswith('https%3A'):
                extracted = urllib.parse.unquote(extracted)
            # Strip extra params after the proxied URL (e.g. &videoKey=... &subjectId=...)
            # The real URL ends at the first unencoded & that's NOT part of the CloudFront query
            # CloudFront params: Signature, Key-Pair-Id, Policy — anything else is Muftukmall metadata
            cf_end = re.search(r'&(?:videoKey|subjectId|chapterId|parentId|childId)=', extracted)
            if cf_end:
                extracted = extracted[:cf_end.start()]
            log(f"[PROXY WRAPPER DETECTED] Reverse Proxy: {url.split('?')[0]}")
            log(f"[AUTO-RESOLVED] Direct target stream: {extracted[:70]}...")
            url = extracted

    # ============================================================
    # STEP 3: Auto-fetch AES key for direct CloudFront UUID URLs
    # ============================================================
    if not drm_key and "cloudfront.net" in url:
        uuid_match = re.search(
            r'/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/',
            url, re.IGNORECASE
        )
        if uuid_match:
            video_key = uuid_match.group(1)
            log(f"[AUTO-KEY] CloudFront UUID detected: {video_key}")
            log("[AUTO-KEY] Fetching AES-128 decryption key from Muftukmall API...")
            try:
                key_session = requests.Session()
                key_session.headers.update({
                    "origin": "https://pw.muftukmall.in",
                    "referer": "https://pw.muftukmall.in/",
                    "user-agent": "Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36",
                    "x-requested-with": "com.unixshells.devbrowser"
                })
                key_resp = key_session.get(
                    f"https://api-pw.muftukmall.in/api/videos/key?videoKey={video_key}",
                    timeout=10
                )
                if key_resp.status_code == 200 and len(key_resp.content) == 16:
                    drm_key = key_resp.content.hex()
                    log(f"[AES-128] Auto-fetched decryption key: {drm_key}")
                else:
                    log(f"[AUTO-KEY] Key endpoint: HTTP {key_resp.status_code} (size={len(key_resp.content)}) — skipping")
            except Exception as e_key:
                log(f"[AUTO-KEY] Key fetch failed: {str(e_key)}")

    title = (payload.get('title') or '').strip()
    
    if not title:
        url_clean = url.split('?')[0].rstrip('/')
        base_name = os.path.basename(url_clean) or "Direct_Video"
        base_name = os.path.splitext(base_name)[0]
        title = "".join(c for c in base_name if c.isalnum() or c in " -_").strip() or f"Direct_Video_{int(time.time())}"
    else:
        title = "".join(c for c in title if c.isalnum() or c in " -_").strip() or f"Direct_Video_{int(time.time())}"
        
    raw_bp = (payload.get('basePath') or '').strip()
    base_path = sanitize_base_path(raw_bp)
    if raw_bp and base_path != raw_bp:
        log(f"[PATH FIX] Windows path '{raw_bp}' skipped on Colab/Linux -> using {base_path}")
    os.makedirs(base_path, exist_ok=True)
    format_type = payload.get('format', 'mp4')

    # Avoid filename collisions when multiple downloads run simultaneously
    if queue_item is not None:
        with ext_queue_lock:
            active_titles = {
                it.get("active_title") for it in ext_queue
                if it is not queue_item and it.get("status") in ("downloading", "uploading")
            }
            if title in active_titles or os.path.exists(os.path.join(base_path, f"{title}.{format_type}")):
                title = f"{title}_{queue_item['id'][:4]}"
            queue_item["active_title"] = title
    
    quality = str(payload.get('quality', '720')).strip()
    threads = str(payload.get('threads', '64'))
    retry_count = str(payload.get('retries', '10'))
    # Note: drm_key & header_mode already initialized above (before proxy/resolver blocks)
    if not drm_key:
        drm_key = (payload.get('key') or '').strip()
    if "litestudys.site" in url.lower() and header_mode != 'litestudys':
        header_mode = 'litestudys'
    
    with state_lock:
        dl_state["current_file"] = f"🎥 {title}.{format_type}"
        dl_state["file_progress"] = 0.0
        dl_state["speed"] = "Connecting..."
        dl_state["eta"] = "Calculating..."
        if queue_item is not None:
            queue_item["title"] = title

    log("=========================================")
    log("Direct Stream Engine Active | Single URL Mode")
    log(f"Target: {title}.{format_type} (Target: {quality}p)")
    log(f"Headers Preset: {header_mode.upper()}")
    log(f"Destination: {base_path}")
    log("=========================================")

    # 1. AWS CloudFront Token Expiry Pre-Check
    if "Policy=" in url and "Signature=" in url:
        try:
            policy_match = re.search(r'Policy=([A-Za-z0-9_-]+)', url)
            if policy_match:
                b64 = policy_match.group(1).replace('_', '/').replace('-', '+')
                b64 += '=' * ((4 - len(b64) % 4) % 4)
                pol_data = json.loads(base64.b64decode(b64).decode('utf-8', errors='ignore'))
                for stmt in pol_data.get('Statement', []):
                    exp = stmt.get('Condition', {}).get('DateLessThan', {}).get('AWS:EpochTime')
                    if exp:
                        cur_t = time.time()
                        if cur_t > float(exp):
                            exp_dt = datetime.datetime.fromtimestamp(float(exp)).strftime('%Y-%m-%d %H:%M:%S')
                            log(f"[EXPIRED ALERT] Is CloudFront Signed URL ka token expire ho chuka hai!")
                            log(f"[DETAILS] Expiry time: {exp_dt} | Current time: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                            log("[NOTICE] CloudFront expired tokens par '403 Forbidden' return karega. Kripya naya fresh link generate karein.\n")
        except Exception:
            pass

    ffmpeg_path = resolve_tool("ffmpeg")
    mp4decrypt_path = resolve_tool("mp4decrypt")
    nm3u8_path = resolve_tool("N_m3u8DL-RE")
    nm_caps = get_nm3u8_caps(nm3u8_path)
    tmp_dir = os.path.join(base_path, f".tmp_{queue_item['id'] if queue_item else uuid.uuid4().hex[:6]}")
    os.makedirs(tmp_dir, exist_ok=True)

    cmd = [
        nm3u8_path, url,
        "-M", f"format={format_type}",
        "-mt",
        "--thread-count", str(threads),
        "--download-retry-count", "5",
        "--no-log",
        "--check-segments-count", "false",
        "--append-url-params",
        "--tmp-dir", tmp_dir,
        "--save-dir", base_path,
        "--save-name", title
    ]
    if nm_caps.get("http_timeout"):
        cmd.extend(["--http-request-timeout", "15"])

    if header_mode == 'muftukmall':
        cmd.extend([
            "-H", "User-Agent: Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36",
            "-H", "Origin: https://pw.muftukmall.in",
            "-H", "Referer: https://pw.muftukmall.in/",
            "-H", 'sec-ch-ua: "Not-A.Brand";v="99", "Android WebView";v="157", "Chromium";v="157"',
            "-H", "sec-ch-ua-mobile: ?1",
            "-H", 'sec-ch-ua-platform: "Android"',
            "-H", "x-requested-with: com.unixshells.devbrowser"
        ])
    elif header_mode == 'litestudys':
        cmd.extend([
            "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "-H", "Origin: https://physicswallah.litestudys.site",
            "-H", "Referer: https://physicswallah.litestudys.site/"
        ])
    elif header_mode == 'custom':
        cmd.extend([
            "-H", f"User-Agent: {custom_ua or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}"
        ])
        if custom_origin:
            cmd.extend(["-H", f"Origin: {custom_origin}"])
        if custom_referer:
            cmd.extend(["-H", f"Referer: {custom_referer}"])
    else:
        cmd.extend([
            "-H", f"User-Agent: {custom_ua or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}"
        ])
        if custom_origin and "cloudfront.net" not in url.lower():
            cmd.extend(["-H", f"Origin: {custom_origin}"])
        if custom_referer and "cloudfront.net" not in url.lower():
            cmd.extend(["-H", f"Referer: {custom_referer}"])
    if custom_cookie:
        cmd.extend(["-H", f"Cookie: {custom_cookie}"])

    if quality.lower() == 'best':
        cmd.extend(["--select-video", "for=best"])
    else:
        cmd.extend(["--select-video", f"res=.*{quality}.*:for=best"])
    cmd.extend(["--select-audio", "for=best"])

    if os.path.exists(ffmpeg_path):
        cmd.extend(["--ffmpeg-binary-path", ffmpeg_path])
    if os.path.exists(mp4decrypt_path):
        cmd.extend(["--decryption-binary-path", mp4decrypt_path])
    elif drm_key and ":" in drm_key and not shutil.which("mp4decrypt") and nm_caps.get("decryption_engine"):
        cmd.extend(["--decryption-engine", "FFMPEG"])
    if drm_key and ":" in drm_key and nm_caps.get("realtime_decrypt"):
        cmd.append("--mp4-real-time-decryption")
    if drm_key:
        # AES-128 HLS key (16-byte hex) uses --custom-hls-key
        # DASH ClearKey (kid:key format) uses --key
        if ":" in drm_key:
            cmd.extend(["--key", drm_key])
            log(f"[DRM] DASH ClearKey injected: {drm_key}")
        else:
            cmd.extend(["--custom-hls-key", drm_key])
            log(f"[AES-128] HLS decryption key injected: {drm_key}")

    try:
        url_path_lower = url.split('?')[0].lower()
        is_direct_progressive = url_path_lower.endswith(('.mp4', '.mkv', '.webm', '.mov', '.pdf'))
        MAX_TOKEN_REFRESHES = 10   # Token 119s mein expire, max 10 baar refresh
        download_success = False
        process = type('DummyProc', (), {'returncode': 0})()

        if is_direct_progressive:
            ext_name = os.path.splitext(url_path_lower)[1].lstrip('.') or format_type
            if ext_name in ('mp4', 'mkv', 'webm', 'mov', 'pdf'):
                format_type = ext_name
            target_direct = os.path.join(base_path, f"{title}.{format_type}")
            direct_hdrs = {
                "User-Agent": custom_ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            }
            if is_litestudys_mode:
                direct_hdrs["Origin"] = "https://physicswallah.litestudys.site"
                direct_hdrs["Referer"] = "https://physicswallah.litestudys.site/"
            elif header_mode == 'muftukmall':
                direct_hdrs["Origin"] = "https://pw.muftukmall.in"
                direct_hdrs["Referer"] = "https://pw.muftukmall.in/"
            else:
                if custom_origin: direct_hdrs["Origin"] = custom_origin
                if custom_referer: direct_hdrs["Referer"] = custom_referer
            if custom_cookie:
                direct_hdrs["Cookie"] = custom_cookie

            log(f"[DIRECT FILE] Downloading progressive {format_type.upper()} file (Multi-Thread Turbo)...")
            use_parallel = False
            total_sz = 0
            try:
                probe_hdrs = {**direct_hdrs, "Range": "bytes=0-0"}
                probe = requests.get(url, headers=probe_hdrs, stream=True, timeout=15, allow_redirects=True)
                if probe.status_code == 206:
                    cr = probe.headers.get("Content-Range", "")
                    m_cr = re.search(r'/(\d+)', cr)
                    if m_cr:
                        total_sz = int(m_cr.group(1))
                        use_parallel = total_sz >= (2 * 1024 * 1024)
                elif probe.status_code == 200:
                    total_sz = int(probe.headers.get("content-length", 0))
                    if probe.headers.get("accept-ranges", "").lower() == "bytes" and total_sz >= (2 * 1024 * 1024):
                        use_parallel = True
                probe.close()
            except Exception:
                use_parallel = False

            if use_parallel and total_sz > 0:
                num_parts = min(12, max(4, int(threads) // 8 if str(threads).isdigit() else 8))
                part_size = total_sz // num_parts
                ranges = []
                for idx_p in range(num_parts):
                    r_start = idx_p * part_size
                    r_end = (total_sz - 1) if idx_p == num_parts - 1 else (r_start + part_size - 1)
                    ranges.append((r_start, r_end))

                log(f"[TURBO MP4] {round(total_sz/(1024*1024), 2)} MB | {num_parts} parallel connections active")
                with open(target_direct, "wb") as f_init:
                    f_init.truncate(total_sz)

                dl_counter = {"bytes": 0}
                counter_lock = threading.Lock()
                file_lock = threading.Lock()
                t_last = [time.time()]
                bytes_last = [0]

                def _fetch_range(r_start, r_end):
                    sess_r = requests.Session()
                    hdrs_r = {**direct_hdrs, "Range": f"bytes={r_start}-{r_end}"}
                    r_resp = sess_r.get(url, headers=hdrs_r, stream=True, timeout=30, allow_redirects=True)
                    if r_resp.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r_resp.status_code} on range {r_start}-{r_end}")
                    pos = r_start
                    for chunk in r_resp.iter_content(chunk_size=524288):
                        if _is_cancelled() or _is_skipped():
                            return
                        while _is_paused():
                            time.sleep(0.3)
                        if not chunk:
                            continue
                        with file_lock:
                            with open(target_direct, "r+b") as fw:
                                fw.seek(pos)
                                fw.write(chunk)
                        pos += len(chunk)
                        with counter_lock:
                            dl_counter["bytes"] += len(chunk)
                            cur_b = dl_counter["bytes"]
                            now_t = time.time()
                            dt = now_t - t_last[0]
                            if dt >= 0.3:
                                bps = (cur_b - bytes_last[0]) / max(0.05, dt)
                                spd_str = f"{round(bps / (1024 * 1024), 2)} MBps" if bps >= 1048576 else f"{round(bps / 1024, 1)} KBps"
                                eta_str = format_time((total_sz - cur_b) / bps) if (total_sz > cur_b and bps > 0) else "00:00:00"
                                prog_val = round(min(100.0, (cur_b / total_sz) * 100.0), 1)
                                with state_lock:
                                    dl_state["file_progress"] = prog_val
                                    dl_state["overall_progress"] = prog_val
                                    dl_state["speed"] = spd_str
                                    dl_state["eta"] = eta_str
                                    dl_state["elapsed"] = format_time(now_t - start_time)
                                    if queue_item is not None:
                                        queue_item["progress"] = prog_val
                                        queue_item["speed"] = spd_str
                                        queue_item["eta"] = eta_str
                                        queue_item["elapsed"] = dl_state["elapsed"]
                                t_last[0] = now_t
                                bytes_last[0] = cur_b

                try:
                    with ThreadPoolExecutor(max_workers=num_parts) as pool:
                        futs = [pool.submit(_fetch_range, rs, re_) for rs, re_ in ranges]
                        for fut in as_completed(futs):
                            fut.result()
                    if not _is_cancelled() and not _is_skipped() and os.path.exists(target_direct) and os.path.getsize(target_direct) >= total_sz:
                        download_success = True
                except Exception as e_rng:
                    last_error_line = str(e_rng)
                    log(f"[WARN] Parallel MP4 fallback ({e_rng}); retrying single-stream...")
                    use_parallel = False

            if not use_parallel:
                resp = requests.get(url, headers=direct_hdrs, stream=True, timeout=30, allow_redirects=True)
                if resp.status_code == 200:
                    total_sz = int(resp.headers.get('content-length', 0))
                    dl_sz = 0
                    t_last = time.time()
                    bytes_last = 0
                    with open(target_direct, 'wb') as f_out:
                        for chunk in resp.iter_content(chunk_size=1048576):
                            if _is_cancelled() or _is_skipped():
                                break
                            while _is_paused():
                                time.sleep(0.4)
                            if chunk:
                                f_out.write(chunk)
                                dl_sz += len(chunk)
                                now_t = time.time()
                                dt = max(0.05, now_t - t_last)
                                if dt >= 0.35:
                                    bps = (dl_sz - bytes_last) / dt
                                    spd_str = f"{round(bps / (1024 * 1024), 2)} MBps" if bps >= 1048576 else f"{round(bps / 1024, 1)} KBps"
                                    eta_str = format_time((total_sz - dl_sz) / bps) if (total_sz > dl_sz and bps > 0) else "00:00:00"
                                    prog_val = round((dl_sz / total_sz) * 100.0, 1) if total_sz > 0 else 50.0
                                    with state_lock:
                                        dl_state["file_progress"] = prog_val
                                        dl_state["overall_progress"] = prog_val
                                        dl_state["speed"] = spd_str
                                        dl_state["eta"] = eta_str
                                        dl_state["elapsed"] = format_time(now_t - start_time)
                                        if queue_item is not None:
                                            queue_item["progress"] = prog_val
                                            queue_item["speed"] = spd_str
                                            queue_item["eta"] = eta_str
                                            queue_item["elapsed"] = dl_state["elapsed"]
                                    t_last = now_t
                                    bytes_last = dl_sz
                    if not _is_cancelled() and not _is_skipped() and os.path.exists(target_direct) and os.path.getsize(target_direct) > 1024:
                        download_success = True
                else:
                    log(f"[ERROR] Direct file HTTP {resp.status_code}")
                    process.returncode = resp.status_code

        quality_fallback_used = False
        skip_refresh_once = False
        last_error_line = ""
        nm_env = os.environ.copy()
        nm_env.pop("DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", None)

        for token_round in ([] if is_direct_progressive else range(MAX_TOKEN_REFRESHES)):
            if _is_cancelled() or _is_skipped():
                break

            # --- Token refresh on round > 0 ---
            if token_round > 0 and not skip_refresh_once:
                if not sig_key_url:
                    log("[TOKEN REFRESH] No refresh URL available — stopping.")
                    break
                log(f"[TOKEN REFRESH] Round {token_round}: Refreshing expired CloudFront token...")
                try:
                    ref_resp = requests.get(sig_key_url, headers=refresh_headers, timeout=15)
                    if ref_resp.status_code == 200:
                        ref_data = ref_resp.json()
                        if ref_data.get("success"):
                            new_video_url = ref_data.get("videoUrl") or ""
                            if new_video_url:
                                # Update url in cmd (index 1 is always the stream URL)
                                cmd[1] = new_video_url
                                log(f"[TOKEN REFRESH] Fresh URL obtained! Continuing download...")
                            else:
                                log("[TOKEN REFRESH] No videoUrl in response — stopping.")
                                break
                        else:
                            log(f"[TOKEN REFRESH] API returned success=false — stopping.")
                            break
                    else:
                        log(f"[TOKEN REFRESH] HTTP {ref_resp.status_code} — stopping.")
                        break
                except Exception as e_ref:
                    log(f"[TOKEN REFRESH] Error: {e_ref} — stopping.")
                    break
                # Small delay to let N_m3u8DL-RE detect existing segments
                time.sleep(1.5)

            log(f"[{title}] Starting download round {token_round + 1}...")
            skip_refresh_once = False
            process = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=8192, env=nm_env)
            _set_pid(process.pid)

            current_vid_perc = 0.0
            current_aud_perc = 0.0
            has_seen_audio = False
            last_reported_file_prog = 0.0
            remainder = ""
            round_has_403 = False
            round_no_stream = False

            while True:
                if _is_cancelled() or _is_skipped():
                    kill_process(process.pid)
                    break
                while _is_paused():
                    if _is_cancelled() or _is_skipped():
                        kill_process(process.pid)
                        break
                    time.sleep(0.5)

                chunk = process.stdout.read(1024)
                if not chunk and process.poll() is not None:
                    if remainder.strip():
                        rem = remainder.strip()
                        log(rem)
                        if any(k in rem.lower() for k in ("error", "fail", "forbidden", "403", "404", "exception", "no stream", "not match")):
                            last_error_line = rem
                    break
                    
                if not chunk:
                    time.sleep(0.02)
                    continue
                    
                data = remainder + chunk
                parts = re.split(r'[\r\n]+', data)
                remainder = parts.pop()
                
                for cl in parts:
                    cl = cl.strip()
                    if not cl: continue

                    cl_l = cl.lower()
                    if "403" in cl or "forbidden" in cl_l:
                        round_has_403 = True
                    if any(k in cl_l for k in ("no stream", "not match", "selected 0", "0 stream", "nothing selected", "no video")):
                        round_no_stream = True
                    if any(k in cl_l for k in ("[error]", "error:", "fail", "403", "404", "exception", "unhandled", "could not", "forbidden")):
                        last_error_line = cl

                    perc = re.search(r'(\d{1,3}(?:\.\d{1,2})?)%', cl)
                    spd = re.search(r'(\d+(?:\.\d+)?\s*[KMGT]?Bps)', cl, re.IGNORECASE)
                    times = re.findall(r'\d{2}:\d{2}:\d{2}', cl)
                    
                    if perc:
                        raw_val = float(perc.group(1))
                        raw_val = max(0.0, min(100.0, raw_val))
                        cl_lower = cl.lower()
                        
                        is_audio = any(k in cl_lower for k in ['aud', 'audio', 'sound', 'aac', 'opus', 'm4a'])
                        is_video = any(k in cl_lower for k in ['vid', 'video', 'avc', 'hevc', 'h264', 'h265', 'res=', 'x264']) or (str(quality) in cl_lower)
                        
                        if is_audio:
                            has_seen_audio = True
                            current_aud_perc = max(current_aud_perc, raw_val)
                        elif is_video:
                            current_vid_perc = max(current_vid_perc, raw_val)
                        else:
                            if current_vid_perc >= 95.0 and raw_val < 60.0:
                                has_seen_audio = True
                                current_aud_perc = max(current_aud_perc, raw_val)
                            elif not has_seen_audio:
                                current_vid_perc = max(current_vid_perc, raw_val)
                            else:
                                if abs(raw_val - current_aud_perc) < abs(raw_val - current_vid_perc):
                                    current_aud_perc = max(current_aud_perc, raw_val)
                                else:
                                    current_vid_perc = max(current_vid_perc, raw_val)
                        
                        if has_seen_audio:
                            calc_progress = round((current_vid_perc * 0.88) + (current_aud_perc * 0.12), 1)
                        else:
                            calc_progress = round(current_vid_perc, 1)
                        
                        calc_progress = max(last_reported_file_prog, min(100.0, calc_progress))
                        last_reported_file_prog = calc_progress
                        
                        with state_lock:
                            dl_state["file_progress"] = calc_progress
                            dl_state["overall_progress"] = calc_progress
                            if queue_item is not None:
                                queue_item["progress"] = calc_progress
                    
                    with state_lock:
                        if spd: dl_state["speed"] = spd.group(1)
                        if len(times) > 1: dl_state["eta"] = times[-1]
                        dl_state["elapsed"] = format_time(time.time() - start_time)
                        if queue_item is not None:
                            queue_item["speed"] = dl_state["speed"]
                            queue_item["eta"] = dl_state["eta"]
                            queue_item["elapsed"] = dl_state["elapsed"]
                        
                    if "%" not in cl or "[ERROR]" in cl or "[WARN]" in cl or "[SUCCESS]" in cl or "Done" in cl:
                        log(cl)
                        
            process.wait()
            _set_pid(None)

            # --- Check result of this round ---
            target_video = os.path.join(base_path, f"{title}.{format_type}")
            file_size = os.path.getsize(target_video) if os.path.exists(target_video) else 0

            if _is_cancelled() or _is_skipped():
                break

            if process.returncode == 0 and file_size > 20480:
                download_success = True
                break   # 

            # If exact requested quality (e.g. 240p) wasn't found in manifest, fallback to worst/best available
            if not quality_fallback_used and quality.lower() != 'best' and (round_no_stream or (not round_has_403 and file_size == 0)):
                quality_fallback_used = True
                fb_sel = "for=worst" if quality in ("240", "360") else "for=best"
                try:
                    sv_idx = cmd.index("--select-video")
                    cmd[sv_idx + 1] = fb_sel
                    skip_refresh_once = True
                    log(f"[QUALITY FALLBACK] {quality}p not matched; retrying with {fb_sel}...")
                    continue
                except Exception:
                    pass

            # If 403 detected and we have a refresh URL — try again
            if round_has_403 and sig_key_url:
                log(f"[TOKEN REFRESH] 403 detected! CloudFront token expired. Auto-refreshing... (attempt {token_round + 1}/{MAX_TOKEN_REFRESHES})")
                continue
            else:
                # Non-403 failure — no point refreshing
                log(f"[ENGINE] Download failed (exit code {process.returncode}), no refresh possible.")
                break

        # --- Post-download audio mux check ---
        target_video = os.path.join(base_path, f"{title}.{format_type}")
        has_file = os.path.exists(target_video)
        file_size = os.path.getsize(target_video) if has_file else 0

        # Non-duplicating Audio Mux Safety Check
        try:
            if not is_direct_progressive and os.path.exists(ffmpeg_path) and has_file and file_size > 1000:
                dir_items = os.listdir(base_path) if os.path.exists(base_path) else []
                audio_files = [f for f in dir_items if f.startswith(title) and any(f.lower().endswith(ext) for ext in ['.m4a', '.aac', '.audio.mp4', '_audio.mp4', '.audio.mkv'])]
                has_audio = False
                probe_res = subprocess.run([ffmpeg_path, "-i", target_video], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                if "Audio:" in probe_res.stderr:
                    has_audio = True
                if not has_audio and audio_files:
                    audio_path = os.path.join(base_path, audio_files[0])
                    log("[AUDIO MUXER] Merging separate audio stream into video container...")
                    temp_out = os.path.join(base_path, f"{title}_mux.{format_type}")
                    merge_cmd = [
                        ffmpeg_path, "-y",
                        "-i", target_video,
                        "-i", audio_path,
                        "-c:v", "copy",
                        "-c:a", "copy",
                        "-movflags", "+faststart",
                        temp_out
                    ]
                    res = subprocess.run(merge_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if res.returncode == 0 and os.path.exists(temp_out) and os.path.getsize(temp_out) > 1000:
                        try: os.remove(target_video)
                        except: pass
                        try: os.remove(audio_path)
                        except: pass
                        os.replace(temp_out, target_video)
                        log("[SUCCESS] Audio track merged cleanly via FFmpeg.")
                elif has_audio and audio_files:
                    for af in audio_files:
                        try: os.remove(os.path.join(base_path, af))
                        except: pass
        except Exception as emux:
            log(f"[WARN] Audio mux verification notice: {str(emux)}")

        file_size = os.path.getsize(target_video) if os.path.exists(target_video) else 0

        if download_success and file_size > 20480:
            size_mb = round(file_size/(1024*1024), 2)
            log(f"\n[DOWNLOAD COMPLETE] File saved: {target_video} ({size_mb} MB)")
            tg_ok = False
            tg_err = ""
            if tg_config.get("enabled"):
                tg_ok, tg_err = upload_to_telegram(
                    target_video,
                    caption=f"🎥 {title} ({quality}p • {size_mb} MB)",
                    queue_item=queue_item
                )
            with state_lock:
                dl_state["file_progress"] = 100.0
                dl_state["overall_progress"] = 100.0
                dl_state["completed_items"] = 1
                if queue_item is not None:
                    queue_item["status"] = "completed"
                    queue_item["progress"] = 100.0
                    queue_item["speed"] = "TG Sent" if tg_ok else "Done"
                    queue_item["eta"] = "00:00:00"
                    queue_item["file_size_mb"] = size_mb
                    queue_item["tg_uploaded"] = tg_ok
                    if tg_config.get("enabled") and not tg_ok and tg_err:
                        queue_item["error"] = f"Saved locally; TG failed: {tg_err[:80]}"
        else:
            with state_lock:
                if queue_item is None:
                    dl_state["file_progress"] = 0.0
                    dl_state["overall_progress"] = 0.0
                if queue_item is not None:
                    if _is_skipped():
                        queue_item["status"] = "skipped"
                        queue_item["error"] = "Skipped by user"
                    elif _is_cancelled():
                        queue_item["status"] = "cancelled"
                        queue_item["error"] = "Cancelled by user"
                    else:
                        queue_item["status"] = "failed"
                        err_detail = last_error_line[:110] if last_error_line else f"Exit {getattr(process, 'returncode', '?')}, size={file_size}B"
                        queue_item["error"] = err_detail
            if _is_cancelled():
                log(f"\n[DOWNLOAD CANCELLED] {title} aborted by user.")
            elif _is_skipped():
                log(f"\n[DOWNLOAD SKIPPED] Skipped {title}.")
            elif file_size <= 20480:
                log(f"\n[DOWNLOAD FAILED] {title}: Valid video file nahi ban saki (Size: {file_size} bytes).")
                if not sig_key_url:
                    log("[REASON] Sabhi segments ne '403 Forbidden' return kiya ya stream error aaya.")
                else:
                    log("[REASON] Max refresh attempts exhausted. Naya get-signature-key link paste karo.")
            else:
                log(f"\n[DOWNLOAD FAILED] {title}: Engine returned code {process.returncode}")

    except Exception as e:
        log(f"[FATAL DIRECT ENGINE ERROR] {str(e)}")
        log(traceback.format_exc())
        if queue_item is not None:
            with state_lock:
                queue_item["status"] = "failed"
                queue_item["error"] = str(e)[:120]
    finally:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if queue_item is not None:
            queue_item["pid"] = None
            with ext_queue_lock:
                any_active = any(it["status"] in ("downloading", "uploading") for it in ext_queue if it is not queue_item)
            with state_lock:
                dl_state["is_downloading"] = any_active
        else:
            with state_lock:
                dl_state["is_downloading"] = False
                if not dl_state["cancel_requested"] and dl_state["file_progress"] >= 99.0:
                    dl_state["overall_progress"] = 100.0
        log(f"\n[TASK FINISHED] {title}")

# --- Concurrent Extension Queue Pool & API ---
def _run_ext_item(item):
    try:
        orchestrator_single(item["payload"], queue_item=item)
    finally:
        dispatch_ext_queue()

def dispatch_ext_queue():
    to_start = []
    with ext_queue_lock:
        active_cnt = sum(1 for it in ext_queue if it["status"] in ("downloading", "uploading"))
        for it in ext_queue:
            if active_cnt >= ext_max_concurrent:
                break
            if it["status"] == "queued":
                it["status"] = "downloading"
                it["cancel_requested"] = False
                it["skip_requested"] = False
                it["is_paused"] = False
                it["pid"] = None
                active_cnt += 1
                to_start.append(it)
    for it in to_start:
        threading.Thread(target=_run_ext_item, args=(it,), daemon=True).start()

def start_ext_worker_if_needed():
    dispatch_ext_queue()

@app.route('/api/ext/ping', methods=['GET'])
def ext_ping():
    with state_lock:
        is_dl = dl_state["is_downloading"]
        is_paused = dl_state["is_paused"]
    with ext_queue_lock:
        q_len = len(ext_queue)
    return jsonify({
        "status": "ok",
        "engine": "PW Pro Ultra Engine",
        "is_downloading": is_dl,
        "is_paused": is_paused,
        "default_path": default_ext_base_path,
        "queue_count": q_len
    })

@app.route('/api/ext/select_folder', methods=['GET', 'POST'])
def ext_select_folder():
    global default_ext_base_path
    req_data = request.get_json(silent=True) or {}
    manual_folder = (req_data.get("folder") or "").strip()
    if manual_folder:
        default_ext_base_path = os.path.normpath(manual_folder)
        os.makedirs(default_ext_base_path, exist_ok=True)
        return jsonify({"folder": default_ext_base_path, "default_path": default_ext_base_path})
    if not has_gui_display():
        os.makedirs(default_ext_base_path, exist_ok=True)
        return jsonify({"folder": default_ext_base_path, "default_path": default_ext_base_path, "headless": True})
    root = tk.Tk()
    root.attributes("-topmost", True)
    root.withdraw()
    folder_path = filedialog.askdirectory(title="Select Extension Download Folder")
    root.destroy()
    if folder_path:
        default_ext_base_path = os.path.normpath(folder_path)
    return jsonify({"folder": default_ext_base_path if folder_path else "", "default_path": default_ext_base_path})

# --- Telegram MTProto Uploader (API_ID + API_HASH + BOT_TOKEN) ---
def _probe_video_for_tg(file_path):
    duration, width, height = 0, 0, 0
    thumb_path = None
    ffmpeg_bin = resolve_tool("ffmpeg")
    ffprobe_bin = resolve_tool("ffprobe")
    try:
        if os.path.exists(ffprobe_bin) or shutil.which("ffprobe"):
            res = subprocess.run(
                [ffprobe_bin, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", file_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15
            )
            if res.returncode == 0 and res.stdout:
                info = json.loads(res.stdout)
                duration = int(float((info.get("format") or {}).get("duration") or 0))
                for st in info.get("streams") or []:
                    if st.get("codec_type") == "video":
                        width = int(st.get("width") or 0)
                        height = int(st.get("height") or 0)
                        break
        elif os.path.exists(ffmpeg_bin) or shutil.which("ffmpeg"):
            res = subprocess.run([ffmpeg_bin, "-i", file_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
            dm = re.search(r'Duration:\s*(\d+):(\d+):(\d+)', res.stderr)
            if dm:
                duration = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + int(dm.group(3))
            rm = re.search(r'Video:.*?(\d{3,4})x(\d{3,4})', res.stderr)
            if rm:
                width, height = int(rm.group(1)), int(rm.group(2))
        if os.path.exists(ffmpeg_bin) or shutil.which("ffmpeg"):
            cand_thumb = file_path + ".tgthumb.jpg"
            seek = "00:00:05" if duration > 8 else "00:00:01"
            subprocess.run(
                [ffmpeg_bin, "-y", "-ss", seek, "-i", file_path, "-vframes", "1", "-q:v", "4", cand_thumb],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15
            )
            if os.path.exists(cand_thumb) and os.path.getsize(cand_thumb) > 500:
                thumb_path = cand_thumb
    except Exception:
        pass
    return duration, width, height, thumb_path

def upload_to_telegram(file_path, caption="", queue_item=None):
    api_id = str(tg_config.get("api_id") or "").strip()
    api_hash = str(tg_config.get("api_hash") or "").strip()
    bot_token = str(tg_config.get("bot_token") or "").strip()
    chat_raw = str(tg_config.get("chat_id") or "").strip()

    if not (api_id and api_hash and bot_token and chat_raw):
        log("[TG SKIP] Telegram credentials incomplete (API_ID / API_HASH / BOT_TOKEN / CHAT_ID).")
        return False, "Incomplete Telegram config"

    try:
        target_chat = int(chat_raw) if chat_raw.lstrip("-").isdigit() else chat_raw
    except Exception:
        target_chat = chat_raw

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        from pyrogram import Client
    except Exception as imp_err:
        msg = f"Pyrogram/Pyrofork missing: {imp_err}. Run: pip install pyrofork tgcrypto"
        log(f"[TG ERROR] {msg}")
        return False, msg

    ext_lower = os.path.splitext(file_path)[1].lower()
    is_video = ext_lower in (".mp4", ".mkv", ".webm", ".mov")
    duration, width, height, thumb_path = _probe_video_for_tg(file_path) if is_video else (0, 0, 0, None)

    log(f"[TG UPLOAD] Uploading to Telegram ({target_chat}): {os.path.basename(file_path)}")
    with state_lock:
        dl_state["file_progress"] = 0.0
        dl_state["speed"] = "TG Uploading..."
        dl_state["eta"] = "Calculating..."
        if queue_item is not None:
            queue_item["status"] = "uploading"
            queue_item["progress"] = 0.0
            queue_item["speed"] = "TG Uploading..."

    t_start = time.time()
    last_upd = [0.0]

    async def _do_upload():
        def prog_cb(current, total):
            now = time.time()
            if total <= 0:
                return
            if now - last_upd[0] < 0.4 and current < total:
                return
            last_upd[0] = now
            pct = round((current / total) * 100.0, 1)
            elapsed = max(0.1, now - t_start)
            bps = current / elapsed
            spd = f"{round(bps / (1024 * 1024), 2)} MB/s" if bps >= 1048576 else f"{round(bps / 1024, 1)} KB/s"
            eta_s = format_time((total - current) / bps) if bps > 0 else "00:00:00"
            with state_lock:
                dl_state["file_progress"] = pct
                dl_state["overall_progress"] = pct
                dl_state["speed"] = f"TG {spd}"
                dl_state["eta"] = eta_s
                if queue_item is not None:
                    queue_item["progress"] = pct
                    queue_item["speed"] = f"TG {spd}"
                    queue_item["eta"] = eta_s

        async with Client(
            f"pw_pro_{uuid.uuid4().hex[:6]}",
            api_id=int(api_id),
            api_hash=api_hash,
            bot_token=bot_token,
            in_memory=True,
        ) as tg_app:
            if is_video:
                await tg_app.send_video(
                    chat_id=target_chat,
                    video=file_path,
                    caption=caption[:1024],
                    duration=duration,
                    width=width,
                    height=height,
                    thumb=thumb_path,
                    supports_streaming=True,
                    progress=prog_cb,
                )
            else:
                await tg_app.send_document(
                    chat_id=target_chat,
                    document=file_path,
                    caption=caption[:1024],
                    progress=prog_cb,
                )

    try:
        loop.run_until_complete(_do_upload())
        log(f"[TG SUCCESS] Uploaded to Telegram: {os.path.basename(file_path)}")
        if tg_config.get("delete_after_upload"):
            try:
                os.remove(file_path)
                log(f"[CLEANUP] Deleted local file after TG upload: {os.path.basename(file_path)}")
            except Exception:
                pass
        return True, ""
    except Exception as e_tg:
        err_msg = str(e_tg)
        log(f"[TG ERROR] Upload failed: {err_msg}")
        return False, err_msg
    finally:
        if thumb_path and os.path.exists(thumb_path):
            try: os.remove(thumb_path)
            except Exception: pass
        try:
            loop.close()
        except Exception:
            pass

@app.route('/api/tg/config', methods=['GET', 'POST'])
def api_tg_config():
    global tg_config
    if request.method == 'POST':
        data = request.json or {}
        if "enabled" in data: tg_config["enabled"] = bool(data["enabled"])
        if "api_id" in data: tg_config["api_id"] = str(data["api_id"]).strip()
        if "api_hash" in data: tg_config["api_hash"] = str(data["api_hash"]).strip()
        if "bot_token" in data: tg_config["bot_token"] = str(data["bot_token"]).strip()
        if "chat_id" in data: tg_config["chat_id"] = str(data["chat_id"]).strip()
        if "delete_after_upload" in data: tg_config["delete_after_upload"] = bool(data["delete_after_upload"])
        save_tg_config()
    return jsonify({"status": "ok", "config": tg_config})

@app.route('/api/tg/test', methods=['POST'])
def api_tg_test():
    data = request.json or {}
    api_id = str(data.get("api_id") or tg_config.get("api_id") or "").strip()
    api_hash = str(data.get("api_hash") or tg_config.get("api_hash") or "").strip()
    bot_token = str(data.get("bot_token") or tg_config.get("bot_token") or "").strip()
    chat_raw = str(data.get("chat_id") or tg_config.get("chat_id") or "").strip()
    if not (api_id and api_hash and bot_token):
        return jsonify({"status": "error", "message": "API_ID, API_HASH, and BOT_TOKEN are required"}), 400
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        from pyrogram import Client
        async def _check():
            async with Client(f"pw_test_{uuid.uuid4().hex[:6]}", api_id=int(api_id), api_hash=api_hash, bot_token=bot_token, in_memory=True) as app_t:
                me = await app_t.get_me()
                sent_ok = False
                if chat_raw:
                    tc = int(chat_raw) if chat_raw.lstrip("-").isdigit() else chat_raw
                    await app_t.send_message(tc, "✅ PW Pro Engine connected! Videos will auto-upload here.")
                    sent_ok = True
                return me.username, sent_ok
        bot_user, sent_ok = loop.run_until_complete(_check())
        loop.close()
        return jsonify({"status": "ok", "bot": f"@{bot_user}", "message_sent": sent_ok})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400

@app.route('/api/ext/queue', methods=['GET'])
def ext_get_queue():
    with ext_queue_lock:
        items_copy = [
            {k: v for k, v in it.items() if k != "payload"}
            for it in ext_queue
        ]
    with state_lock:
        engine = {
            "is_downloading": dl_state["is_downloading"],
            "is_paused": dl_state["is_paused"],
            "current_file": dl_state.get("current_file", ""),
            "file_progress": dl_state["file_progress"],
            "speed": dl_state["speed"],
            "eta": dl_state["eta"],
            "elapsed": dl_state["elapsed"],
            "last_logs": dl_state["logs"][-12:]
        }
    return jsonify({
        "status": "ok",
        "os": os.name,
        "headless": not has_gui_display(),
        "default_path": default_ext_base_path,
        "max_concurrent": ext_max_concurrent,
        "engine": engine,
        "queue": items_copy
    })

@app.route('/api/ext/concurrency', methods=['GET', 'POST'])
def ext_concurrency():
    global ext_max_concurrent
    if request.method == 'POST':
        data = request.json or {}
        try:
            val = int(data.get("max_concurrent", 3))
            ext_max_concurrent = max(1, min(5, val))
        except Exception:
            pass
        dispatch_ext_queue()
    return jsonify({"status": "ok", "max_concurrent": ext_max_concurrent})

@app.route('/api/ext/enqueue', methods=['POST'])
def ext_enqueue():
    global default_ext_base_path
    data = request.json or {}
    raw_items = data.get("items") if isinstance(data.get("items"), list) else [data]
    added = []
    for raw in raw_items:
        url = (raw.get("url") or "").strip()
        if not url:
            continue
        base_path = sanitize_base_path(raw.get("basePath"))
        if base_path:
            default_ext_base_path = base_path
        payload = {
            "url": url,
            "title": (raw.get("title") or "").strip(),
            "quality": str(raw.get("quality") or "720"),
            "format": (raw.get("format") or "mp4").lower(),
            "headerMode": (raw.get("headerMode") or "clean").lower(),
            "origin": (raw.get("origin") or "").strip(),
            "referer": (raw.get("referer") or "").strip(),
            "userAgent": (raw.get("userAgent") or "").strip(),
            "cookie": (raw.get("cookie") or "").strip(),
            "key": (raw.get("key") or "").strip(),
            "basePath": base_path,
            "threads": int(raw.get("threads") or 64),
            "retries": int(raw.get("retries") or 10)
        }
        q_item = {
            "id": str(uuid.uuid4())[:8],
            "url": url,
            "title": payload["title"] or os.path.splitext(os.path.basename(url.split("?")[0].rstrip("/")))[0] or "Video",
            "quality": payload["quality"],
            "format": payload["format"],
            "headerMode": payload["headerMode"],
            "key": payload["key"],
            "basePath": base_path,
            "status": "queued",
            "progress": 0.0,
            "speed": "Queued",
            "eta": "--:--:--",
            "elapsed": "00:00:00",
            "file_size_mb": 0.0,
            "error": "",
            "created_at": time.time(),
            "payload": payload
        }
        with ext_queue_lock:
            ext_queue.append(q_item)
        added.append({k: v for k, v in q_item.items() if k != "payload"})

    if not added:
        return jsonify({"status": "error", "message": "No valid URL provided"}), 400

    start_ext_worker_if_needed()
    return jsonify({"status": "queued", "added": added, "count": len(added)})

@app.route('/api/ext/queue/action', methods=['POST'])
def ext_queue_action():
    data = request.json or {}
    action = (data.get("action") or "").lower()
    item_id = data.get("id")

    if action in ("pause", "resume", "toggle_pause"):
        target_items = []
        with ext_queue_lock:
            for it in ext_queue:
                if it["status"] == "downloading" and (not item_id or it["id"] == item_id):
                    if action == "pause":
                        it["is_paused"] = True
                    elif action == "resume":
                        it["is_paused"] = False
                    else:
                        it["is_paused"] = not bool(it.get("is_paused"))
                    target_items.append((it.get("pid"), it["is_paused"]))
        for pid, paused in target_items:
            if pid:
                if paused: suspend_process(pid)
                else: resume_process(pid)
        if not item_id:
            with state_lock:
                dl_state["is_paused"] = (action == "pause") or (action == "toggle_pause" and not dl_state["is_paused"])
        return jsonify({"status": "ok", "is_paused": dl_state["is_paused"]})

    if action == "skip":
        pids = []
        with ext_queue_lock:
            for it in ext_queue:
                if it["status"] == "downloading" and (not item_id or it["id"] == item_id):
                    it["skip_requested"] = True
                    it["is_paused"] = False
                    if it.get("pid"):
                        pids.append(it["pid"])
                    if not item_id:
                        break
        for pid in pids:
            resume_process(pid)
            kill_process(pid)
        return jsonify({"status": "skipped"})

    if action == "cancel":
        pids = []
        with ext_queue_lock:
            for it in ext_queue:
                if it["status"] == "downloading":
                    it["cancel_requested"] = True
                    it["is_paused"] = False
                    if it.get("pid"):
                        pids.append(it["pid"])
                elif it["status"] == "queued":
                    it["status"] = "cancelled"
                    it["error"] = "Cancelled by user"
        for pid in pids:
            resume_process(pid)
            kill_process(pid)
        with state_lock:
            dl_state["is_paused"] = False
        return jsonify({"status": "cancelled"})

    if action == "remove" and item_id:
        kill_pid = None
        with ext_queue_lock:
            for idx, it in enumerate(ext_queue):
                if it["id"] == item_id:
                    if it["status"] in ("downloading", "uploading"):
                        it["cancel_requested"] = True
                        it["is_paused"] = False
                        kill_pid = it.get("pid")
                    else:
                        ext_queue.pop(idx)
                    break
        if kill_pid:
            resume_process(kill_pid)
            kill_process(kill_pid)
        return jsonify({"status": "removed"})

    if action == "retry" and item_id:
        with ext_queue_lock:
            for it in ext_queue:
                if it["id"] == item_id and it["status"] in ("failed", "cancelled", "skipped"):
                    it["status"] = "queued"
                    it["progress"] = 0.0
                    it["speed"] = "Queued"
                    it["eta"] = "--:--:--"
                    it["error"] = ""
                    it["cancel_requested"] = False
                    it["skip_requested"] = False
                    it["is_paused"] = False
                    break
        dispatch_ext_queue()
        return jsonify({"status": "requeued"})

    if action == "clear_done":
        with ext_queue_lock:
            ext_queue[:] = [it for it in ext_queue if it["status"] in ("queued", "downloading", "uploading")]
        return jsonify({"status": "cleared"})

    return jsonify({"status": "error", "message": "Unknown action"}), 400

@app.route('/download_single', methods=['POST'])
def download_single():
    if dl_state["is_downloading"]: return jsonify({"status": "already_running"}), 400
    req_data = request.json or {}
    if not req_data.get('url'): return jsonify({"status": "error", "message": "No URL provided"}), 400
    threading.Thread(target=orchestrator_single, args=(req_data,)).start()
    return jsonify({"status": "started"})

@app.route('/download', methods=['POST'])
def download():
    if dl_state["is_downloading"]: return jsonify({"status": "already_running"}), 400
    threading.Thread(target=orchestrator, args=(request.json,)).start()
    return jsonify({"status": "started"})

@app.route('/export_txt', methods=['POST'])
def export_txt():
    data = request.json or {}
    items = data.get('items', [])
    fmt = data.get('format', 'colon')
    pdf_mode = data.get('pdf_mode', 'drago')
    lines = []
    for idx, it in enumerate(items):
        title = (it.get('title') or 'Item').replace('\r', ' ').replace('\n', ' ').strip()
        url = it.get('url', '')
        if it.get('type') == 'note' and pdf_mode == 'drago':
            if not url.startswith('https://dragoapi.vercel.app/pdf/'):
                url = f"https://dragoapi.vercel.app/pdf/{url}"
        if fmt == 'colon': lines.append(f"{title}:{url}")
        elif fmt == 'star': lines.append(f"{title}*{url}")
        elif fmt == 'raw': lines.append(url)
        elif fmt == 'dash': lines.append(f"{title} - {url}")
        elif fmt == 'numbered': lines.append(f"{idx + 1}. {title}: {url}")
        else: lines.append(f"{title}:{url}")
    return jsonify({"status": "success", "content": "\n".join(lines), "count": len(lines)})

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug_mode, use_reloader=False, threaded=True)