"""Standalone PW Pro Telegram Bot Engine.
Receives video download tasks directly from the Chrome Extension via Telegram Bot API
(no Flask server, no cloudflared/ngrok tunnel needed) or via /dl commands in Telegram,
downloads concurrently with N_m3u8DL-RE / parallel HTTP Range, and uploads up to 2GB
streamable videos directly to Telegram via Pyrogram/Pyrofork MTProto.
"""
import os
import sys
import re
import json
import time
import uuid
import shutil
import asyncio
import threading
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

APP_DIR = os.path.dirname(os.path.abspath(__file__))
TG_CONFIG_PATH = os.path.join(APP_DIR, "tg_config.json")
STATE_PATH = os.path.join(APP_DIR, "tg_bot_state.json")
WORK_DIR = "/content/PW_Downloads" if os.path.exists("/content") else os.path.join(os.path.expanduser("~"), "Downloads", "PW_Bot_Downloads")
os.makedirs(WORK_DIR, exist_ok=True)


def load_credentials():
    cfg = {
        "api_id": "",
        "api_hash": "",
        "bot_token": "",
        "chat_id": "",
        "max_concurrent": 3,
        "delete_after_upload": True,
    }
    if os.path.exists(TG_CONFIG_PATH):
        try:
            with open(TG_CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict):
                    cfg.update({k: v for k, v in saved.items() if v not in (None, "")})
        except Exception:
            pass
    if os.environ.get("TG_API_ID"): cfg["api_id"] = os.environ["TG_API_ID"].strip()
    if os.environ.get("TG_API_HASH"): cfg["api_hash"] = os.environ["TG_API_HASH"].strip()
    if os.environ.get("TG_BOT_TOKEN"): cfg["bot_token"] = os.environ["TG_BOT_TOKEN"].strip()
    if os.environ.get("TG_CHAT_ID"): cfg["chat_id"] = os.environ["TG_CHAT_ID"].strip()
    if os.environ.get("TG_MAX_CONCURRENT"):
        try: cfg["max_concurrent"] = max(1, min(5, int(os.environ["TG_MAX_CONCURRENT"])))
        except Exception: pass
    if os.environ.get("TG_DELETE_AFTER_UPLOAD") is not None:
        cfg["delete_after_upload"] = os.environ["TG_DELETE_AFTER_UPLOAD"].strip().lower() in ("1", "true", "yes")

    if not (cfg["api_id"] and cfg["api_hash"] and cfg["bot_token"]) and sys.stdin.isatty():
        print("=== First-Time Telegram Bot Setup ===")
        if not cfg["api_id"]:
            cfg["api_id"] = input("Enter TG_API_ID: ").strip()
        if not cfg["api_hash"]:
            cfg["api_hash"] = input("Enter TG_API_HASH: ").strip()
        if not cfg["bot_token"]:
            cfg["bot_token"] = input("Enter TG_BOT_TOKEN (from @BotFather): ").strip()
        if not cfg["chat_id"]:
            cfg["chat_id"] = input("Enter TG_CHAT_ID (e.g. -1005698651119): ").strip()
        try:
            with open(TG_CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump({**cfg, "enabled": True}, f, indent=2)
            print(f"Saved credentials to {TG_CONFIG_PATH}")
        except Exception:
            pass
    return cfg


def resolve_tool(name):
    for cand in (
        os.path.join(APP_DIR, f"{name}.exe"),
        os.path.join(APP_DIR, name),
        shutil.which(name),
    ):
        if cand and os.path.exists(cand):
            return cand
    return name


_nm_caps_cache = {}


def get_nm3u8_caps(nm_path):
    if nm_path in _nm_caps_cache:
        return _nm_caps_cache[nm_path]
    caps = {"http_timeout": False, "decryption_engine": False, "realtime_decrypt": False}
    try:
        res = subprocess.run([nm_path, "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=8)
        out = res.stdout or ""
        caps["http_timeout"] = "--http-request-timeout" in out
        caps["decryption_engine"] = "--decryption-engine" in out
        caps["realtime_decrypt"] = "--mp4-real-time-decryption" in out
    except Exception:
        pass
    _nm_caps_cache[nm_path] = caps
    return caps


def format_time(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def kill_pid(pid):
    if not pid:
        return
    try:
        import psutil
        parent = psutil.Process(pid)
        for ch in parent.children(recursive=True):
            ch.kill()
        parent.kill()
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def probe_video_meta(file_path):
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
            dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+)", res.stderr)
            if dm:
                duration = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + int(dm.group(3))
            rm = re.search(r"Video:.*?(\d{3,4})x(\d{3,4})", res.stderr)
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


# Global task registry
tasks_lock = threading.Lock()
tasks = []  # list of task dicts
seen_msg_ids = set()


def load_bot_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_id": 0, "status_msg_id": None}


def save_bot_state(state):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def download_video_sync(task):
    """Downloads a single stream/MP4 task synchronously inside a worker thread."""
    payload = task["payload"]
    url = (payload.get("url") or "").strip()
    drm_key = (payload.get("key") or "").strip()
    custom_origin = (payload.get("origin") or "").strip()
    custom_referer = (payload.get("referer") or "").strip()
    custom_ua = (payload.get("userAgent") or "").strip()
    custom_cookie = (payload.get("cookie") or "").strip()
    header_mode = str(payload.get("headerMode", "clean")).lower()
    if "litestudys.site" in url.lower() and header_mode != "litestudys":
        header_mode = "litestudys"

    is_litestudys = (header_mode == "litestudys") or ("litestudys.site" in url.lower())
    site_origin = custom_origin if (header_mode == "custom" and custom_origin) else (
        "https://physicswallah.litestudys.site" if is_litestudys else "https://pw.muftukmall.in"
    )
    site_referer = custom_referer if (header_mode == "custom" and custom_referer) else (
        "https://physicswallah.litestudys.site/" if is_litestudys else "https://pw.muftukmall.in/"
    )
    refresh_headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
        "origin": site_origin,
        "referer": site_referer,
        "user-agent": (
            custom_ua if (header_mode == "custom" and custom_ua)
            else (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                if is_litestudys
                else "Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36"
            )
        ),
    }

    sig_key_url = None
    if "get-signature-key" in url or (("api-pw.muftukmall.in" in url or "litestudys.site" in url) and "get-signature" in url):
        sig_key_url = url
        try:
            s_sig = requests.Session()
            s_sig.headers.update(refresh_headers)
            sr = s_sig.get(sig_key_url, timeout=15)
            if sr.status_code == 200:
                sd = sr.json()
                if sd.get("success"):
                    url = sd.get("videoUrl") or sd.get("url") or url
                    vk = sd.get("videoKey") or ""
                    if not drm_key:
                        ik = sd.get("clearKeys") or sd.get("keys") or sd.get("key")
                        if isinstance(ik, str) and ik.strip():
                            drm_key = ik.strip()
                        elif isinstance(ik, dict) and ik:
                            k0, v0 = next(iter(ik.items()))
                            drm_key = f"{str(k0).strip()}:{str(v0).strip()}"
                    if vk and not drm_key:
                        kb = "https://physicswallah.litestudys.site" if "litestudys.site" in sig_key_url.lower() else "https://api-pw.muftukmall.in"
                        kr = s_sig.get(f"{kb}/api/videos/key?videoKey={vk}", timeout=10)
                        if kr.status_code == 200 and len(kr.content) == 16:
                            drm_key = kr.content.hex()
        except Exception as e:
            print(f"[WARN] sig resolver: {e}", flush=True)
    elif "proxy.studywithshahid.site" in url or ("?url=http" in url.lower() and "get-signature" not in url.lower()):
        m = re.search(r"[?&]url=(.+)", url, re.IGNORECASE)
        if m:
            ex = m.group(1).strip()
            if ex.startswith("http%3A") or ex.startswith("https%3A"):
                ex = urllib.parse.unquote(ex)
            cf_end = re.search(r"&(?:videoKey|subjectId|chapterId|parentId|childId)=", ex)
            if cf_end:
                ex = ex[:cf_end.start()]
            url = ex

    if not drm_key and "cloudfront.net" in url:
        um = re.search(r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/", url, re.IGNORECASE)
        if um:
            try:
                kr = requests.get(
                    f"https://api-pw.muftukmall.in/api/videos/key?videoKey={um.group(1)}",
                    headers={"origin": "https://pw.muftukmall.in", "referer": "https://pw.muftukmall.in/"},
                    timeout=10,
                )
                if kr.status_code == 200 and len(kr.content) == 16:
                    drm_key = kr.content.hex()
            except Exception:
                pass

    raw_title = (payload.get("title") or "").strip()
    if not raw_title:
        base_n = os.path.splitext(os.path.basename(url.split("?")[0].rstrip("/")) or "Video")[0]
        raw_title = base_n
    title = "".join(c for c in raw_title if c.isalnum() or c in " -_").strip() or f"Video_{task['id']}"
    format_type = (payload.get("format") or "mp4").lower()
    if format_type not in ("mp4", "mkv"):
        format_type = "mp4"
    quality = str(payload.get("quality") or "720").strip()
    threads = str(payload.get("threads") or "64")

    unique_title = f"{title}_{task['id']}"
    task["title"] = title
    task["status"] = "downloading"
    task["progress"] = 0.0
    task["speed"] = "Connecting..."

    url_path_lower = url.split("?")[0].lower()
    is_direct_prog = url_path_lower.endswith((".mp4", ".mkv", ".webm", ".mov", ".pdf"))
    tmp_dir = os.path.join(WORK_DIR, f".tmp_{task['id']}")
    os.makedirs(tmp_dir, exist_ok=True)
    target_file = os.path.join(WORK_DIR, f"{unique_title}.{format_type}")
    last_err = ""
    start_t = time.time()

    try:
        if is_direct_prog:
            ext_name = os.path.splitext(url_path_lower)[1].lstrip(".") or format_type
            format_type = ext_name
            target_file = os.path.join(WORK_DIR, f"{unique_title}.{format_type}")
            hdrs = {"User-Agent": custom_ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"}
            if is_litestudys:
                hdrs["Origin"] = "https://physicswallah.litestudys.site"
                hdrs["Referer"] = "https://physicswallah.litestudys.site/"
            elif header_mode == "muftukmall":
                hdrs["Origin"] = "https://pw.muftukmall.in"
                hdrs["Referer"] = "https://pw.muftukmall.in/"
            else:
                if custom_origin: hdrs["Origin"] = custom_origin
                if custom_referer: hdrs["Referer"] = custom_referer
            if custom_cookie:
                hdrs["Cookie"] = custom_cookie

            use_parallel = False
            total_sz = 0
            try:
                pr = requests.get(url, headers={**hdrs, "Range": "bytes=0-0"}, stream=True, timeout=15, allow_redirects=True)
                if pr.status_code == 206:
                    m_cr = re.search(r"/(\d+)", pr.headers.get("Content-Range", ""))
                    if m_cr:
                        total_sz = int(m_cr.group(1))
                        use_parallel = total_sz >= 2 * 1024 * 1024
                elif pr.status_code == 200:
                    total_sz = int(pr.headers.get("content-length", 0))
                    use_parallel = (pr.headers.get("accept-ranges", "").lower() == "bytes") and total_sz >= 2 * 1024 * 1024
                pr.close()
            except Exception:
                use_parallel = False

            if use_parallel and total_sz > 0:
                num_parts = 10
                part_sz = total_sz // num_parts
                ranges = [(i * part_sz, (total_sz - 1) if i == num_parts - 1 else ((i + 1) * part_sz - 1)) for i in range(num_parts)]
                with open(target_file, "wb") as f_init:
                    f_init.truncate(total_sz)
                dl_b = {"n": 0}
                b_lock = threading.Lock()
                f_lock = threading.Lock()
                t_last = [time.time()]
                b_last = [0]

                def _part(rs, re_):
                    rr = requests.get(url, headers={**hdrs, "Range": f"bytes={rs}-{re_}"}, stream=True, timeout=30)
                    if rr.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {rr.status_code}")
                    pos = rs
                    for ch in rr.iter_content(chunk_size=524288):
                        if task.get("cancel"):
                            return
                        if not ch:
                            continue
                        with f_lock:
                            with open(target_file, "r+b") as fw:
                                fw.seek(pos)
                                fw.write(ch)
                        pos += len(ch)
                        with b_lock:
                            dl_b["n"] += len(ch)
                            now_t = time.time()
                            if now_t - t_last[0] >= 0.4:
                                bps = (dl_b["n"] - b_last[0]) / max(0.05, now_t - t_last[0])
                                task["progress"] = round(min(100.0, (dl_b["n"] / total_sz) * 100.0), 1)
                                task["speed"] = f"{round(bps / 1048576, 2)} MB/s" if bps >= 1048576 else f"{round(bps / 1024, 1)} KB/s"
                                task["eta"] = format_time((total_sz - dl_b["n"]) / bps) if bps > 0 else "--:--:--"
                                t_last[0] = now_t
                                b_last[0] = dl_b["n"]

                try:
                    with ThreadPoolExecutor(max_workers=num_parts) as pool:
                        for fut in as_completed([pool.submit(_part, rs, re_) for rs, re_ in ranges]):
                            fut.result()
                except Exception as e_p:
                    last_err = str(e_p)
                    use_parallel = False

            if not use_parallel:
                r = requests.get(url, headers=hdrs, stream=True, timeout=30, allow_redirects=True)
                if r.status_code != 200:
                    raise RuntimeError(f"Direct HTTP {r.status_code}")
                total_sz = int(r.headers.get("content-length", 0))
                dl_sz = 0
                t_last = time.time()
                b_last = 0
                with open(target_file, "wb") as fw:
                    for ch in r.iter_content(chunk_size=1048576):
                        if task.get("cancel"):
                            break
                        if ch:
                            fw.write(ch)
                            dl_sz += len(ch)
                            now_t = time.time()
                            if now_t - t_last >= 0.4 and total_sz > 0:
                                bps = (dl_sz - b_last) / max(0.05, now_t - t_last)
                                task["progress"] = round((dl_sz / total_sz) * 100.0, 1)
                                task["speed"] = f"{round(bps / 1048576, 2)} MB/s" if bps >= 1048576 else f"{round(bps / 1024, 1)} KB/s"
                                task["eta"] = format_time((total_sz - dl_sz) / bps) if bps > 0 else "--:--:--"
                                t_last = now_t
                                b_last = dl_sz
        else:
            ffmpeg_path = resolve_tool("ffmpeg")
            mp4decrypt_path = resolve_tool("mp4decrypt")
            nm_path = resolve_tool("N_m3u8DL-RE")
            caps = get_nm3u8_caps(nm_path)

            cmd = [
                nm_path, url,
                "-M", f"format={format_type}",
                "-mt",
                "--thread-count", threads,
                "--download-retry-count", "5",
                "--no-log",
                "--check-segments-count", "false",
                "--append-url-params",
                "--tmp-dir", tmp_dir,
                "--save-dir", WORK_DIR,
                "--save-name", unique_title,
            ]
            if caps.get("http_timeout"):
                cmd.extend(["--http-request-timeout", "15"])
            if header_mode == "muftukmall":
                cmd.extend([
                    "-H", "User-Agent: Mozilla/5.0 (Linux; Android 15; CPH2569 Build/AP3A.240617.008; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/157.0.8103.50 Mobile Safari/537.36",
                    "-H", "Origin: https://pw.muftukmall.in",
                    "-H", "Referer: https://pw.muftukmall.in/",
                ])
            elif header_mode == "litestudys":
                cmd.extend([
                    "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "-H", "Origin: https://physicswallah.litestudys.site",
                    "-H", "Referer: https://physicswallah.litestudys.site/",
                ])
            else:
                cmd.extend(["-H", f"User-Agent: {custom_ua or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36'}"])
                if custom_origin and ("cloudfront.net" not in url.lower() or header_mode == "custom"):
                    cmd.extend(["-H", f"Origin: {custom_origin}"])
                if custom_referer and ("cloudfront.net" not in url.lower() or header_mode == "custom"):
                    cmd.extend(["-H", f"Referer: {custom_referer}"])
            if custom_cookie:
                cmd.extend(["-H", f"Cookie: {custom_cookie}"])

            cmd.extend(["--select-video", "for=best" if quality.lower() == "best" else f"res=.*{quality}.*:for=best"])
            cmd.extend(["--select-audio", "for=best"])
            if os.path.exists(ffmpeg_path):
                cmd.extend(["--ffmpeg-binary-path", ffmpeg_path])
            if os.path.exists(mp4decrypt_path):
                cmd.extend(["--decryption-binary-path", mp4decrypt_path])
            elif drm_key and ":" in drm_key and not shutil.which("mp4decrypt") and caps.get("decryption_engine"):
                cmd.extend(["--decryption-engine", "FFMPEG"])
            if drm_key:
                if ":" in drm_key:
                    if caps.get("realtime_decrypt"):
                        cmd.append("--mp4-real-time-decryption")
                    cmd.extend(["--key", drm_key])
                else:
                    cmd.extend(["--custom-hls-key", drm_key])

            nm_env = os.environ.copy()
            nm_env.pop("DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", None)

            fb_used = False
            skip_ref_once = False
            for rnd in range(10):
                if task.get("cancel"):
                    break
                if rnd > 0 and not skip_ref_once:
                    if not sig_key_url:
                        break
                    rr = requests.get(sig_key_url, headers=refresh_headers, timeout=15)
                    if rr.status_code == 200 and rr.json().get("success"):
                        nu = rr.json().get("videoUrl") or ""
                        if nu:
                            cmd[1] = nu
                        else:
                            break
                    else:
                        break
                    time.sleep(1.5)

                skip_ref_once = False
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=8192, env=nm_env)
                task["pid"] = proc.pid
                rem = ""
                has_403 = False
                no_stream = False
                vid_p, aud_p, seen_a = 0.0, 0.0, False

                while True:
                    if task.get("cancel"):
                        kill_pid(proc.pid)
                        break
                    ch = proc.stdout.read(1024)
                    if not ch and proc.poll() is not None:
                        break
                    if not ch:
                        time.sleep(0.02)
                        continue
                    parts = re.split(r"[\r\n]+", rem + ch)
                    rem = parts.pop()
                    for cl in parts:
                        cl = cl.strip()
                        if not cl:
                            continue
                        cl_l = cl.lower()
                        if "403" in cl or "forbidden" in cl_l:
                            has_403 = True
                        if any(k in cl_l for k in ("no stream", "not match", "selected 0", "0 stream", "nothing selected")):
                            no_stream = True
                        if any(k in cl_l for k in ("error", "fail", "403", "404", "exception")):
                            last_err = cl
                        pm = re.search(r"(\d{1,3}(?:\.\d{1,2})?)%", cl)
                        sm = re.search(r"(\d+(?:\.\d+)?\s*[KMGT]?Bps)", cl, re.IGNORECASE)
                        tm = re.findall(r"\d{2}:\d{2}:\d{2}", cl)
                        if pm:
                            v = max(0.0, min(100.0, float(pm.group(1))))
                            if any(k in cl_l for k in ("aud", "audio", "aac", "opus", "m4a")):
                                seen_a = True
                                aud_p = max(aud_p, v)
                            else:
                                vid_p = max(vid_p, v)
                            task["progress"] = round((vid_p * 0.88 + aud_p * 0.12) if seen_a else vid_p, 1)
                        if sm:
                            task["speed"] = sm.group(1)
                        if len(tm) > 1:
                            task["eta"] = tm[-1]
                        task["elapsed"] = format_time(time.time() - start_t)
                proc.wait()
                task["pid"] = None

                sz = os.path.getsize(target_file) if os.path.exists(target_file) else 0
                if task.get("cancel"):
                    break
                if proc.returncode == 0 and sz > 20480:
                    break
                if not fb_used and quality.lower() != "best" and (no_stream or (not has_403 and sz == 0)):
                    fb_used = True
                    sv_i = cmd.index("--select-video")
                    cmd[sv_i + 1] = "for=worst" if quality in ("240", "360") else "for=best"
                    skip_ref_once = True
                    continue
                if has_403 and sig_key_url:
                    continue
                if not last_err:
                    last_err = f"Exit code {proc.returncode}"
                break

        if task.get("cancel"):
            task["status"] = "cancelled"
            task["error"] = "Cancelled"
            return None

        if os.path.exists(target_file) and os.path.getsize(target_file) > 10240:
            task["file_size_mb"] = round(os.path.getsize(target_file) / 1048576, 2)
            return target_file

        task["status"] = "failed"
        task["error"] = (last_err or "Download failed (0B)")[:100]
        return None
    except Exception as e:
        task["status"] = "failed"
        task["error"] = str(e)[:100]
        return None
    finally:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def run_tg_bot():
    cfg = load_credentials()
    if not (cfg["api_id"] and cfg["api_hash"] and cfg["bot_token"]):
        raise SystemExit("Missing TG_API_ID / TG_API_HASH / TG_BOT_TOKEN (set env vars or tg_config.json).")

    from pyrogram import Client, filters

    chat_raw = str(cfg.get("chat_id") or "").strip()
    target_chat = (int(chat_raw) if chat_raw.lstrip("-").isdigit() else chat_raw) if chat_raw else None

    bot = Client(
        f"pw_pro_bot_{uuid.uuid4().hex[:6]}",
        api_id=int(cfg["api_id"]),
        api_hash=cfg["api_hash"],
        bot_token=cfg["bot_token"],
        in_memory=True,
    )

    state = load_bot_state()
    sem = asyncio.Semaphore(cfg["max_concurrent"])

    async def process_task(task):
        async with sem:
            if task.get("cancel"):
                task["status"] = "cancelled"
                return
            loop = asyncio.get_running_loop()
            msg_id = task.get("msg_id")
            chat_id = task.get("chat_id") or target_chat

            dl_task = loop.run_in_executor(None, download_video_sync, task)
            last_text = ""
            while not dl_task.done():
                await asyncio.sleep(2.5)
                if chat_id and msg_id:
                    txt = f"⬇️ **Downloading:** `{task['title']}`\n📊 `{task['progress']}%` | ⚡ `{task['speed']}` | ⏱ `{task['eta']}`"
                    if txt != last_text:
                        last_text = txt
                        try:
                            await bot.edit_message_text(chat_id, msg_id, txt)
                        except Exception:
                            pass

            file_path = await dl_task
            if not file_path or not os.path.exists(file_path):
                if chat_id and msg_id:
                    try:
                        await bot.edit_message_text(chat_id, msg_id, f"❌ **Failed:** `{task['title']}`\n`{task.get('error', '')}`")
                    except Exception:
                        pass
                return

            # Upload to Telegram
            task["status"] = "uploading"
            task["progress"] = 0.0
            task["speed"] = "TG Uploading..."
            ext_l = os.path.splitext(file_path)[1].lower()
            is_vid = ext_l in (".mp4", ".mkv", ".webm", ".mov")
            dur, w, h, thumb = probe_video_meta(file_path) if is_vid else (0, 0, 0, None)

            t0 = time.time()
            last_upd = [0.0]

            async def prog_cb(cur, tot):
                now = time.time()
                if tot <= 0 or (now - last_upd[0] < 1.2 and cur < tot):
                    return
                last_upd[0] = now
                pct = round((cur / tot) * 100.0, 1)
                bps = cur / max(0.1, now - t0)
                spd = f"{round(bps / 1048576, 2)} MB/s" if bps >= 1048576 else f"{round(bps / 1024, 1)} KB/s"
                task["progress"] = pct
                task["speed"] = f"TG {spd}"
                task["eta"] = format_time((tot - cur) / bps) if bps > 0 else "00:00:00"
                if chat_id and msg_id:
                    try:
                        await bot.edit_message_text(chat_id, msg_id, f"📤 **Uploading to Telegram:** `{task['title']}`\n📊 `{pct}%` | ⚡ `{spd}`")
                    except Exception:
                        pass

            try:
                cap = f"🎥 {task['title']} ({task['payload'].get('quality', '720')}p • {task.get('file_size_mb', 0)} MB)"
                if is_vid:
                    await bot.send_video(
                        chat_id=chat_id,
                        video=file_path,
                        caption=cap[:1024],
                        duration=dur,
                        width=w,
                        height=h,
                        thumb=thumb,
                        supports_streaming=True,
                        progress=prog_cb,
                    )
                else:
                    await bot.send_document(chat_id=chat_id, document=file_path, caption=cap[:1024], progress=prog_cb)
                task["status"] = "completed"
                task["progress"] = 100.0
                task["speed"] = "TG Sent"
                task["tg_uploaded"] = True
                if msg_id:
                    try:
                        await bot.delete_messages(chat_id, msg_id)
                    except Exception:
                        pass
            except Exception as e_up:
                task["status"] = "failed"
                task["error"] = f"TG upload failed: {str(e_up)[:80]}"
                if msg_id:
                    try:
                        await bot.edit_message_text(chat_id, msg_id, f"❌ **TG Upload Error:** `{e_up}`")
                    except Exception:
                        pass
            finally:
                if thumb and os.path.exists(thumb):
                    try: os.remove(thumb)
                    except Exception: pass
                if cfg.get("delete_after_upload", True) and os.path.exists(file_path) and task["status"] == "completed":
                    try: os.remove(file_path)
                    except Exception: pass

    def enqueue_payload(payload, chat_id, msg_id=None):
        if msg_id and msg_id in seen_msg_ids:
            return
        if msg_id:
            seen_msg_ids.add(msg_id)
        t_item = {
            "id": payload.get("id") or uuid.uuid4().hex[:8],
            "title": (payload.get("title") or "Video")[:80],
            "quality": str(payload.get("quality") or "720"),
            "format": str(payload.get("format") or "mp4"),
            "headerMode": str(payload.get("headerMode") or "clean"),
            "status": "queued",
            "progress": 0.0,
            "speed": "Queued",
            "eta": "--:--:--",
            "file_size_mb": 0.0,
            "error": "",
            "tg_uploaded": False,
            "cancel": False,
            "pid": None,
            "chat_id": chat_id,
            "msg_id": msg_id,
            "payload": payload,
        }
        with tasks_lock:
            tasks.append(t_item)
            if len(tasks) > 30:
                del tasks[:-30]
        asyncio.create_task(process_task(t_item))

    async def handle_control_text(text, chat_id, msg_id):
        if not text:
            return False
        if text.startswith("#PW_TASK"):
            raw_json = text[len("#PW_TASK"):].strip()
            try:
                payload = json.loads(raw_json)
                if isinstance(payload, dict) and payload.get("url"):
                    enqueue_payload(payload, chat_id, msg_id=msg_id)
                    return True
            except Exception as e:
                print(f"[TASK PARSE ERR] {e}", flush=True)
        elif text.startswith("#PW_CANCEL"):
            target = text[len("#PW_CANCEL"):].strip()
            with tasks_lock:
                for t in tasks:
                    if target == "ALL" or t["id"] == target:
                        t["cancel"] = True
                        if t.get("pid"):
                            kill_pid(t["pid"])
                        if t["status"] == "queued":
                            t["status"] = "cancelled"
            try:
                await bot.delete_messages(chat_id, msg_id)
            except Exception:
                pass
            return True
        return False

    @bot.on_message(filters.command(["start", "help"]))
    async def cmd_start(_c, m):
        await m.reply_text(
            "🤖 **PW Pro Direct Telegram Bot Active!**\n\n"
            "• Browser Extension se **Direct TG Bot Mode** me videos seedha yahan bhejein.\n"
            "• Ya chat me `/dl <video_url>` bhej kar direct download karein.\n"
            "• `/status` — live queue dekhein | `/cancel` — sab cancel karein."
        )

    @bot.on_message(filters.command("status"))
    async def cmd_status(_c, m):
        with tasks_lock:
            snap = list(tasks[-10:])
        if not snap:
            return await m.reply_text("Queue empty hai.")
        lines = [f"• `{t['title']}` — **{t['status']}** (`{t['progress']}%` | `{t['speed']}`)" for t in snap]
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("cancel"))
    async def cmd_cancel(_c, m):
        with tasks_lock:
            for t in tasks:
                t["cancel"] = True
                if t.get("pid"): kill_pid(t["pid"])
        await m.reply_text("🛑 Sabhi active downloads cancel kar diye gaye.")

    @bot.on_message(filters.command("dl"))
    async def cmd_dl(_c, m):
        parts = (m.text or "").split(None, 1)
        if len(parts) < 2:
            return await m.reply_text("Usage: `/dl https://.../master.mpd`")
        status_m = await m.reply_text("⏳ Queued...")
        enqueue_payload({"url": parts[1].strip(), "quality": "720", "format": "mp4"}, m.chat.id, msg_id=status_m.id)

    async def poll_extension_tasks():
        if not target_chat:
            print("[WARN] TG_CHAT_ID not set — extension polling disabled (only /dl commands active).", flush=True)
            return

        # Initialize last_id from current pinned message if first run
        try:
            chat_obj = await bot.get_chat(target_chat)
            if state["last_id"] == 0 and getattr(chat_obj, "pinned_message", None):
                pm = chat_obj.pinned_message
                if (pm.text or "").startswith("#PW_TASK"):
                    state["last_id"] = max(0, pm.id - 10)
                else:
                    state["last_id"] = pm.id
                save_bot_state(state)
        except Exception as e:
            print(f"[INIT CHAT WARN] {e}", flush=True)

        last_status_push = 0.0
        last_status_sig = ""

        while True:
            try:
                probe_top = state["last_id"]
                chat_obj = await bot.get_chat(target_chat)
                pm = getattr(chat_obj, "pinned_message", None)
                if pm and pm.id > probe_top:
                    probe_top = pm.id

                # Probe sequential message IDs after last_id (handles rapid multi-clicks without pin race)
                start_id = state["last_id"] + 1
                end_id = max(probe_top, state["last_id"] + 8)
                ids = list(range(start_id, end_id + 1))
                if ids:
                    msgs = await bot.get_messages(target_chat, ids)
                    if not isinstance(msgs, list):
                        msgs = [msgs]
                    for m in msgs:
                        if not m or getattr(m, "empty", False):
                            continue
                        if m.id > state["last_id"]:
                            state["last_id"] = m.id
                            save_bot_state(state)
                        await handle_control_text(m.text or "", target_chat, m.id)

                # Periodically publish live status JSON into a pinned status message so Extension Queue tab updates!
                now = time.time()
                if now - last_status_push >= 2.5:
                    with tasks_lock:
                        q_snap = [
                            {
                                "id": t["id"],
                                "title": t["title"],
                                "quality": t["quality"],
                                "format": t["format"],
                                "headerMode": t["headerMode"],
                                "status": t["status"],
                                "progress": t["progress"],
                                "speed": t["speed"],
                                "eta": t["eta"],
                                "file_size_mb": t["file_size_mb"],
                                "error": t["error"],
                                "tg_uploaded": t["tg_uploaded"],
                            }
                            for t in tasks[-12:]
                        ]
                    sig = json.dumps(q_snap, separators=(",", ":"))
                    has_active = any(x["status"] in ("queued", "downloading", "uploading") for x in q_snap)
                    if q_snap and (sig != last_status_sig) and (has_active or last_status_sig != ""):
                        last_status_sig = sig
                        last_status_push = now
                        status_txt = f"#PW_STATUS\n{sig}"[:4000]
                        try:
                            if state.get("status_msg_id"):
                                await bot.edit_message_text(target_chat, state["status_msg_id"], status_txt)
                                if not pm or pm.id != state["status_msg_id"]:
                                    await bot.pin_chat_message(target_chat, state["status_msg_id"], disable_notification=True)
                            else:
                                sm = await bot.send_message(target_chat, status_txt)
                                state["status_msg_id"] = sm.id
                                if sm.id > state["last_id"]:
                                    state["last_id"] = sm.id
                                save_bot_state(state)
                                await bot.pin_chat_message(target_chat, sm.id, disable_notification=True)
                        except Exception:
                            try:
                                sm = await bot.send_message(target_chat, status_txt)
                                state["status_msg_id"] = sm.id
                                if sm.id > state["last_id"]:
                                    state["last_id"] = sm.id
                                save_bot_state(state)
                                await bot.pin_chat_message(target_chat, sm.id, disable_notification=True)
                            except Exception:
                                pass
            except Exception as e_poll:
                print(f"[POLL WARN] {e_poll}", flush=True)
            await asyncio.sleep(2.0)

    async with bot:
        me = await bot.get_me()
        print(f"========================================================", flush=True)
        print(f"PW Pro Direct Telegram Bot ONLINE: @{me.username}", flush=True)
        print(f"Listening on CHAT_ID: {target_chat} | Max Parallel: {cfg['max_concurrent']}", flush=True)
        print(f"No tunnel / No port needed!", flush=True)
        print(f"========================================================", flush=True)
        await poll_extension_tasks()


if __name__ == "__main__":
    main_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(main_loop)
    main_loop.run_until_complete(run_tg_bot())
