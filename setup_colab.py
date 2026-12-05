"""Automatic installer for Google Colab / Linux environments.
Installs Python packages from requirements.txt and downloads:
- ffmpeg (via apt-get)
- N_m3u8DL-RE (Linux x64)
- mp4decrypt (Bento4 Linux x64)
- cloudflared (HTTPS tunnel)
"""
import os
import stat
import shutil
import tarfile
import zipfile
import subprocess
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def run_cmd(cmd):
    print(">>", " ".join(cmd))
    subprocess.check_call(cmd)


def install_python_deps():
    req_file = os.path.join(BASE_DIR, "requirements.txt")
    if os.path.exists(req_file):
        run_cmd(["pip", "install", "-q", "-r", req_file])


def install_ffmpeg():
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        print("ffmpeg already installed.")
        return
    if shutil.which("apt-get"):
        run_cmd(["apt-get", "-qq", "update"])
        run_cmd(["apt-get", "-qq", "install", "-y", "ffmpeg", "wget", "tar", "unzip"])


def _test_binary(path, args):
    try:
        res = subprocess.run([path] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=10)
        return res.returncode == 0
    except Exception:
        return False


def _download_and_extract_nm(url, target):
    tgz_path = os.path.join(BASE_DIR, "nm_tmp.tar.gz")
    print("Downloading N_m3u8DL-RE:", url)
    r = requests.get(url, timeout=90)
    r.raise_for_status()
    with open(tgz_path, "wb") as f:
        f.write(r.content)
    with tarfile.open(tgz_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile() and os.path.basename(member.name) == "N_m3u8DL-RE":
                member.name = "N_m3u8DL-RE"
                tf.extract(member, BASE_DIR)
                break
    os.chmod(target, os.stat(target).st_mode | stat.S_IEXEC)
    os.remove(tgz_path)


def install_nm3u8dl_re():
    target = os.path.join(BASE_DIR, "N_m3u8DL-RE")
    if os.path.exists(target):
        if _test_binary(target, ["--version"]):
            print("N_m3u8DL-RE already installed and working.")
            return
        print("Existing N_m3u8DL-RE crashed/failed (--version). Replacing with Colab-compatible build...")
        try:
            os.remove(target)
        except Exception:
            pass

    # On Google Colab (.NET 9+ NativeAOT binaries > v0.2.1-beta crash with SIGSEGV -11
    # due to container cgroup /memory.max lookup), v0.2.1-beta runs cleanly.
    v021_url = "https://github.com/nilaoda/N_m3u8DL-RE/releases/download/v0.2.1-beta/N_m3u8DL-RE_Beta_linux-x64_20240828.tar.gz"
    candidates = [v021_url]
    if not os.path.exists("/content"):
        try:
            rel = requests.get("https://api.github.com/repos/nilaoda/N_m3u8DL-RE/releases/latest", timeout=10).json()
            for asset in rel.get("assets", []):
                if "linux-x64" in asset["name"].lower() and asset["name"].endswith(".tar.gz"):
                    candidates.insert(0, asset["browser_download_url"])
                    break
        except Exception:
            pass

    for url in candidates:
        try:
            _download_and_extract_nm(url, target)
            if _test_binary(target, ["--version"]):
                print("N_m3u8DL-RE verified OK!")
                return
            print("Downloaded N_m3u8DL-RE failed --version check, trying fallback...")
            if os.path.exists(target):
                os.remove(target)
        except Exception as e:
            print("Failed downloading N_m3u8DL-RE candidate:", e)

    raise RuntimeError("Could not install a working N_m3u8DL-RE binary.")


def install_mp4decrypt():
    target = os.path.join(BASE_DIR, "mp4decrypt")
    if os.path.exists(target) or shutil.which("mp4decrypt"):
        print("mp4decrypt already installed.")
        return
    url = "https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-unknown-linux.zip"
    zip_path = os.path.join(BASE_DIR, "bento4_tmp.zip")
    try:
        print("Downloading Bento4 mp4decrypt:", url)
        r = requests.get(url, timeout=90)
        r.raise_for_status()
        with open(zip_path, "wb") as f:
            f.write(r.content)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                if name.endswith("/bin/mp4decrypt") or name == "mp4decrypt":
                    with zf.open(name) as src, open(target, "wb") as dst:
                        dst.write(src.read())
                    os.chmod(target, os.stat(target).st_mode | stat.S_IEXEC)
                    break
    except Exception as e:
        print("mp4decrypt download skipped (FFMPEG fallback will be used):", e)
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)


def install_cloudflared():
    cf_bin = "/usr/local/bin/cloudflared"
    if os.path.exists(cf_bin) or shutil.which("cloudflared"):
        print("cloudflared already installed.")
        return
    url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
    print("Downloading cloudflared:", url)
    r = requests.get(url, timeout=90)
    r.raise_for_status()
    dst = cf_bin if os.access("/usr/local/bin", os.W_OK) else os.path.join(BASE_DIR, "cloudflared")
    with open(dst, "wb") as f:
        f.write(r.content)
    os.chmod(dst, os.stat(dst).st_mode | stat.S_IEXEC)


def main():
    install_python_deps()
    install_ffmpeg()
    install_nm3u8dl_re()
    install_mp4decrypt()
    install_cloudflared()
    print("All Colab/Linux dependencies installed successfully!")


if __name__ == "__main__":
    main()
