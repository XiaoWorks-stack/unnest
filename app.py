#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unnest — self-hosted batch archive extractor (web UI).

Features:
  1. Batch-extract 7z/zip/rar/tar/tar.gz/... archives
  2. Optionally delete each archive after it extracts successfully
  3. Apply a single password to the whole batch
  4. Password book: save passwords and pick one before extracting
  5. Auto-decrypt: try each saved password; reuse the first match for
     following archives, re-searching the book when it stops working
  6. Smart extract: create a wrapper folder only when an archive has
     multiple top-level entries
  7. Directory unnesting: collapse chains of single-child folders
     (A/B/file -> B/file)
"""

import os
import json
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# 解压根目录(挂载点),容器内固定为 /data
DATA_ROOT = os.environ.get("DATA_ROOT", "/data")

# 配置目录(持久化密码本等),容器内固定为 /config
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
PASSWORD_BOOK_FILE = os.path.join(CONFIG_DIR, "passwords.json")

# 7z 可执行文件名:新版 Debian 的 7zip 包提供 7zz,旧版 p7zip 提供 7z/7za
SEVENZIP_BIN = (
    shutil.which("7z")
    or shutil.which("7zz")
    or shutil.which("7za")
    or "7z"
)

# 支持的压缩格式扩展名
ARCHIVE_EXTS = {
    ".7z", ".zip", ".rar", ".tar",
    ".gz", ".bz2", ".xz",
    ".tgz", ".tbz2", ".txz",
}
# 复合扩展(如 .tar.gz)
COMPOUND_EXTS = {".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst"}

# 任务存储 { task_id: {...} }
TASKS = {}
TASKS_LOCK = threading.Lock()

# 密码本锁
PW_LOCK = threading.Lock()


# ----------------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------------

def is_archive(filename: str) -> bool:
    """判断文件是否为支持的压缩格式"""
    lower = filename.lower()
    for ce in COMPOUND_EXTS:
        if lower.endswith(ce):
            return True
    ext = Path(lower).suffix
    return ext in ARCHIVE_EXTS


def strip_archive_ext(name: str) -> str:
    """去掉压缩扩展名得到目标文件夹名(支持 .tar.gz 这类复合扩展)"""
    lower = name.lower()
    for ce in list(COMPOUND_EXTS) + [".tgz", ".tbz2", ".txz"]:
        if lower.endswith(ce):
            return name[: -len(ce)]
    return Path(name).stem


def safe_path(rel_path: str) -> Path:
    """将相对路径解析为 DATA_ROOT 下的安全绝对路径,防止目录穿越"""
    root = Path(DATA_ROOT).resolve()
    target = (root / rel_path.lstrip("/")).resolve()
    if not str(target).startswith(str(root)):
        raise ValueError("非法路径")
    return target


def is_compound_tar(name: str) -> bool:
    lower = name.lower()
    return (any(lower.endswith(ce) for ce in COMPOUND_EXTS)
            or lower.endswith((".tgz", ".tbz2", ".txz")))


# ----------------------------------------------------------------------------
# 密码本持久化
# ----------------------------------------------------------------------------

def load_passwords() -> list:
    """读取密码本,返回 [{'label':..., 'value':...}, ...]"""
    with PW_LOCK:
        try:
            with open(PASSWORD_BOOK_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        return []


def save_passwords(items: list):
    with PW_LOCK:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(PASSWORD_BOOK_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# 7z 调用核心
# ----------------------------------------------------------------------------

def _run_7z_extract(src: Path, dst: Path, password: str = "") -> tuple:
    """调用 7z 解压。返回 (returncode, log)"""
    cmd = [SEVENZIP_BIN, "x", "-y", f"-o{dst}"]
    if password:
        cmd.append(f"-p{password}")
    else:
        # 避免交互式卡死:对加密包直接报错而非等待输入
        cmd.append("-p")
    cmd.append(str(src))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        return proc.returncode, (proc.stdout + proc.stderr)
    except subprocess.TimeoutExpired:
        return 255, "解压超时(超过1小时)"


def _test_7z_password(archive: Path, password: str = "") -> bool:
    """
    用 `7z t`(测试模式)校验密码是否正确,不实际解压、速度快。
    返回 True 表示密码正确(或文件未加密)。
    """
    cmd = [SEVENZIP_BIN, "t", "-y"]
    if password:
        cmd.append(f"-p{password}")
    else:
        cmd.append("-p")
    cmd.append(str(archive))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def archive_is_encrypted(archive: Path) -> bool:
    """检测压缩包是否加密"""
    cmd = [SEVENZIP_BIN, "l", "-slt", "-p", str(archive)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        # 7z 在列出加密文件名时也加密的包会非0退出;两种情况都视为加密
        if "Encrypted = +" in proc.stdout:
            return True
        if proc.returncode != 0 and ("Wrong password" in (proc.stdout + proc.stderr)
                                     or "Cannot open" in (proc.stdout + proc.stderr)):
            return True
        return False
    except subprocess.TimeoutExpired:
        return False


def resolve_password(archive: Path, candidates: list) -> tuple:
    """
    为加密压缩包从候选密码列表中找出正确的那个。
    candidates: 已排好优先级的密码字符串列表。
    返回 (found_password_or_None, is_encrypted)。
    若文件未加密,返回 ("", False)。
    """
    if not archive_is_encrypted(archive):
        return "", False
    for pw in candidates:
        if pw and _test_7z_password(archive, pw):
            return pw, True
    return None, True


def count_top_level_entries(d: Path) -> int:
    """统计目录下一级条目数量"""
    try:
        return sum(1 for _ in os.scandir(d))
    except OSError:
        return 0


def collapse_single_chains(tmp_dir: Path) -> None:
    """
    目录解嵌(去套娃):当临时目录里只有一个文件夹,且该文件夹里也只有
    一个条目(文件或文件夹)时,就把内层内容上提一层,删掉多余的外壳。
    沿着"单文件夹→单条目"这条链一直收缩,直到:
      - 顶层有多个条目(分叉),或
      - 顶层只有一个文件(末端,不是文件夹),或
      - 顶层那个文件夹里有多个条目(到此为止,该文件夹要保留)

    例:A.zip 解出 A/B/(C.txt,D.txt)
        -> 顶层只有 A,A 里只有 B(单条目) -> 把 B 提上来,删掉 A
        -> 顶层只有 B,B 里有 C/D(多条目) -> 停止
        最终:B/(C.txt,D.txt)
    """
    while True:
        entries = list(tmp_dir.iterdir())
        if len(entries) != 1:
            return                     # 顶层 0 个或多个条目,停止
        only = entries[0]
        if not only.is_dir():
            return                     # 顶层唯一条目是文件,停止

        children = list(only.iterdir())
        if len(children) != 1:
            return                     # 这个文件夹里不是单条目,保留它,停止

        # only 是单文件夹,且里面只有一个条目 -> 把 only 的内容上提,删掉 only
        # 先把 only 改名到一个临时位置避免与即将上提的同名条目冲突
        shell = tmp_dir / f".__shell_{uuid.uuid4().hex[:6]}"
        only.rename(shell)
        for child in list(shell.iterdir()):
            shutil.move(str(child), str(tmp_dir / child.name))
        shutil.rmtree(shell, ignore_errors=True)
        # 继续下一轮,看是否还能再上提


def extract_archive(archive: Path, dest_parent: Path, password: str,
                    smart: bool, unnest: bool = False) -> dict:
    """
    解压单个压缩包到 dest_parent 下。

    smart=False:
        始终新建以压缩包名命名的文件夹,内容解压进去。
    smart=True:
        先解压到临时目录,检查一级条目:
          - 多个条目  -> 新建同名文件夹,把内容移进去
          - 单个条目  -> 直接放到 dest_parent(不新建外层文件夹)
    unnest=True(目录解嵌/去套娃):
        在上面的落点判断之前,先把"单文件夹→单条目"的多余嵌套层收缩掉。
    对 .tar.gz 等复合包,解压后若残留单个 .tar 会自动二次解压。

    返回 {'ok': bool, 'log': str}
    """
    folder_name = strip_archive_ext(archive.name)

    # 用一个唯一临时目录,确保智能模式能先看内容
    tmp_dir = dest_parent / f".unztmp_{uuid.uuid4().hex[:8]}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        code, log = _run_7z_extract(archive, tmp_dir, password)
        if code != 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "log": log.strip()[-500:]}

        # 处理复合 tar:解出单个 .tar 时再解一次
        if is_compound_tar(archive.name):
            for f in list(tmp_dir.iterdir()):
                if f.is_file() and f.suffix.lower() == ".tar":
                    code2, log2 = _run_7z_extract(f, tmp_dir, "")
                    if code2 == 0:
                        f.unlink(missing_ok=True)
                    break

        # 目录解嵌:先收缩多余的单层嵌套
        if unnest:
            collapse_single_chains(tmp_dir)

        entries = list(tmp_dir.iterdir())

        # 决定最终落点
        if smart and len(entries) == 1:
            # 只有一个条目:直接移到 dest_parent,不要外层文件夹
            final_parent = dest_parent
            _merge_into(tmp_dir, final_parent)
        else:
            # 多个条目,或非智能模式:建同名文件夹
            final_dir = dest_parent / folder_name
            final_dir.mkdir(parents=True, exist_ok=True)
            _merge_into(tmp_dir, final_dir)

        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": True, "log": log.strip()[-500:]}

    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "log": f"解压异常: {e}"}


def _merge_into(src_dir: Path, dst_dir: Path):
    """把 src_dir 下所有条目移动到 dst_dir(已存在则覆盖)"""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        if target.exists():
            if target.is_dir() and item.is_dir():
                # 合并目录
                for sub in item.iterdir():
                    _merge_into_single(sub, target / sub.name)
                continue
            else:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
        shutil.move(str(item), str(target))


def _merge_into_single(src: Path, dst: Path):
    if dst.exists():
        if dst.is_dir() and src.is_dir():
            for sub in src.iterdir():
                _merge_into_single(sub, dst / sub.name)
            return
        if dst.is_dir():
            shutil.rmtree(dst, ignore_errors=True)
        else:
            dst.unlink(missing_ok=True)
    shutil.move(str(src), str(dst))


# ----------------------------------------------------------------------------
# 批量任务
# ----------------------------------------------------------------------------

def run_task(task_id: str, files: list, opts: dict):
    """
    后台线程:批量解压。

    opts:
      mode          : 'same' | 'custom'   输出位置
      target_dir    : custom 模式下的目标目录(相对挂载根)
      smart         : bool                智能解压
      unnest        : bool                目录解嵌(去套娃)
      delete_after  : bool                成功后删除原包
      pw_mode       : 'none'|'single'|'book'|'auto'
      password      : single 模式的密码
      passwords     : book/auto 模式的候选密码列表(已排序)
    """
    mode = opts.get("mode", "same")
    target_dir = opts.get("target_dir", "")
    smart = bool(opts.get("smart", False))
    unnest = bool(opts.get("unnest", False))
    delete_after = bool(opts.get("delete_after", False))
    pw_mode = opts.get("pw_mode", "none")
    single_pw = opts.get("password", "")
    book_pws = list(opts.get("passwords", []))

    # 自动解密模式下,维护一个"当前优先密码"
    preferred_pw = None

    with TASKS_LOCK:
        task = TASKS[task_id]
        task["status"] = "running"
        task["total"] = len(files)

    for idx, rel in enumerate(files):
        with TASKS_LOCK:
            if task.get("cancel"):
                task["status"] = "cancelled"
                return
            task["current_file"] = rel
            task["done"] = idx

        try:
            archive = safe_path(rel)
        except ValueError:
            _append_result(task_id, rel, False, "非法路径")
            continue

        if not archive.exists():
            _append_result(task_id, rel, False, "文件不存在")
            continue

        # 确定输出父目录
        if mode == "same":
            dest_parent = archive.parent
        else:
            try:
                dest_parent = safe_path(target_dir)
            except ValueError:
                dest_parent = Path(DATA_ROOT)
            dest_parent.mkdir(parents=True, exist_ok=True)

        # ---- 确定本次使用的密码 ----
        use_pw = ""
        if pw_mode == "single":
            use_pw = single_pw
        elif pw_mode == "book":
            # 用户在前端已选好一个密码,放在 book_pws[0]
            use_pw = book_pws[0] if book_pws else ""
        elif pw_mode == "auto":
            # 候选顺序:当前优先密码 -> 密码本其余
            candidates = []
            if preferred_pw:
                candidates.append(preferred_pw)
            for p in book_pws:
                if p != preferred_pw:
                    candidates.append(p)
            # 加一个空密码,处理"其实没加密"的包
            found, encrypted = resolve_password(archive, candidates)
            if encrypted and found is None:
                _append_result(task_id, rel, False, "密码本中无匹配密码")
                continue
            use_pw = found or ""
            if encrypted and found:
                preferred_pw = found  # 记住,后面优先用

        # ---- 执行解压 ----
        res = extract_archive(archive, dest_parent, use_pw, smart, unnest)

        # ---- 成功后删除原包 ----
        deleted = False
        if res["ok"] and delete_after:
            try:
                archive.unlink()
                deleted = True
            except OSError as e:
                res["log"] = (res.get("log", "") + f" (但删除原包失败: {e})").strip()

        _append_result(task_id, rel, res["ok"], res["log"],
                       deleted=deleted, password_used=bool(use_pw))

    with TASKS_LOCK:
        task["done"] = len(files)
        task["status"] = "finished"
        task["current_file"] = ""


def _append_result(task_id, rel, ok, log, deleted=False, password_used=False):
    with TASKS_LOCK:
        TASKS[task_id]["results"].append({
            "file": rel,
            "ok": ok,
            "log": log,
            "deleted": deleted,
            "password_used": password_used,
        })


# ----------------------------------------------------------------------------
# 路由
# ----------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/browse")
def browse():
    """浏览目录,返回子目录和压缩文件列表"""
    rel = request.args.get("path", "")
    try:
        target = safe_path(rel)
    except ValueError:
        return jsonify({"error": "非法路径"}), 400

    if not target.exists() or not target.is_dir():
        return jsonify({"error": "目录不存在"}), 404

    dirs = []
    files = []
    try:
        for entry in sorted(os.scandir(target), key=lambda e: e.name.lower()):
            rel_child = os.path.relpath(entry.path, DATA_ROOT)
            if entry.is_dir():
                dirs.append({"name": entry.name, "path": rel_child})
            elif entry.is_file() and is_archive(entry.name):
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append({
                    "name": entry.name,
                    "path": rel_child,
                    "size": size,
                })
    except PermissionError:
        return jsonify({"error": "无权限访问"}), 403

    parent = os.path.relpath(os.path.dirname(target), DATA_ROOT) if rel else ""
    if parent == ".":
        parent = ""

    return jsonify({
        "current": rel,
        "parent": parent,
        "dirs": dirs,
        "files": files,
    })


# ---- 密码本 ----

@app.route("/api/passwords", methods=["GET"])
def get_passwords():
    return jsonify({"passwords": load_passwords()})


@app.route("/api/passwords", methods=["POST"])
def add_password():
    data = request.get_json(force=True)
    label = (data.get("label") or "").strip()
    value = data.get("value") or ""
    if not value:
        return jsonify({"error": "密码不能为空"}), 400
    items = load_passwords()
    # 去重(按 value)
    if any(it.get("value") == value for it in items):
        return jsonify({"error": "该密码已存在", "passwords": items}), 400
    items.append({"label": label or value, "value": value})
    save_passwords(items)
    return jsonify({"passwords": items})


@app.route("/api/passwords/delete", methods=["POST"])
def delete_password():
    data = request.get_json(force=True)
    value = data.get("value")
    items = [it for it in load_passwords() if it.get("value") != value]
    save_passwords(items)
    return jsonify({"passwords": items})


# ---- 解压任务 ----

@app.route("/api/extract", methods=["POST"])
def extract():
    data = request.get_json(force=True)
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "未选择文件"}), 400

    opts = {
        "mode": data.get("mode", "same"),
        "target_dir": data.get("target_dir", ""),
        "smart": data.get("smart", False),
        "unnest": data.get("unnest", False),
        "delete_after": data.get("delete_after", False),
        "pw_mode": data.get("pw_mode", "none"),
        "password": data.get("password", ""),
        "passwords": data.get("passwords", []),
    }

    task_id = uuid.uuid4().hex
    with TASKS_LOCK:
        TASKS[task_id] = {
            "id": task_id,
            "status": "pending",
            "total": len(files),
            "done": 0,
            "current_file": "",
            "results": [],
            "cancel": False,
            "created": time.time(),
        }

    t = threading.Thread(target=run_task, args=(task_id, files, opts), daemon=True)
    t.start()
    return jsonify({"task_id": task_id})


@app.route("/api/task/<task_id>")
def task_status(task_id):
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({
            "id": task["id"],
            "status": task["status"],
            "total": task["total"],
            "done": task["done"],
            "current_file": task["current_file"],
            "results": task["results"],
        })


@app.route("/api/task/<task_id>/cancel", methods=["POST"])
def cancel_task(task_id):
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task:
            task["cancel"] = True
    return jsonify({"ok": True})


if __name__ == "__main__":
    os.makedirs(CONFIG_DIR, exist_ok=True)
    app.run(host="0.0.0.0", port=8000, threaded=True)
