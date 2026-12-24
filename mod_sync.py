# -*- coding: utf-8 -*-
"""
MCOn-line · Mod 双向同步核心（V4）
===================================
在 V3「只读扫描 / 比对 / 清单交换」之上新增：
  * 双向同步计划（双方平等：房主缺的由好友提供，好友缺的由房主提供）
  * 基于 OpenP2P 已有 TCP 隧道（ModTunnel 独立端口）的双向文件传输
  * 分块传输 / 断点续传 / SHA-256 完整性校验 / 本地缓存与重复文件复用 / 失败重试 / 可取消
  * 先写临时文件 + 校验 + 备份旧文件 + 原子替换，失败自动回滚
  * 同步后重新扫描并交换最终清单，用 compare() 验证真实文件是否一致
  * ModsConfig.xml 加载顺序统一（写前备份，可回滚）

安全边界：
  * 任何文件写入 / ModsConfig 修改都必须经过双方在界面上确认同步计划之后才会发生
  * 不自动删除 Mod：旧目录先完整备份到 mod_sync_backups/ 再替换
  * 不下载外部资源；双方都没有且无法从对方获取的项目明确列为「无法自动补齐」

协议与 V3 的关系：
  * 复用 mod_align 的握手（配对码）、清单交换（_manifest_frames/_collect_manifest）与 compare()
  * 清单交换完成后，同一条 TCP 连接切换为本模块的同步协议帧：
      [4 字节大端长度][1 字节类型 'J'=JSON 控制消息 | 'B'=二进制块]
      二进制块：'B' + 2 字节 header 长度 + JSON header + 原始文件数据
    不修改 V3 的 exchange_server / exchange_client 协议。
"""

import base64
import hashlib
import heapq
import json
import os
import queue
import re
import select
import shutil
import socket
import struct
import threading
import time
import uuid
import zlib
from collections import deque
from xml.sax.saxutils import escape as _xml_escape

import mod_align as MA
import mod_config as MC

SYNC_SCHEMA = 1
CHUNK_SIZE = 256 * 1024
MAX_MSG = 64 * 1024 * 1024
STALL_TIMEOUT = 120.0
PROGRESS_MIN_INTERVAL = 0.06
# 分阶段超时（秒）：连接/监听、握手、清单收发、传输无进展、等待确认
CONNECT_TIMEOUT = 120.0
HANDSHAKE_TIMEOUT = 30.0
MANIFEST_TIMEOUT = 60.0
TRANSFER_STALL_TIMEOUT = 60.0
# 接收端做整文件 SHA-256 复核/写入磁盘/安装拷贝期间不是网络停滞，给足收尾时间但仍有上限
FINALIZE_TIMEOUT = 900.0
CONFIRM_TIMEOUT = 300.0
LISTEN_POLL = 0.25

# ---- V2 并行传输引擎（双方握手 caps 都声明 parallel_v2 才启用，否则回退上面的旧协议）----
TRANSFER_CAP = "parallel_v2"
TRANSFER_CHUNK_SIZE = 1024 * 1024          # 1 MiB 数据块
LARGE_FILE_THRESHOLD = 8 * 1024 * 1024     # >= 8 MiB 视为大文件，启用块级并行/可选第二数据通道
SMALL_BATCH_MAX_FILES = 24                 # 小文件批处理上限，避免一次打开过多文件句柄
SMALL_BATCH_MAX_BYTES = 64 * 1024 * 1024
SMALL_WORKERS_INIT = 4
SMALL_WORKERS_MAX = 6
LARGE_WORKERS_INIT = 2
LARGE_WORKERS_MAX = 4
SOCKET_BUF_SIZE = 4 * 1024 * 1024
CHUNK_RETRY_ROUNDS = 4
RESUME_STATE_VERSION = 1
PARTSTATE_SAVE_CHUNKS = 8
PARTSTATE_SAVE_INTERVAL = 2.0
MIN_COMPRESS_SIZE = 4096
COMPRESS_RATIO_LIMIT = 0.92
COMPRESSIBLE_EXTS = {
    ".txt", ".xml", ".json", ".csv", ".cs", ".lua", ".md", ".yml", ".yaml",
    ".py", ".ini", ".cfg", ".conf", ".html", ".htm", ".js", ".ts", ".patch",
    ".dds.txt", ".about", ".log",
}
PRECOMPRESSED_EXTS = {
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".png", ".jpg", ".jpeg",
    ".webp", ".gif", ".dll", ".exe", ".so", ".dylib", ".ogg", ".mp3", ".mp4",
    ".wmv", ".wav", ".tga", ".psd", ".jar", ".pak",
}

POLICIES = [
    ("auto", "自动双向补齐（旧模式）"),
    ("host", "对齐房主（以房主环境为目标）"),
    ("guest", "对齐好友（以好友环境为目标）"),
    ("skip", "冲突时跳过"),
]
POLICY_LABEL = dict(POLICIES)


class SyncError(Exception):
    pass


def _check_cancel(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise MA.TaskCancelled("用户手动停止")


class CommsDiag:
    """底层通信状态追踪：连接、握手、字节计数、等待的消息类型、最近通信与超时阶段。"""

    def __init__(self, side: str):
        self._lock = threading.Lock()
        self.side = side
        self.session_id = "{}_{}_{}".format(
            time.strftime("%Y%m%d_%H%M%S"), side, uuid.uuid4().hex[:6])
        self.started_at = time.time()
        self.phase = "init"
        self.phase_started_at = self.started_at
        self.socket_state = "none"
        self.task_state = "running"
        self.task_thread = threading.current_thread().name
        self.connected = False
        self.connected_at = 0.0
        self.peer = ""
        self.handshake_done = False
        self.handshake_at = 0.0
        self.bytes_sent = 0
        self.bytes_received = 0
        self.waiting_for = ""
        self.last_tx_at = 0.0
        self.last_rx_at = 0.0
        self.last_success_at = 0.0
        self.timeout_phase = ""
        self.error = ""
        self.error_phase = ""
        self.connect_attempts = 0
        self.last_attempt_error = ""
        self.tunnel_pid = None
        self.tunnel_node = ""
        self.tunnel_running = None
        self.last_socket_op = ""
        self.close_reason = ""
        self.close_by = ""
        self.tunnel_conn_type = "unknown"
        self.tunnel_ready_seconds = None
        self.transport = "legacy"
        self.extra_channel = "off"

    def apply_context(self, ctx):
        if not isinstance(ctx, dict):
            return
        with self._lock:
            if ctx.get("session_id"):
                self.session_id = str(ctx.get("session_id"))
            if "tunnel_pid" in ctx:
                self.tunnel_pid = ctx.get("tunnel_pid")
            if "tunnel_node" in ctx:
                self.tunnel_node = str(ctx.get("tunnel_node") or "")
            if "tunnel_running" in ctx:
                self.tunnel_running = bool(ctx.get("tunnel_running"))
            if "tunnel_conn_type" in ctx:
                ct = str(ctx.get("tunnel_conn_type") or "unknown").strip().lower()
                self.tunnel_conn_type = ct if ct in ("direct", "relay") else "unknown"
            if "tunnel_ready_seconds" in ctx:
                try:
                    self.tunnel_ready_seconds = float(ctx.get("tunnel_ready_seconds"))
                except Exception:
                    self.tunnel_ready_seconds = None
            if "transport" in ctx:
                self.transport = str(ctx.get("transport") or "legacy")
            if "extra_channel" in ctx:
                self.extra_channel = str(ctx.get("extra_channel") or "off")

    def begin_attempt(self):
        with self._lock:
            self.connect_attempts += 1
            self.last_socket_op = "connect"
            self.close_reason = ""
            self.close_by = ""

    def note_attempt_failed(self, msg: str):
        with self._lock:
            self.last_attempt_error = str(msg or "")

    def set_socket_op(self, op: str):
        with self._lock:
            self.last_socket_op = str(op or "")

    def note_close(self, reason: str = "", by: str = "local"):
        with self._lock:
            self.socket_state = "closed"
            self.close_reason = str(reason or "")
            self.close_by = str(by or "")
            self.last_socket_op = "close"

    def set_phase(self, phase: str, waiting: str = ""):
        with self._lock:
            if phase != self.phase:
                self.phase = phase
                self.phase_started_at = time.time()
            self.waiting_for = waiting

    def set_waiting(self, waiting: str):
        with self._lock:
            self.waiting_for = waiting

    def set_socket(self, state: str):
        with self._lock:
            self.socket_state = state

    def mark_connected(self, addr=""):
        now = time.time()
        with self._lock:
            self.connected = True
            self.connected_at = now
            self.last_success_at = now
            self.peer = str(addr or "")
            self.socket_state = "open"
            self.handshake_done = False
            self.close_reason = ""
            self.close_by = ""
            self.last_socket_op = "connected"
            self.last_attempt_error = ""

    def mark_handshake(self):
        now = time.time()
        with self._lock:
            self.handshake_done = True
            self.handshake_at = now
            self.last_success_at = now
            self.waiting_for = ""
            self.last_socket_op = "handshake_done"

    def add_sent(self, n: int):
        if not n:
            return
        now = time.time()
        with self._lock:
            self.bytes_sent += int(n)
            self.last_tx_at = now
            self.last_success_at = now

    def add_received(self, n: int):
        if not n:
            return
        now = time.time()
        with self._lock:
            self.bytes_received += int(n)
            self.last_rx_at = now
            self.last_success_at = now

    def note_timeout(self, phase: str, msg: str):
        with self._lock:
            self.timeout_phase = phase or self.phase
            self.error_phase = self.phase
            self.error = msg or "超时"

    def note_error(self, phase: str, msg: str):
        with self._lock:
            self.error_phase = phase or self.phase
            self.error = msg or "未知错误"

    def finish(self, state: str):
        with self._lock:
            self.task_state = state
            self.waiting_for = ""

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "side": self.side,
                "session_id": self.session_id,
                "started_at": self.started_at,
                "phase": self.phase,
                "socket_state": self.socket_state,
                "task_state": self.task_state,
                "task_thread": self.task_thread,
                "connected": self.connected,
                "connected_at": self.connected_at,
                "peer": self.peer,
                "handshake_done": self.handshake_done,
                "handshake_at": self.handshake_at,
                "bytes_sent": self.bytes_sent,
                "bytes_received": self.bytes_received,
                "waiting_for": self.waiting_for,
                "last_tx_at": self.last_tx_at,
                "last_rx_at": self.last_rx_at,
                "last_success_at": self.last_success_at,
                "timeout_phase": self.timeout_phase,
                "error_phase": self.error_phase,
                "error": self.error,
                "connect_attempts": self.connect_attempts,
                "last_attempt_error": self.last_attempt_error,
                "tunnel_pid": self.tunnel_pid,
                "tunnel_node": self.tunnel_node,
                "tunnel_running": self.tunnel_running,
                "last_socket_op": self.last_socket_op,
                "close_reason": self.close_reason,
                "close_by": self.close_by,
                "tunnel_conn_type": self.tunnel_conn_type,
                "tunnel_ready_seconds": self.tunnel_ready_seconds,
                "transport": self.transport,
                "extra_channel": self.extra_channel,
            }


LAST_DIAGNOSTICS = {}
_DIAG_LOCK = threading.Lock()


def get_last_diagnostics(side=None):
    with _DIAG_LOCK:
        if side in ("host", "guest"):
            d = LAST_DIAGNOSTICS.get(side)
            return d.snapshot() if d is not None else {}
        return {k: v.snapshot() for k, v in LAST_DIAGNOSTICS.items()}


def format_diagnostics(side=None) -> str:
    snaps = []
    if side in ("host", "guest"):
        d = get_last_diagnostics(side)
        if d:
            snaps.append(d)
    else:
        snaps = list(get_last_diagnostics().values())
    lines = []
    for d in snaps:
        last = d.get("last_success_at") or 0
        last_txt = ("{:.1f} 秒前".format(max(0.0, time.time() - last)) if last else "无")
        lines.append(
            "{}：连接={} · 握手={} · 已发送 {} 字节 · 已接收 {} 字节 · "
            "阶段={} · 等待={} · 最后通信={} · Socket={} · 后台任务={} · 超时阶段={}".format(
                "房主" if d.get("side") == "host" else "好友",
                "已建立" if d.get("connected") else "未建立",
                "完成" if d.get("handshake_done") else "未完成",
                int(d.get("bytes_sent") or 0), int(d.get("bytes_received") or 0),
                d.get("phase") or "-", d.get("waiting_for") or "-", last_txt,
                d.get("socket_state") or "-", d.get("task_state") or "-",
                d.get("timeout_phase") or "-"))
        lines.append(
            "  会话={} · OpenP2P PID={} · 连接尝试={} · Socket操作={} · 关闭原因={}（{}）".format(
                d.get("session_id") or "-",
                d.get("tunnel_pid") if d.get("tunnel_pid") else "-",
                d.get("connect_attempts") or 0,
                d.get("last_socket_op") or "-",
                d.get("close_reason") or "-",
                d.get("close_by") or "-"))
        ct = d.get("tunnel_conn_type") or "unknown"
        ct_label = {"direct": "直连", "relay": "中继"}.get(ct, "未知")
        lines.append(
            "  传输协议={} · 额外数据通道={} · 隧道连接方式={} · 隧道就绪耗时={}".format(
                d.get("transport") or "legacy",
                d.get("extra_channel") or "off",
                ct_label,
                ("{:.2f} 秒".format(d.get("tunnel_ready_seconds"))
                 if d.get("tunnel_ready_seconds") is not None else "-")))
        if d.get("last_attempt_error"):
            lines.append("  最近一次连接/握手失败：{}".format(d.get("last_attempt_error")))
        if d.get("error"):
            lines.append("  错误（阶段 {}）：{}".format(d.get("error_phase") or d.get("phase") or "-",
                                                  d.get("error")))
    return "\n".join(lines)


def _emit_cb(on_event):
    def emit(ev):
        if on_event is not None:
            try:
                on_event(ev)
            except Exception:
                pass
    return emit


# ================================================================== 版本 / 工具

def _ver_tuple(v):
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))]
    return tuple(nums)


def cmp_version(a: str, b: str):
    """返回 1/0/-1；任一方没有数字版本号时返回 None"""
    ka, kb = _ver_tuple(a), _ver_tuple(b)
    if not ka or not kb:
        return None
    n = max(len(ka), len(kb))
    ka = ka + (0,) * (n - len(ka))
    kb = kb + (0,) * (n - len(kb))
    return (ka > kb) - (ka < kb)


def _sha256_file(path: str, cancel=None) -> str:
    """零缓冲 + readinto + 复用缓冲区，避免反复分配大块 bytes，也不整文件读入内存。"""
    h = hashlib.sha256()
    buf = bytearray(1024 * 1024)
    mv = memoryview(buf)
    try:
        with open(path, "rb", buffering=0) as f:
            while True:
                _check_cancel(cancel)
                try:
                    n = f.readinto(mv)
                except OSError:
                    raise
                if not n:
                    break
                h.update(mv[:n])
    finally:
        try:
            mv.release()
        except Exception:
            pass
    return h.hexdigest()


# 进程内已通过完整 SHA-256 校验的文件缓存（仅缓存校验成功结果；键含路径/大小/mtime/目标哈希）
_VERIFY_CACHE = {}
_VERIFY_CACHE_LOCK = threading.Lock()
_VERIFY_CACHE_MAX = 4096


def _verify_cache_key(path: str, sha: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(path)), int(st.st_size),
            int(st.st_mtime_ns), str(sha or ""))


def _verify_sha(path: str, sha: str, cancel=None) -> bool:
    try:
        if not os.path.isfile(path):
            return False
        key = _verify_cache_key(path, sha)
        if key is not None:
            with _VERIFY_CACHE_LOCK:
                if _VERIFY_CACHE.get(key):
                    return True
        ok = _sha256_file(path, cancel=cancel) == sha
        if ok and key is not None:
            with _VERIFY_CACHE_LOCK:
                if len(_VERIFY_CACHE) >= _VERIFY_CACHE_MAX:
                    _VERIFY_CACHE.clear()
                _VERIFY_CACHE[key] = True
        return ok
    except MA.TaskCancelled:
        raise
    except Exception:
        return False


def _safe_rel(rel: str) -> bool:
    if not rel:
        return False
    r = str(rel).replace("\\", "/")
    if r.startswith("/") or re.match(r"^[A-Za-z]:", r):
        return False
    parts = [p for p in r.split("/") if p not in ("", ".")]
    return ".." not in parts


def _rmtree(path: str):
    def onerr(func, p, exc):
        try:
            os.chmod(p, 0o700)
            func(p)
        except Exception:
            pass
    if os.path.isdir(path):
        shutil.rmtree(path, onerror=onerr)


def _ensure_parent(path: str):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)


def _copy_verify(src: str, dst: str, sha: str, size: int, cancel=None) -> bool:
    """复制文件到 dst 并校验；边读边算 SHA-256，不把大文件读进内存"""
    tmp = dst + ".part_copy"
    try:
        _ensure_parent(dst)
        h = hashlib.sha256()
        total = 0
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                _check_cancel(cancel)
                b = fi.read(1024 * 1024)
                if not b:
                    break
                total += len(b)
                h.update(b)
                fo.write(b)
        if h.hexdigest() != sha or total != int(size):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
        os.replace(tmp, dst)
        return True
    except MA.TaskCancelled:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _content_hash_dir(root: str, cancel=None) -> str:
    """按 Scanner.fingerprint 相同公式计算目录内容哈希（相对路径小写 + 大小 + 完整 SHA-256）
    目录/文件过滤必须与 Scanner._walk 一致，否则带 logs/.idea 等目录的 Mod 会被误判不一致。"""
    files = []
    skip_dirs = MA.SKIP_DIRS
    junk_names = MA.JUNK_NAMES
    for dirpath, dirnames, filenames in os.walk(root):
        _check_cancel(cancel)
        dirnames[:] = sorted([x for x in dirnames if x.lower() not in skip_dirs])
        for fn in sorted(filenames):
            if fn.lower() in junk_names:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            h = _sha256_file(full, cancel=cancel)
            files.append((rel.lower(), size, h))
    files.sort()
    hh = hashlib.sha256()
    for rel, size, h in files:
        hh.update("{}\0{}\0{}\n".format(rel, size, h).encode("utf-8"))
    return hh.hexdigest()


# ================================================================== 同步计划

def _pkg_records(man: dict) -> dict:
    """pkg(lower) -> 全部记录列表（保留同 ID 多来源，不合并）"""
    idx = {}
    for m in (man.get("mods") or {}).values():
        pkg = (m.get("pkg") or "").strip().lower()
        if not pkg:
            continue
        idx.setdefault(pkg, []).append(m)
    return idx


def _rec_valid(m: dict) -> bool:
    return not _rec_corrupt_reason(m)


def _rec_corrupt_reason(m: dict) -> str:
    if m is None:
        return "目录缺失"
    if m.get("missingDir"):
        return "目录缺失"
    if m.get("scanError"):
        return "扫描失败：{}".format(m.get("scanError"))
    if m.get("missingAbout"):
        return "缺少或损坏 About.xml"
    if m.get("valid") is False:
        return "Mod 目录无效"
    if int(m.get("fileCount") or 0) <= 0:
        return "没有有效文件"
    for f in m.get("files") or []:
        if (f.get("sha") or "") == "ERR" or (f.get("h") or "") == "ERR":
            return "文件读取失败：{}".format(f.get("p") or "")
    return ""


def _primary_record(recs, prefer_hash=""):
    """主记录选择（仅用于计划选择提供方；不同来源的重复会在 duplicates 中单独报告）。
    提供 prefer_hash 时优先选择与目标内容哈希一致的副本，避免已有正确副本又重复传输。"""
    order = {"workshop": 0, "mods": 1, "data": 2}
    pool = [r for r in (recs or []) if isinstance(r, dict)]
    valid = [r for r in pool if not _rec_corrupt_reason(r)]
    pool = valid or pool
    if prefer_hash:
        matched = [r for r in pool if (r.get("contentHash") or "") == prefer_hash]
        if matched:
            pool = matched

    def key(r):
        return (0 if not _rec_corrupt_reason(r) else 1,
                order.get(r.get("src"), 9),
                str(r.get("folder") or ""),
                str(r.get("key") or ""))
    return sorted(pool, key=key)[0]


def _active_list(man: dict) -> list:
    out = []
    seen = set()
    for p in man.get("activeOrder") or []:
        k = str(p).strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _disabled_records(man: dict) -> dict:
    """V4.6：已扫描到但未启用的有效 Mod（installedMods 中 enabled=False）"""
    out = {}
    for x in man.get("installedMods") or []:
        pkg = str(x.get("pkg") or "").strip().lower()
        if not pkg or not x.get("valid", True) or x.get("enabled"):
            continue
        out.setdefault(pkg, []).append(x)
    return out


def _stable_toposort(order, deps):
    """依赖优先的稳定拓扑排序；已有合法相对顺序保持不变"""
    order = list(order)
    pos = {p: i for i, p in enumerate(order)}
    indeg = {p: 0 for p in order}
    children = {p: [] for p in order}
    for p in order:
        for d in deps.get(p) or []:
            if d in pos and d != p:
                indeg[p] += 1
                children[d].append(p)
    heap = [(pos[p], p) for p in order if indeg[p] == 0]
    heapq.heapify(heap)
    out = []
    while heap:
        _, p = heapq.heappop(heap)
        out.append(p)
        for c in children[p]:
            indeg[c] -= 1
            if indeg[c] == 0:
                heapq.heappush(heap, (pos[c], c))
    if len(out) < len(order):
        seen = set(out)
        out.extend([p for p in order if p not in seen])
    return out


def build_plan(host_man: dict, guest_man: dict, policy: str = "auto",
               apply_order: bool = True, progress=None) -> dict:
    """根据双方清单生成双向同步计划（纯函数，确定性；房主与好友使用同一份计划）"""
    if policy not in POLICY_LABEL:
        policy = "auto"
    h_idx = _pkg_records(host_man)
    g_idx = _pkg_records(guest_man)
    h_active = _active_list(host_man)
    g_active = _active_list(guest_man)
    # 预构建 PackageId -> 显示名索引，避免计划生成过程中反复全量扫描双方清单
    name_map = {}

    def _remember_names(man):
        for m in (man.get("mods") or {}).values():
            pkg = (m.get("pkg") or "").strip().lower()
            nm = (m.get("name") or "").strip()
            if pkg and pkg not in name_map and nm:
                name_map[pkg] = MA.clean_display_name(nm) or nm
        for x in man.get("installedMods") or []:
            pkg = (x.get("pkg") or "").strip().lower()
            nm = (x.get("name") or "").strip()
            if pkg and pkg not in name_map and nm:
                name_map[pkg] = MA.clean_display_name(nm) or nm

    _remember_names(host_man)
    _remember_names(guest_man)
    # 记录有效性缓存：同一记录在计划生成中会被多次查询，避免重复扫描文件列表
    valid_memo = {}

    def rec_valid(m):
        if m is None:
            return False
        rid = id(m)
        if rid not in valid_memo:
            valid_memo[rid] = not _rec_corrupt_reason(m)
        return valid_memo[rid]

    # V4.2 对齐方向：host/guest 决定最终目标环境（不只是冲突时谁覆盖谁）
    target_side = "host" if policy == "host" else ("guest" if policy == "guest" else None)
    non_target_side = ("guest" if target_side == "host" else "host") if target_side else None
    target_label = "房主" if target_side == "host" else ("好友" if target_side == "guest" else "")
    other_label = "好友" if target_side == "host" else ("房主" if target_side == "guest" else "")
    target_active_set = set(h_active if target_side == "host" else (g_active if target_side == "guest" else []))
    other_active_set = set(g_active if target_side == "host" else (h_active if target_side == "guest" else []))
    h_disabled = _disabled_records(host_man)
    g_disabled = _disabled_records(guest_man)
    preinstalled = []
    extra_mods = []
    all_pkgs = []
    all_seen = set()
    for p in h_active + g_active:
        if p not in all_seen:
            all_seen.add(p)
            all_pkgs.append(p)
    # 也可能存在已扫描但未在 activeOrder 的记录（正常不会出现），一并纳入
    for p in list(h_idx.keys()) + list(g_idx.keys()):
        if p not in all_seen:
            all_seen.add(p)
            all_pkgs.append(p)

    ops = []
    conflicts = []
    unresolved = []
    duplicates = []
    ver_diff = []
    content_diff = []
    missing_or_corrupt = []

    def label(pkg):
        return name_map.get(pkg) or pkg

    _plan_prog_last = [0.0]
    _plan_total = max(1, len(all_pkgs))

    def _plan_progress(done, pkg="", phase="analyze", force=False):
        if progress is None:
            return
        now = time.time()
        if not force and done < _plan_total and (now - _plan_prog_last[0]) < 0.10:
            return
        _plan_prog_last[0] = now
        try:
            progress({"type": "plan_progress", "phase": phase,
                      "done": int(done), "total": _plan_total,
                      "pkg": pkg or "", "name": label(pkg) if pkg else ""})
        except Exception:
            pass

    def _file_diff_summary(prov, recv):
        """对比提供方与接收方文件清单：区分接收方缺失/多余/被修改/读取损坏的文件。"""
        pf = {str(x.get("p") or "").lower(): x for x in ((prov or {}).get("files") or [])}
        rf = {str(x.get("p") or "").lower(): x for x in ((recv or {}).get("files") or [])}
        bad = [x.get("p") for x in ((recv or {}).get("files") or [])
               if (x.get("sha") or "") == "ERR" or (x.get("h") or "") == "ERR"]
        added = removed = changed = 0
        for k, x in pf.items():
            if k not in rf:
                added += 1
            else:
                y = rf[k]
                if (y.get("sha") or "") == "ERR" or (y.get("h") or "") == "ERR":
                    continue
                if int(y.get("s") or 0) != int(x.get("s") or 0) or \
                        (x.get("sha") or x.get("h") or "") != (y.get("sha") or y.get("h") or ""):
                    changed += 1
        for k in rf:
            if k not in pf:
                removed += 1
        missing_dir = bool(recv is None or recv.get("missingDir"))
        missing_about = bool(recv and recv.get("missingAbout"))
        scan_err = bool(recv and recv.get("scanError"))
        return {
            "provider_files": len(pf), "receiver_files": len(rf),
            "receiver_missing": len(pf) if missing_dir else added,
            "receiver_extra": 0 if missing_dir else removed,
            "receiver_modified": 0 if missing_dir else changed,
            "receiver_corrupt": len(bad) + (1 if scan_err else 0),
            "receiver_missing_dir": missing_dir,
            "receiver_missing_about": missing_about,
        }

    def add_op(kind, diff, pkg, prov_rec, from_side, reason):
        rrecs = (g_idx if from_side == "host" else h_idx).get(pkg) or []
        rrec = _primary_record(rrecs) if rrecs else {}
        fdiff = _file_diff_summary(prov_rec, rrec)
        ops.append({
            "kind": kind, "diff": diff, "pkg": pkg, "name": label(pkg),
            "from": from_side, "to": ("guest" if from_side == "host" else "host"),
            "provider_key": prov_rec.get("key") or "",
            "provider_src": prov_rec.get("src") or "",
            "provider_folder": prov_rec.get("folder") or "",
            "provider_workshop": prov_rec.get("workshopId") or "",
            "provider_ver": prov_rec.get("ver") or "",
            "provider_hash": prov_rec.get("contentHash") or "",
            "provider_bytes": int(prov_rec.get("bytes") or 0),
            "provider_files": int(prov_rec.get("fileCount") or 0),
            "receiver_ver": rrec.get("ver") or "",
            "receiver_hash": rrec.get("contentHash") or "",
            "file_diff": fdiff,
            "reason": reason,
        })

    for i, pkg in enumerate(all_pkgs, 1):
        _plan_progress(i - 1, pkg, "analyze")
        h_recs = h_idx.get(pkg) or []
        g_recs = g_idx.get(pkg) or []
        is_official = pkg.startswith(MA.OFFICIAL_PREFIX)
        is_dlc = MA.is_official_dlc(pkg)
        if not is_dlc and (len(h_recs) > 1 or len(g_recs) > 1):
            duplicates.append({
                "pkg": pkg, "name": label(pkg),
                "host": [{"src": m.get("src"), "folder": m.get("folder"), "hash": (m.get("contentHash") or "")[:12]} for m in h_recs],
                "guest": [{"src": m.get("src"), "folder": m.get("folder"), "hash": (m.get("contentHash") or "")[:12]} for m in g_recs],
            })
        h_valid = [m for m in h_recs if rec_valid(m)]
        g_valid = [m for m in g_recs if rec_valid(m)]
        # 文件损坏 / 缺失（仅对真实拥有记录的一侧检查；官方 DLC 不属于 Mod 同步范围）
        for side, recs in (("host", h_recs), ("guest", g_recs)):
            if is_dlc:
                continue
            for m in recs:
                if m.get("missingDir"):
                    continue
                why = _rec_corrupt_reason(m)
                if why:
                    missing_or_corrupt.append({"side": side, "pkg": pkg, "name": label(pkg), "reason": why})
        if is_official:
            # 官方 DLC 差异只记录为中性信息，不进入 unresolved / 异常 / 传输；
            # 游戏本体 Core 缺失或内容不一致仍按真实环境问题处理。
            if is_dlc:
                continue
            if not (h_valid and g_valid):
                side_missing = "好友" if not g_valid else "房主"
                if h_valid or g_valid:
                    unresolved.append({"kind": "official", "pkg": pkg, "name": label(pkg),
                                       "reason": "官方游戏内容（Core / DLC）在{}端缺失，不通过 Mod 同步传输；请保证双方游戏版本与 DLC 一致".format(side_missing)})
            elif (h_valid[0].get("contentHash") or "") != (g_valid[0].get("contentHash") or ""):
                unresolved.append({"kind": "official", "pkg": pkg, "name": label(pkg),
                                   "reason": "官方内容版本不一致，不通过 Mod 同步传输；请更新游戏本体 / DLC"})
            continue

        # V4.2 对齐模式：不属于目标环境的额外 Mod 不反向传输，也不删除文件；
        # 仅在同步后的启用列表中停用并移出本次联机环境。
        if target_side and pkg not in target_active_set:
            if pkg in other_active_set:
                extra_mods.append({
                    "pkg": pkg, "name": label(pkg), "side": non_target_side,
                    "action": "disable", "keep_files": True, "delete_files": False,
                    "reason": "不属于{}目标环境：同步时从{}的启用列表停用并移出本次联机环境，保留本地文件不删除".format(
                        target_label, other_label),
                })
            continue

        ha = _primary_record(h_valid) if h_valid else None
        ga = _primary_record(g_valid) if g_valid else None

        # V4.2 对齐模式：目标方当前启用的 Mod 才是目标环境；以目标方版本/文件为准。
        if target_side:
            t_valid = h_valid if target_side == "host" else g_valid
            o_valid = g_valid if target_side == "host" else h_valid
            t_any = h_recs if target_side == "host" else g_recs
            t_rec = _primary_record(t_valid) if t_valid else None
            o_rec = (_primary_record(o_valid, prefer_hash=(t_rec.get("contentHash") or ""))
                     if (o_valid and t_rec is not None)
                     else (_primary_record(o_valid) if o_valid else None))
            if t_rec is None:
                if o_rec is not None:
                    add_op("replace" if t_any else "install", "missing", pkg, o_rec, non_target_side,
                           "{}：目标方（{}）该 Mod 缺失或损坏，由{}的可用副本补齐".format(
                               POLICY_LABEL.get(policy, policy), target_label, other_label))
                else:
                    unresolved.append({"kind": "missing_both", "pkg": pkg, "name": label(pkg),
                                       "reason": "目标环境中的 Mod 在双方都没有有效目录，无法自动补齐"})
                continue
            if o_rec is None:
                dis_recs = ((g_disabled if target_side == "host" else h_disabled).get(pkg) or [])
                if dis_recs:
                    if len(dis_recs) > 1:
                        duplicates.append({
                            "pkg": pkg, "name": label(pkg),
                            "host": [{"src": x.get("src"), "folder": x.get("folder"), "hash": ""}
                                     for x in (h_disabled.get(pkg) or [])],
                            "guest": [{"src": x.get("src"), "folder": x.get("folder"), "hash": ""}
                                      for x in (g_disabled.get(pkg) or [])],
                        })
                        # 多个未启用副本不再阻断：按安装操作由目标副本统一覆盖，
                        # 自动配置阶段会保留新副本并将旧副本完整备份后移出扫描目录。
                        add_op("install", "missing", pkg, t_rec, target_side,
                               "{}：接收端存在多个已安装但未启用的同 ID 副本，由{}提供目标版本统一覆盖并自动整理".format(
                                   POLICY_LABEL.get(policy, policy), target_label))
                        continue
                    dis = dis_recs[0]
                    preinstalled.append({
                        "pkg": pkg, "name": label(pkg), "from": target_side,
                        "to": non_target_side,
                        "provider_key": t_rec.get("key") or "",
                        "target_hash": t_rec.get("contentHash") or "",
                        "target_ver": t_rec.get("ver") or "",
                        "local_path": dis.get("path") or "",
                        "local_src": dis.get("src") or "",
                        "local_folder": dis.get("folder") or "",
                        "local_workshop": dis.get("workshopId") or "",
                        "local_ver": dis.get("ver") or "",
                        "reason": "接收端已安装但未启用：校验文件与目标一致后自动启用，不重复传输",
                    })
                    continue
                add_op("install", "missing", pkg, t_rec, target_side,
                       "{}：{}缺少或损坏，由{}提供目标版本".format(
                           POLICY_LABEL.get(policy, policy), other_label, target_label))
                continue
            h_hash = t_rec.get("contentHash") or ""
            g_hash = o_rec.get("contentHash") or ""
            if h_hash == g_hash:
                continue
            hv, gv = (t_rec.get("ver") or ""), (o_rec.get("ver") or "")
            cmpv = cmp_version(hv, gv)
            if cmpv == 0 or cmpv is None:
                diff_kind = "version" if hv != gv else "content"
            else:
                diff_kind = "version"
            if diff_kind == "version":
                ver_diff.append({"pkg": pkg, "name": label(pkg), "host_ver": hv, "guest_ver": gv})
            else:
                content_diff.append({"pkg": pkg, "name": label(pkg),
                                     "host_hash": h_hash[:16], "guest_hash": g_hash[:16]})
            add_op("replace", diff_kind, pkg, t_rec, target_side,
                   "{}：以{}的目标版本/文件为准（{}）".format(
                       POLICY_LABEL.get(policy, policy), target_label,
                       "版本不同" if diff_kind == "version" else "文件内容不同"))
            continue

        if ha is None and ga is None:
            unresolved.append({"kind": "missing_both", "pkg": pkg, "name": label(pkg),
                               "reason": "双方都没有该 Mod 的有效目录，无法自动补齐"})
            continue
        if ha is not None and ga is None:
            # 仅房主有；但好友清单里可能存在缺失目录记录（损坏/缺失）
            add_op("install", "missing", pkg, ha, "host",
                   "房主拥有、好友缺少（{}）".format("好友端目录缺失" if g_recs else "好友未启用/未安装"))
            continue
        if ga is not None and ha is None:
            add_op("install", "missing", pkg, ga, "guest",
                   "好友拥有、房主缺少（{}）".format("房主端目录缺失" if h_recs else "房主未启用/未安装"))
            continue
        # 双方都有有效记录
        h_hash = ha.get("contentHash") or ""
        g_hash = ga.get("contentHash") or ""
        if h_hash == g_hash:
            continue
        h_corrupt = _rec_corrupt_reason(ha) if not rec_valid(ha) else ""
        g_corrupt = _rec_corrupt_reason(ga) if not rec_valid(ga) else ""
        # 到这里 ha/ga 都是 valid，但保留兜底
        hv, gv = (ha.get("ver") or ""), (ga.get("ver") or "")
        cmpv = cmp_version(hv, gv)
        if cmpv == 0 or cmpv is None:
            if hv != gv:
                diff_kind = "version"
            else:
                diff_kind = "content"
        else:
            diff_kind = "version"
        if diff_kind == "version":
            ver_diff.append({"pkg": pkg, "name": label(pkg), "host_ver": hv, "guest_ver": gv})
        else:
            content_diff.append({"pkg": pkg, "name": label(pkg),
                                 "host_hash": h_hash[:16], "guest_hash": g_hash[:16]})
        if h_corrupt:
            missing_or_corrupt.append({"side": "host", "pkg": pkg, "name": label(pkg), "reason": h_corrupt})
        if g_corrupt:
            missing_or_corrupt.append({"side": "guest", "pkg": pkg, "name": label(pkg), "reason": g_corrupt})

        provider = None
        reason = ""
        if policy == "host":
            provider, reason = "host", "策略：以房主为准"
        elif policy == "guest":
            provider, reason = "guest", "策略：以好友为准"
        elif policy == "skip":
            provider = None
        else:  # auto
            if h_corrupt and g_corrupt:
                provider = None
            elif h_corrupt:
                provider, reason = "guest", "房主端文件损坏，由好友提供"
            elif g_corrupt:
                provider, reason = "host", "好友端文件损坏，由房主提供"
            elif cmpv == 1:
                provider, reason = "host", "版本较高（房主 {} > 好友 {}）".format(hv or "无", gv or "无")
            elif cmpv == -1:
                provider, reason = "guest", "版本较高（好友 {} > 房主 {}）".format(gv or "无", hv or "无")
            else:
                provider = None
        if provider is None:
            if policy == "skip":
                why = "策略设置：冲突时跳过"
            elif cmpv == 0 or cmpv is None:
                why = "版本相同（{}）但文件内容不同，无法自动判断以哪一方为准".format(hv or gv or "无版本号")
            else:
                why = "文件内容不同且无法自动判断"
            conflicts.append({"pkg": pkg, "name": label(pkg), "reason": why,
                              "host_ver": hv, "guest_ver": gv,
                              "host_hash": h_hash[:16], "guest_hash": g_hash[:16]})
            unresolved.append({"kind": "conflict", "pkg": pkg, "name": label(pkg),
                               "reason": why + "（可切换冲突策略后重试，或手动统一）"})
            continue
        if provider == "host":
            add_op("replace", diff_kind, pkg, ha, "host",
                   "{}；{}".format(reason, "版本不同" if diff_kind == "version" else "文件内容不同"))
        else:
            add_op("replace", diff_kind, pkg, ga, "guest",
                   "{}；{}".format(reason, "版本不同" if diff_kind == "version" else "文件内容不同"))

    _plan_progress(_plan_total, "", "order", force=True)
    # 排序保证两端一致且可复现
    ops.sort(key=lambda o: (o["pkg"], o["kind"], o["from"]))
    for i, o in enumerate(ops):
        o["idx"] = i

    # 依赖与加载顺序（基于同步后可用的 Mod 集合）
    avail = set()
    for i, pkg in enumerate(all_pkgs, 1):
        _plan_progress(i, pkg, "order")
        if pkg.startswith(MA.OFFICIAL_PREFIX):
            if any(rec_valid(m) for m in (h_idx.get(pkg) or [])) or \
               any(rec_valid(m) for m in (g_idx.get(pkg) or [])):
                avail.add(pkg)
            continue
        recs = (h_idx.get(pkg) or []) + (g_idx.get(pkg) or [])
        if any(rec_valid(m) for m in recs):
            avail.add(pkg)
    # 依赖映射
    deps_map = {}
    for pkg in avail:
        dep_set = []
        for side_idx in (h_idx, g_idx):
            recs = [m for m in (side_idx.get(pkg) or []) if rec_valid(m)]
            if not recs:
                continue
            for d in _primary_record(recs).get("deps") or []:
                dp = (d.get("pkg") or "").strip().lower()
                if dp and dp not in dep_set:
                    dep_set.append(dp)
        if dep_set:
            deps_map[pkg] = dep_set
    # 已安装但未启用副本也视为依赖可用（V4.6 自动配置阶段会再校验 SHA-256）
    for side_man, dis in ((host_man, h_disabled), (guest_man, g_disabled)):
        for pkg, xs in dis.items():
            if xs and pkg not in avail:
                avail.add(pkg)
    env_pkgs = set(target_active_set) if target_side else None
    deps_missing = []
    for pkg in (sorted(env_pkgs) if target_side else all_pkgs):
        for dp in deps_map.get(pkg) or []:
            if target_side and dp not in env_pkgs:
                deps_missing.append({"pkg": pkg, "name": label(pkg), "dep": dp,
                                     "reason": "依赖缺失：{} 需要 {}，但 {} 不在{}目标环境中（额外 Mod 不会自动加入目标环境）".format(
                                         label(pkg), dp, dp, target_label)})
            elif dp not in avail:
                deps_missing.append({"pkg": pkg, "name": label(pkg), "dep": dp,
                                     "reason": "依赖缺失：{} 需要 {}，但双方都没有可用的 Mod 目录".format(
                                         label(pkg), dp)})
    for d in deps_missing:
        unresolved.append({"kind": "dependency", "pkg": d["pkg"], "name": d["name"], "reason": d["reason"]})

    # 目标加载顺序：对齐模式只以目标方当前启用的 Mod 顺序为基础（不包含额外 Mod）；
    # 旧 auto/skip 模式保持房主顺序 + 好友独有追加，再按依赖/官方内容/特殊加载声明修正。
    base_order = []
    base_seen = set()
    order_src = (h_active if target_side == "host" else g_active) if target_side else (h_active + g_active)
    for p in order_src:
        if p not in base_seen:
            base_seen.add(p)
            base_order.append(p)
    order_meta = {}
    for pkg in base_order:
        recs = []
        for side_idx in (h_idx, g_idx):
            recs.extend([m for m in (side_idx.get(pkg) or []) if rec_valid(m)])
        if recs:
            r0 = _primary_record(recs)
            order_meta[pkg] = {
                "name": r0.get("name") or pkg,
                "deps": list(r0.get("deps") or []),
                "loadAfter": list(r0.get("loadAfter") or []),
                "loadBefore": list(r0.get("loadBefore") or []),
                "forceLoadAfter": list(r0.get("forceLoadAfter") or []),
                "forceLoadBefore": list(r0.get("forceLoadBefore") or []),
                "ver": r0.get("ver") or "",
                "supported": list(r0.get("supported") or []),
            }
        else:
            order_meta[pkg] = {"name": label(pkg), "deps": [], "loadAfter": [],
                               "loadBefore": [], "forceLoadAfter": [],
                               "forceLoadBefore": []}
    order_res = MC.resolve_order(base_order, order_meta)
    _plan_progress(_plan_total, "", "finalize", force=True)
    target_order = list(order_res.get("order") or [])
    for grp in order_res.get("cycles") or []:
        cycle_txt = " → ".join(grp + [grp[0]]) if len(grp) > 1 else grp[0]
        for gp in grp:
            unresolved.append({
                "kind": "cycle", "pkg": gp, "name": label(gp),
                "reason": "依赖 / 加载顺序循环：{}，无法确定正确加载顺序".format(cycle_txt),
            })
    # 各端同步后的预期本地顺序（用于判断是否需要修改 ModsConfig）
    def local_present(man, other_man, to_side):
        s = set(_active_list(man))
        for m in (man.get("mods") or {}).values():
            if rec_valid(m):
                s.add((m.get("pkg") or "").lower())
        for x in man.get("installedMods") or []:
            if x.get("valid", True) and x.get("pkg"):
                s.add(str(x.get("pkg")).strip().lower())
        for o in ops:
            if o["to"] == to_side:
                s.add(o["pkg"])
        for pin in preinstalled:
            if pin.get("to") == to_side:
                s.add(pin["pkg"])
        return s
    h_present = local_present(host_man, guest_man, "host")
    g_present = local_present(guest_man, host_man, "guest")
    h_target = [p for p in target_order if p in h_present]
    g_target = [p for p in target_order if p in g_present]
    order_changed = (h_target != h_active) or (g_target != g_active)
    order_info = {
        "target": target_order,
        "host_target": h_target,
        "guest_target": g_target,
        "changed": order_changed,
        "host_changed": h_target != h_active,
        "guest_changed": g_target != g_active,
        "inversions": [],
        "repaired": bool(order_res.get("repaired")),
        "cycles": list(order_res.get("cycles") or []),
        "preinstalled": list(preinstalled),
    }
    # 报告当前两端的依赖倒置（复用预索引，避免重复全量扫描清单）
    for side, active in (("host", h_active), ("guest", g_active)):
        pos = {p: i for i, p in enumerate(active)}
        for pkg in active:
            for dp in deps_map.get(pkg) or []:
                if dp in pos and pos[pkg] < pos[dp]:
                    order_info["inversions"].append({"side": side, "pkg": pkg, "dep": dp})

    # 游戏版本 / 官方 DLC（DLC 差异仅作为信息，不进入 unresolved 或异常统计）
    ga = host_man.get("game") or {}
    gb = guest_man.get("game") or {}
    if (ga.get("version") or "") != (gb.get("version") or ""):
        unresolved.append({"kind": "game", "pkg": "", "name": "游戏版本",
                           "reason": "游戏版本不一致（房主 {} / 好友 {}），无法通过 Mod 同步补齐".format(
                               ga.get("version") or "未知", gb.get("version") or "未知")})
    h_dlc_map = {(d.get("pkg") or "").strip().lower(): d
                 for d in (ga.get("dlcs") or []) if d.get("pkg")}
    g_dlc_map = {(d.get("pkg") or "").strip().lower(): d
                 for d in (gb.get("dlcs") or []) if d.get("pkg")}
    dlA, dlB = set(h_dlc_map), set(g_dlc_map)
    enabled_h = set(str(x).strip().lower() for x in (host_man.get("knownExpansions") or []) if x)
    enabled_g = set(str(x).strip().lower() for x in (guest_man.get("knownExpansions") or []) if x)

    def _dlc_rows(pkgs, mp):
        out = []
        for pkg in sorted(pkgs):
            nm = (mp.get(pkg) or {}).get("name") or pkg
            out.append({"pkg": pkg, "name": nm})
        return out

    dlc_mismatch = bool(dlA != dlB or enabled_h != enabled_g)
    dlc_info = {
        "mismatch": dlc_mismatch,
        "host_dlcs": _dlc_rows(dlA, h_dlc_map),
        "guest_dlcs": _dlc_rows(dlB, g_dlc_map),
        "only_host": _dlc_rows(dlA - dlB, h_dlc_map),
        "only_guest": _dlc_rows(dlB - dlA, g_dlc_map),
        "enabled_only_host": sorted(enabled_h - enabled_g),
        "enabled_only_guest": sorted(enabled_g - enabled_h),
        "note": MA.DLC_INFO_NOTE,
    }

    def _installed_count(man):
        rep = man.get("scanReport") or {}
        tot = rep.get("totals") or {}
        v = tot.get("valid")
        if v is None:
            inst = man.get("installedMods")
            if inst is not None:
                v = len([x for x in inst if x.get("valid", True)])
            else:
                v = len(man.get("mods") or {})
        return int(v or 0)

    ops_h2g = [o for o in ops if o["from"] == "host"]
    ops_g2h = [o for o in ops if o["from"] == "guest"]
    h_mod_active = [p for p in h_active if not MA.is_official_dlc(p)]
    g_mod_active = [p for p in g_active if not MA.is_official_dlc(p)]
    h_active_set, g_active_set = set(h_active), set(g_active)
    h_mod_set, g_mod_set = set(h_mod_active), set(g_mod_active)
    summary = {
        "host_active": len(h_mod_active), "guest_active": len(g_mod_active),
        "host_active_total": len(h_active), "guest_active_total": len(g_active),
        "host_installed": _installed_count(host_man),
        "guest_installed": _installed_count(guest_man),
        "common": len([p for p in all_pkgs if p in h_mod_set and p in g_mod_set]),
        "only_host": len([p for p in h_mod_active if p not in g_mod_set]),
        "only_guest": len([p for p in g_mod_active if p not in h_mod_set]),
        "ops_total": len(ops),
        "ops_host_to_guest": len(ops_h2g),
        "ops_guest_to_host": len(ops_g2h),
        "install_host_to_guest": len([o for o in ops_h2g if o["kind"] == "install"]),
        "install_guest_to_host": len([o for o in ops_g2h if o["kind"] == "install"]),
        "replace_host_to_guest": len([o for o in ops_h2g if o["kind"] == "replace"]),
        "replace_guest_to_host": len([o for o in ops_g2h if o["kind"] == "replace"]),
        "version_diff": len(ver_diff),
        "content_diff": len(content_diff),
        "conflicts": len(conflicts),
        "unresolved": len(unresolved),
        "duplicates": len(duplicates),
        "missing_or_corrupt": len(missing_or_corrupt),
        "deps_missing": len(deps_missing),
        "order_changed": bool(order_changed),
        "preinstalled": len(preinstalled),
        "extra_mods": len(extra_mods),
        "extra_host": len([x for x in extra_mods if x.get("side") == "host"]),
        "extra_guest": len([x for x in extra_mods if x.get("side") == "guest"]),
        "target": target_side or "",
        "total_bytes": sum(int(o.get("provider_bytes") or 0) for o in ops),
        "total_files": sum(int(o.get("provider_files") or 0) for o in ops),
    }
    return {
        "schema": SYNC_SCHEMA,
        "policy": policy,
        "target": target_side or "",
        "apply_order": bool(apply_order) or bool(target_side),
        "summary": summary,
        "dlc_info": dlc_info,
        "ops": ops,
        "extra_mods": extra_mods,
        "conflicts": conflicts,
        "unresolved": unresolved,
        "duplicates": duplicates,
        "missing_or_corrupt": missing_or_corrupt,
        "ver_diff": ver_diff,
        "content_diff": content_diff,
        "deps_missing": deps_missing,
        "order": order_info,
        "preinstalled": preinstalled,
        "game": {
            "host": {"version": ga.get("version") or "", "dlcs": sorted(dlA)},
            "guest": {"version": gb.get("version") or "", "dlcs": sorted(dlB)},
        },
    }


def format_plan(plan: dict) -> str:
    """把同步计划格式化成界面可读文本（真实计划内容，不做虚假描述）"""
    s = plan.get("summary") or {}
    target = plan.get("target") or ("host" if plan.get("policy") == "host"
                                    else ("guest" if plan.get("policy") == "guest" else ""))
    target_label = "房主" if target == "host" else ("好友" if target == "guest" else "")
    other_label = "好友" if target == "host" else ("房主" if target == "guest" else "")
    lines = []
    if target:
        lines.append("同步计划（对齐{}：以{}当前启用的 Mod 环境为最终目标）".format(target_label, target_label))
        lines.append("  说明：不属于目标环境的额外 Mod 不反向添加，也不删除本地文件；仅在{}停用并移出本次联机环境。".format(other_label))
    else:
        lines.append("同步计划（{}）".format(POLICY_LABEL.get(plan.get("policy"), plan.get("policy"))))
    lines.append("  Mod（不含官方 DLC）：房主启用 {} 个 / 好友启用 {} 个；共有 {}；仅房主 {} / 仅好友 {}".format(
        s.get("host_active", 0), s.get("guest_active", 0), s.get("common", 0),
        s.get("only_host", 0), s.get("only_guest", 0)))
    lines.append("  需要处理：共 {} 项（房主提供 → 好友 {} 项：安装 {} / 更新替换 {}；好友提供 → 房主 {} 项：安装 {} / 更新替换 {}）".format(
        s.get("ops_total", 0),
        s.get("ops_host_to_guest", 0), s.get("install_host_to_guest", 0), s.get("replace_host_to_guest", 0),
        s.get("ops_guest_to_host", 0), s.get("install_guest_to_host", 0), s.get("replace_guest_to_host", 0)))
    lines.append("  差异区分：版本不同 {} / 文件内容不同 {} / 文件缺失或损坏 {} / 重复 Mod {} / 额外 Mod {}".format(
        s.get("version_diff", 0), s.get("content_diff", 0), s.get("missing_or_corrupt", 0),
        s.get("duplicates", 0), s.get("extra_mods", len(plan.get("extra_mods") or []))))
    di = plan.get("dlc_info") or {}
    if di.get("mismatch"):
        def _dn(rows):
            names = [str(x.get("name") or x.get("pkg") or "").strip() for x in (rows or [])]
            return "、".join(n for n in names if n) or "无"
        lines.append("  官方 DLC（仅信息提示，不影响 Mod 对齐，不参与传输/安装）：仅房主 {} / 仅好友 {}".format(
            _dn(di.get("only_host")), _dn(di.get("only_guest"))))
        lines.append("    {}".format(di.get("note") or MA.DLC_INFO_NOTE))
    lines.append("  依赖缺失：{}    冲突跳过：{}    无法自动处理：{}".format(
        s.get("deps_missing", 0), s.get("conflicts", 0), s.get("unresolved", 0)))
    if plan.get("apply_order"):
        ch = plan.get("order", {}).get("changed")
        extra = ""
        if ch:
            inv = len(plan.get("order", {}).get("inversions") or [])
            extra = "（房主需调整：{}；好友需调整：{}；当前依赖倒置 {} 处）".format(
                "是" if plan.get("order", {}).get("host_changed") else "否",
                "是" if plan.get("order", {}).get("guest_changed") else "否", inv)
        if ch:
            lines.append("  加载顺序：同步后统一为目标环境的同一顺序 {}".format(extra))
        else:
            lines.append("  加载顺序：双方已一致，无需调整")
        if target:
            lines.append("  额外 Mod 处置：停用并移出联机环境，保留本地文件（不删除）")
    else:
        lines.append("  加载顺序：未统一（同步后保持各自 ModsConfig.xml 不变）")
    if plan.get("ops"):
        lines.append("")
        lines.append("操作预览（按实际方向）：")
        for o in plan["ops"]:
            arrow = "房主 → 好友" if o["from"] == "host" else "好友 → 房主"
            kind = "安装" if o["kind"] == "install" else (
                "更新版本" if o.get("diff") == "version" else "替换文件")
            lines.append("  [{}｜{}] {}（{}）  {:.1f} KB / {} 个文件  — {}".format(
                arrow, kind, o.get("name") or o["pkg"], o["pkg"],
                (o.get("provider_bytes") or 0) / 1024.0, o.get("provider_files") or 0, o.get("reason") or ""))
    else:
        lines.append("")
        lines.append("操作预览：无需传输文件")
    if plan.get("extra_mods"):
        lines.append("")
        lines.append("额外 Mod（不属于目标环境，仅停用并保留文件，不删除）：")
        for x in plan["extra_mods"][:30]:
            who = "房主" if x.get("side") == "host" else "好友"
            lines.append("  [{}额外] {}（{}）— 需要停用并移出本次联机环境，本地文件保留".format(
                who, x.get("name") or x.get("pkg"), x.get("pkg")))
        if len(plan["extra_mods"]) > 30:
            lines.append("  … 共 {} 个额外 Mod".format(len(plan["extra_mods"])))
    if plan.get("conflicts"):
        lines.append("")
        lines.append("冲突（不会自动修改）：")
        for c in plan["conflicts"][:20]:
            lines.append("  ! {}（{}）— {}".format(c.get("name") or c["pkg"], c["pkg"], c.get("reason")))
        if len(plan["conflicts"]) > 20:
            lines.append("  … 共 {} 个冲突".format(len(plan["conflicts"])))
    if plan.get("unresolved"):
        lines.append("")
        lines.append("无法自动处理：")
        for u in plan["unresolved"][:20]:
            lines.append("  - {} — {}".format(u.get("name") or u.get("pkg") or "提示", u.get("reason")))
        if len(plan["unresolved"]) > 20:
            lines.append("  … 共 {} 项".format(len(plan["unresolved"])))
    if plan.get("duplicates"):
        lines.append("")
        lines.append("Mod 重复（同 PackageId 多来源，计划仅使用主记录）：")
        for d in plan["duplicates"][:10]:
            lines.append("  - {}（{}）：房主 {} 份 / 好友 {} 份".format(
                d.get("name") or d["pkg"], d["pkg"], len(d.get("host") or []), len(d.get("guest") or [])))
    return "\n".join(lines)


# ================================================================== 帧协议（同步阶段）

def _configure_tcp_socket(sock) -> None:
    """扩大 TCP 收发缓冲并关闭 Nagle；失败不影响功能（部分平台不支持）。"""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUF_SIZE)
    except Exception:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUF_SIZE)
    except Exception:
        pass
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


class Conn:
    """同步阶段的全双工连接：JSON 控制帧 + 二进制数据块

    V2 并行传输会让多个发送线程共享同一条连接（帧级串行化，单帧不会交错），
    因此 _send_raw 增加独立锁；每条 Socket 仍只由一个接收线程读取。
    """

    def __init__(self, sock, cancel=None, diag=None,
                 send_timeout=None, recv_timeout=None):
        self.sock = sock
        self.cancel = cancel
        self.buf = bytearray()
        self.diag = diag
        self.send_timeout = (TRANSFER_STALL_TIMEOUT if send_timeout is None
                             else max(0.05, float(send_timeout)))
        self.recv_timeout = (TRANSFER_STALL_TIMEOUT if recv_timeout is None
                             else max(0.05, float(recv_timeout)))
        self._send_lock = threading.Lock()

    def _pump(self, timeout, cancel=None):
        _check_cancel(cancel if cancel is not None else self.cancel)
        if self.diag is not None:
            try:
                self.diag.set_socket_op("recv")
            except Exception:
                pass
        try:
            r, _, _ = select.select([self.sock], [], [], timeout)
        except (OSError, ValueError):
            raise SyncError("连接已断开（Socket 不可用）")
        if not r:
            return False
        try:
            data = self.sock.recv(262144)
        except socket.timeout:
            return False
        except OSError as e:
            raise SyncError("接收失败：{}".format(e))
        if not data:
            raise SyncError("连接被对方关闭")
        self.buf.extend(data)
        if self.diag is not None:
            try:
                self.diag.add_received(len(data))
            except Exception:
                pass
        return True

    def _read_exact(self, n, poll_cb=None, stall_timeout=None, waiting=None,
                    cancel=None):
        if stall_timeout is None:
            limit = self.recv_timeout
        else:
            limit = max(0.05, float(stall_timeout))
        if self.diag is not None and waiting:
            try:
                self.diag.set_waiting(waiting)
            except Exception:
                pass
        last = time.time()
        active_cancel = cancel if cancel is not None else self.cancel
        while len(self.buf) < n:
            _check_cancel(active_cancel)
            if poll_cb is not None:
                poll_cb()
            before = len(self.buf)
            try:
                got = self._pump(0.15, cancel=active_cancel)
            except SyncError as e:
                if str(e) == "连接被对方关闭" and len(self.buf) > 0:
                    raise SyncError("接收不完整：对方已关闭连接（已接收 {}/{} 字节）".format(
                        len(self.buf), n))
                raise
            if not got:
                if time.time() - last > limit:
                    msg = "接收超时（{} 秒未收到数据，已接收 {}/{} 字节）".format(
                        int(limit), len(self.buf), n)
                    if self.diag is not None:
                        try:
                            self.diag.note_timeout(
                                (self.diag.snapshot().get("phase") or "recv"), msg)
                        except Exception:
                            pass
                    raise SyncError(msg)
                continue
            if len(self.buf) != before:
                last = time.time()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _send_raw(self, body: bytes, waiting=None):
        data = struct.pack(">I", len(body)) + body
        view = memoryview(data)
        # 整帧持有连接发送锁：多线程块传输时保证帧边界不交错
        with self._send_lock:
            if self.diag is not None:
                try:
                    if waiting:
                        self.diag.set_waiting(waiting)
                    self.diag.set_socket_op("send")
                except Exception:
                    pass
            sent = 0
            last = time.time()
            while sent < len(view):
                _check_cancel(self.cancel)
                try:
                    n = self.sock.send(view[sent:])
                except socket.timeout:
                    if time.time() - last > self.send_timeout:
                        msg = "发送超时（{} 秒无进展，已发送 {}/{} 字节）".format(
                            int(self.send_timeout), sent, len(view))
                        if self.diag is not None:
                            try:
                                self.diag.note_timeout(
                                    (self.diag.snapshot().get("phase") or "send"), msg)
                            except Exception:
                                pass
                        raise SyncError(msg)
                    continue
                except OSError as e:
                    raise SyncError("发送失败：{}".format(e))
                if n <= 0:
                    raise SyncError("连接已断开")
                sent += n
                last = time.time()
                if self.diag is not None:
                    try:
                        self.diag.add_sent(n)
                    except Exception:
                        pass

    def send_msg(self, obj: dict, waiting=None):
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_raw(b"J" + raw, waiting=waiting)

    def send_chunk(self, header: dict, data: bytes, waiting=None):
        h = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(h) > 65535:
            raise SyncError("块头过大")
        self._send_raw(b"B" + struct.pack(">H", len(h)) + h + data, waiting=waiting)

    def recv_frame(self, poll_cb=None, cancel=None, stall_timeout=None, waiting=None):
        if cancel is not None and cancel.is_set():
            raise MA.TaskCancelled("用户手动停止")
        head = self._read_exact(4, poll_cb=poll_cb, stall_timeout=stall_timeout,
                                waiting=waiting, cancel=cancel)
        n = struct.unpack(">I", head)[0]
        if n <= 0 or n > MAX_MSG:
            raise SyncError("同步帧长度异常：{}".format(n))
        body = self._read_exact(n, poll_cb=poll_cb, stall_timeout=stall_timeout,
                                waiting=waiting or "frame_body", cancel=cancel)
        t = body[0:1]
        if t == b"J":
            try:
                return {"kind": "msg", "data": json.loads(body[1:].decode("utf-8"))}
            except Exception as e:
                raise SyncError("同步消息解析失败：{}".format(e))
        if t == b"B":
            if len(body) < 3:
                raise SyncError("二进制块格式错误")
            hl = struct.unpack(">H", body[1:3])[0]
            if 3 + hl > len(body):
                raise SyncError("二进制块头长度错误")
            try:
                hdr = json.loads(body[3:3 + hl].decode("utf-8"))
            except Exception as e:
                raise SyncError("二进制块头解析失败：{}".format(e))
            return {"kind": "bin", "header": hdr, "data": body[3 + hl:]}
        raise SyncError("未知同步帧类型")

    def recv_msg(self, poll_cb=None, cancel=None, stall_timeout=None,
                 waiting=None) -> dict:
        fr = self.recv_frame(poll_cb=poll_cb, cancel=cancel,
                              stall_timeout=stall_timeout, waiting=waiting)
        if fr.get("kind") != "msg":
            raise SyncError("同步协议错误：期望控制消息，收到二进制块")
        return fr["data"]


# ================================================================== 上下文 / 路径

def _session_ctx(runtime_root, role, local_man, peer_man, paths, cache_path, cancel=None):
    ts = time.strftime("%Y%m%d_%H%M%S") + "_" + ("host" if role == "host" else "guest")
    ctx = {
        "runtime_root": runtime_root,
        "role": role,
        "local_man": local_man,
        "peer_man": peer_man,
        "paths": dict(paths or {}),
        "cache_path": cache_path,
        "cancel": cancel,
        "tmp_dir": os.path.join(runtime_root, "mod_sync_tmp"),
        "stage_root": os.path.join(runtime_root, "mod_sync_stage"),
        "cache_dir": os.path.join(runtime_root, "mod_sync_cache"),
        "backup_root": os.path.join(runtime_root, "mod_sync_backups"),
        "backup_ts": ts,
        "touched_dirs": [],
    }
    for d in (ctx["tmp_dir"], ctx["cache_dir"], ctx["backup_root"]):
        os.makedirs(d, exist_ok=True)
    # 清理上次遗留的暂存目录（已校验完成的文件不在此目录）；断点续传的半成品在 mod_sync_tmp 中保留
    _rmtree(ctx["stage_root"])
    os.makedirs(ctx["stage_root"], exist_ok=True)
    return ctx


def _cache_path(ctx, sha: str) -> str:
    return os.path.join(ctx["cache_dir"], sha[:2], sha)


def _part_path(ctx, sha: str) -> str:
    return os.path.join(ctx["tmp_dir"], sha + ".part")


def _part_state_path(ctx, sha: str) -> str:
    return os.path.join(ctx["tmp_dir"], sha + ".partstate.json")


def _chunk_count(size: int, chunk_size: int = TRANSFER_CHUNK_SIZE) -> int:
    size = int(size or 0)
    return (size + chunk_size - 1) // chunk_size if size > 0 else 0


def _chunk_bounds(idx: int, size: int, chunk_size: int = TRANSFER_CHUNK_SIZE):
    off = int(idx) * chunk_size
    return off, max(0, min(chunk_size, int(size) - off))


def _save_part_state(ctx, sha: str, size: int, completed: dict,
                     chunk_size: int = TRANSFER_CHUNK_SIZE) -> None:
    """原子写入已完成块状态；只保存已通过 CRC 校验的数据块。"""
    if not ctx or not sha or len(sha) != 64:
        return
    sp = _part_state_path(ctx, sha)
    tmp = sp + ".tmp"
    payload = {
        "v": RESUME_STATE_VERSION,
        "sha": sha,
        "size": int(size or 0),
        "chunk_size": int(chunk_size),
        "completed": {str(int(k)): int(v) for k, v in (completed or {}).items()},
    }
    try:
        _ensure_parent(sp)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, sp)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _load_v2_resume(ctx, sha: str, size: int, cancel=None) -> dict:
    """读取并逐块复核断点状态。

    返回 idx -> crc32。只有「状态里记录过 + 临时文件仍有该块 + 重新读取 CRC32 一致」
    的块才被视为完成；不能只凭状态文件或字节长度判断。
    """
    size = int(size or 0)
    cs = TRANSFER_CHUNK_SIZE
    total = _chunk_count(size, cs)
    pp = _part_path(ctx, sha)
    state_file = _part_state_path(ctx, sha)
    raw = None
    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = None
    completed = {}
    verified = {}
    if isinstance(raw, dict) and int(raw.get("v") or 0) == RESUME_STATE_VERSION \
            and raw.get("sha") == sha and int(raw.get("size") or 0) == size \
            and int(raw.get("chunk_size") or 0) == cs:
        try:
            for k, v in (raw.get("completed") or {}).items():
                idx = int(k)
                if 0 <= idx < total:
                    completed[idx] = int(v) & 0xFFFFFFFF
        except Exception:
            completed = {}
    if completed and os.path.isfile(pp):
        try:
            ps = os.path.getsize(pp)
            with open(pp, "rb") as fh:
                for idx in sorted(completed):
                    _check_cancel(cancel)
                    off, ln = _chunk_bounds(idx, size, cs)
                    if ln <= 0 or off + ln > ps:
                        continue
                    fh.seek(off)
                    data = fh.read(ln)
                    if len(data) == ln and (zlib.crc32(data) & 0xFFFFFFFF) == completed[idx]:
                        verified[idx] = completed[idx]
        except MA.TaskCancelled:
            raise
        except OSError:
            verified = {}
    elif not raw and os.path.isfile(pp) and total > 0:
        # 旧版本只留下连续 .part：迁移为块状态，但会立即重新计算每个完整块的 CRC32
        try:
            ps = os.path.getsize(pp)
            full = min(total, ps // cs)
            if full > 0:
                with open(pp, "rb") as fh:
                    for idx in range(full):
                        _check_cancel(cancel)
                        off, ln = _chunk_bounds(idx, size, cs)
                        if ln != cs:
                            continue
                        fh.seek(off)
                        data = fh.read(ln)
                        if len(data) == ln:
                            verified[idx] = zlib.crc32(data) & 0xFFFFFFFF
        except MA.TaskCancelled:
            raise
        except OSError:
            verified = {}
    return verified


def _cache_and_place_part(pp: str, cpath: str, dst: str, size: int = 0) -> bool:
    """把已校验的 .part 放入缓存和暂存目录：同卷优先硬链接 + 原子移动，避免复制大文件两遍。"""
    try:
        _ensure_parent(cpath)
        # 传入的 pp 已完成整文件 SHA-256 校验；缓存一律用这份内容覆盖，避免旧缓存长度相同但内容损坏
        try:
            if os.path.exists(cpath):
                os.remove(cpath)
        except OSError:
            pass
        try:
            os.link(pp, cpath)
        except Exception:
            try:
                shutil.copy2(pp, cpath)
            except Exception:
                pass
        try:
            _ensure_parent(dst)
            if os.path.exists(dst):
                os.remove(dst)
        except OSError:
            pass
        try:
            os.replace(pp, dst)
            return True
        except OSError:
            try:
                shutil.copy2(pp, dst)
                try:
                    os.remove(pp)
                except OSError:
                    pass
                return True
            except Exception:
                return False
    except Exception:
        return False


def _is_compressible_name(rel: str, size: int) -> bool:
    if int(size or 0) < MIN_COMPRESS_SIZE:
        return False
    low = str(rel or "").lower()
    ext = os.path.splitext(low)[1]
    if ext in PRECOMPRESSED_EXTS:
        return False
    if ext in COMPRESSIBLE_EXTS or low.endswith(".about"):
        return True
    return False


def _compress_chunk(data: bytes, rel: str):
    """仅对文本类小块快速 zlib 压缩；不适合或失败时原样返回，不影响同步。"""
    if not data or not _is_compressible_name(rel, len(data)):
        return data, ""
    try:
        c = zlib.compress(data, 1)
        if len(c) < int(len(data) * COMPRESS_RATIO_LIMIT):
            return c, "zlib"
    except Exception:
        pass
    return data, ""


def _decompress_chunk(payload: bytes, enc: str, expected_len: int) -> bytes:
    if not enc:
        if len(payload) != int(expected_len):
            raise ValueError("块长度不一致")
        return payload
    if enc == "zlib":
        data = zlib.decompress(payload)
        if len(data) != int(expected_len):
            raise ValueError("解压后块长度不一致")
        return data
    raise ValueError("不支持的块压缩类型：{}".format(enc))


def _visible_mods_root(paths: dict) -> str:
    """RimWorld 真正会扫描的本地 Mods 目录：游戏安装目录下的 Mods。"""
    paths = paths or {}
    try:
        gd = MA.resolve_game_dir(paths)
    except Exception:
        gd = ""
    if gd:
        return os.path.join(gd, "Mods")
    return (paths.get("mods") or "").strip()


def _path_under(path: str, root: str) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(path))
        r = os.path.normcase(os.path.abspath(root))
        return p == r or p.startswith(r + os.sep)
    except Exception:
        return False


def _safe_folder_name(name: str, fallback: str = "mod") -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "")).strip("._")
    return (s or fallback)[:80]


def dest_path_for(receiver_man: dict, provider_rec: dict) -> str:
    """计算接收方本地目标目录。

    RimWorld 只加载「游戏目录/Mods 下的本地 Mod」与「Steam 已订阅的创意工坊条目」；
    直接把文件写进 workshop/content/294100/<id> 并不会让 Steam/游戏识别该 Mod
    （尤其未订阅的残留目录），因此：
      * 接收方已有同 PackageId 的可见 Mod（已订阅工坊或游戏目录 Mods）→ 原地替换；
      * 否则工坊来源的 Mod 安装到接收方游戏目录 Mods/MCON_<workshopId>/；
        本地 Mods 来源安装到接收方游戏目录 Mods/<folder>/。
    未订阅的工坊目录不删除、不覆盖，保持原样。
    """
    paths = receiver_man.get("paths") or {}
    src = provider_rec.get("src") or ""
    pkg = str(provider_rec.get("pkg") or "").strip().lower()
    game_mods = _visible_mods_root(paths)
    ws_roots = []
    if (paths.get("workshop") or "").strip():
        ws_roots.append(paths.get("workshop"))
    ws_roots.extend(x for x in (paths.get("workshop_extra") or []) if x)

    # 1) 已有同 PackageId 的游戏可见记录：在其原位置替换（保留路径与备份机制）
    if pkg:
        for m in (receiver_man.get("mods") or {}).values():
            if str(m.get("pkg") or "").strip().lower() != pkg:
                continue
            p = str(m.get("path") or "").strip()
            if not p or m.get("missingDir") or m.get("missingAbout"):
                continue
            msrc = m.get("src") or m.get("root_kind") or ""
            if msrc == "data":
                raise SyncError("不能替换游戏官方内容（{}）".format(pkg))
            if msrc == "mods" and game_mods and _path_under(p, game_mods):
                return os.path.normpath(os.path.abspath(p))
            if msrc == "workshop" and any(_path_under(p, r) for r in ws_roots):
                return os.path.normpath(os.path.abspath(p))

    # 2) 新安装：写入 RimWorld 一定会扫描的游戏目录 Mods
    if src == "workshop":
        if not game_mods:
            raise SyncError("接收方没有设置游戏 Mods 目录，无法安装创意工坊 Mod")
        wid = str(provider_rec.get("workshopId") or "").strip()
        if wid and wid.isdigit():
            folder = "MCON_" + wid
        else:
            folder = "MCON_" + _safe_folder_name(
                provider_rec.get("folder") or pkg or "workshop")
    elif src == "mods":
        if not game_mods:
            raise SyncError("接收方没有设置游戏 Mods 目录，无法安装本地 Mod")
        folder = str(provider_rec.get("folder") or "")
    else:
        raise SyncError("不支持自动同步该来源的 Mod（{}）".format(src or "未知"))
    if not folder or any(x in folder for x in ("..", "/", "\\", ":")):
        raise SyncError("非法的目标目录名：{}".format(folder))
    return os.path.join(game_mods, folder)


def _build_hash_index(ctx, local_man):
    """sha256 -> 本地文件路径：本地清单中的文件 + MCON 同步缓存文件（用于重复文件复用）"""
    idx = {}
    # 1) 本地清单（所有启用 Mod 的文件）
    for m in (local_man.get("mods") or {}).values():
        root = m.get("path") or ""
        if not root or m.get("missingDir"):
            continue
        for f in m.get("files") or []:
            sha = f.get("sha") or ""
            rel = f.get("p") or ""
            if sha and len(sha) == 64 and rel and sha not in idx:
                idx[sha] = os.path.join(root, rel.replace("/", os.sep))
    # 2) MCON 同步缓存
    cdir = ctx.get("cache_dir") or ""
    if cdir and os.path.isdir(cdir):
        for sub in os.listdir(cdir):
            sd = os.path.join(cdir, sub)
            if not os.path.isdir(sd):
                continue
            for name in os.listdir(sd):
                if len(name) == 64 and name not in idx:
                    idx[name] = os.path.join(sd, name)
    return idx


# ================================================================== 清单交换（同步会话内复用 V3 协议）

def _server_exchange_manifest(conn, mine, cancel, emit, log, diag=None,
                              recv_timeout=None, send_timeout=None):
    rto = MANIFEST_TIMEOUT if recv_timeout is None else max(0.05, float(recv_timeout))
    sto = MANIFEST_TIMEOUT if send_timeout is None else max(0.05, float(send_timeout))

    def _stage(name, text, waiting=""):
        if diag is not None:
            try:
                diag.set_phase(name, waiting)
            except Exception:
                pass
        emit({"type": "stage", "stage": name, "text": text,
              "diag": diag.snapshot() if diag is not None else {}})

    _stage("recv_manifest", "正在接收对方清单（等待清单头）…", "manifest_begin")
    first = MA.recv_frame(conn, cancel=cancel, stall_timeout=rto,
                          diag=diag, phase="recv_manifest")
    if first.get("t") != "manifest_begin":
        raise SyncError("对方没有按协议发送清单")
    raw_kb = int((first.get("raw") or 0) / 1024)
    log("[mod] 接收好友清单：{} KB".format(raw_kb))
    _stage("recv_manifest", "正在接收对方清单（约 {} KB）…".format(raw_kb), "manifest_chunk")
    total = int(first.get("total") or 1)

    def on_chunk(got, tot):
        emit({"type": "manifest_progress", "dir": "recv", "got": got, "total": tot})

    def on_parse():
        _stage("parse_manifest", "正在解析对方清单（校验 SHA-1 并还原完整数据）…",
               "parse_manifest")

    peer = MA._collect_manifest(conn, first, on_chunk=on_chunk, cancel=cancel,
                                stall_timeout=rto, diag=diag, phase="recv_manifest",
                                on_parse=on_parse)
    if diag is not None:
        diag.set_waiting("send_ack")
    MA.send_frame(conn, {"t": "ack", "ok": True}, cancel=cancel,
                  timeout=sto, diag=diag, phase="send_manifest")
    frames = list(MA._manifest_frames(mine))
    raw_len = MA._manifest_raw_len(mine)
    _stage("send_manifest", "正在发送本机清单（约 {} KB，共 {} 个分片）…".format(
        int(raw_len / 1024), len(frames)), "send_manifest")
    for i, fr in enumerate(frames, 1):
        MA.send_frame(conn, fr, cancel=cancel, timeout=sto,
                      diag=diag, phase="send_manifest")
        emit({"type": "manifest_progress", "dir": "send", "got": i, "total": len(frames)})
    _stage("send_manifest", "本机清单已发送，正在等待对方确认接收…", "ack")
    ack = MA.recv_frame(conn, cancel=cancel, stall_timeout=rto,
                        diag=diag, phase="send_manifest")
    if ack.get("t") != "ack":
        raise SyncError("对方没有确认收到清单")
    return peer


def _client_exchange_manifest(conn, mine, cancel, emit, log, diag=None,
                              recv_timeout=None, send_timeout=None):
    rto = MANIFEST_TIMEOUT if recv_timeout is None else max(0.05, float(recv_timeout))
    sto = MANIFEST_TIMEOUT if send_timeout is None else max(0.05, float(send_timeout))

    def _stage(name, text, waiting=""):
        if diag is not None:
            try:
                diag.set_phase(name, waiting)
            except Exception:
                pass
        emit({"type": "stage", "stage": name, "text": text,
              "diag": diag.snapshot() if diag is not None else {}})

    frames = list(MA._manifest_frames(mine))
    raw_len = MA._manifest_raw_len(mine)
    _stage("send_manifest", "正在发送本机清单（约 {} KB，共 {} 个分片）…".format(
        int(raw_len / 1024), len(frames)), "send_manifest")
    for i, fr in enumerate(frames, 1):
        MA.send_frame(conn, fr, cancel=cancel, timeout=sto,
                      diag=diag, phase="send_manifest")
        emit({"type": "manifest_progress", "dir": "send", "got": i, "total": len(frames)})
    _stage("send_manifest", "本机清单已发送，正在等待对方确认接收…", "ack")
    ack = MA.recv_frame(conn, cancel=cancel, stall_timeout=rto,
                        diag=diag, phase="send_manifest")
    if ack.get("t") != "ack":
        raise SyncError("对方没有确认收到清单")
    _stage("recv_manifest", "正在接收对方清单（等待清单头）…", "manifest_begin")
    first = MA.recv_frame(conn, cancel=cancel, stall_timeout=rto,
                          diag=diag, phase="recv_manifest")
    if first.get("t") != "manifest_begin":
        raise SyncError("对方没有按协议发送清单")
    total = int(first.get("total") or 1)
    _stage("recv_manifest", "正在接收对方清单（约 {} KB）…".format(
        int((first.get("raw") or 0) / 1024)), "manifest_chunk")

    def on_chunk(got, tot):
        emit({"type": "manifest_progress", "dir": "recv", "got": got, "total": tot})

    def on_parse():
        _stage("parse_manifest", "正在解析对方清单（校验 SHA-1 并还原完整数据）…",
               "parse_manifest")

    peer = MA._collect_manifest(conn, first, on_chunk=on_chunk, cancel=cancel,
                                stall_timeout=rto, diag=diag, phase="recv_manifest",
                                on_parse=on_parse)
    if diag is not None:
        diag.set_waiting("send_ack")
    MA.send_frame(conn, {"t": "ack", "ok": True}, cancel=cancel,
                  timeout=sto, diag=diag, phase="parse_manifest")
    return peer


# ================================================================== 确认阶段

class _ConfirmDone(Exception):
    pass


def _confirm_phase(conn: Conn, side, confirm_evt, reject_evt, emit, log, cancel,
                   confirm_timeout=None):
    """双方都点击「确认并开始同步」后才继续；任一方取消/拒绝则中止"""
    local_sent = False
    peer_confirmed = False
    limit = CONFIRM_TIMEOUT if confirm_timeout is None else max(0.05, float(confirm_timeout))

    def poll_cb():
        nonlocal local_sent
        if local_sent:
            return
        if reject_evt is not None and reject_evt.is_set():
            try:
                conn.send_msg({"t": "reject"}, waiting="reject")
            except Exception:
                pass
            raise MA.TaskCancelled("用户取消同步")
        if confirm_evt is not None and confirm_evt.is_set():
            conn.send_msg({"t": "confirm"}, waiting="confirm")
            local_sent = True
            emit({"type": "confirmed_local"})
            if peer_confirmed:
                raise _ConfirmDone()

    if conn.diag is not None:
        try:
            conn.diag.set_phase("confirm", "confirm")
        except Exception:
            pass
    emit({"type": "stage", "stage": "confirm", "text": "同步计划已生成，等待你与对方确认…"})
    while True:
        _check_cancel(cancel)
        try:
            poll_cb()
        except _ConfirmDone:
            break
        if local_sent and peer_confirmed:
            break
        try:
            fr = conn.recv_frame(poll_cb=poll_cb, cancel=cancel,
                                 stall_timeout=limit, waiting="confirm")
        except _ConfirmDone:
            break
        except SyncError as e:
            if "接收超时" in str(e):
                raise SyncError("等待对方确认超时（{} 秒）".format(int(limit)))
            raise
        if fr.get("kind") != "msg":
            raise SyncError("确认阶段收到异常数据")
        m = fr["data"]
        t = m.get("t")
        if t == "confirm":
            peer_confirmed = True
            emit({"type": "confirmed_peer"})
            if local_sent:
                break
        elif t == "reject":
            raise SyncError("对方取消了本次同步")
        elif t == "cancel":
            raise MA.TaskCancelled("对方中止了同步")
        else:
            raise SyncError("确认阶段收到未知消息：{}".format(t))
    log("[mod] 双方已确认同步计划，开始传输")
    if conn.diag is not None:
        try:
            conn.diag.set_phase("transfer", "op")
        except Exception:
            pass
    emit({"type": "stage", "stage": "transfer", "text": "双方已确认，开始传输…"})


# ================================================================== 进度

_ETA_RATE_WINDOW = 3.0
_ETA_RATE_MIN_SPAN = 0.40
_ETA_RATE_MIN_BYTES = 1024
_ETA_SMALL_REMAIN = 256 * 1024
_ETA_IDLE_SEC = 3.0


class _Stats:
    def __init__(self, total_bytes=0, total_files=0):
        self.t0 = time.time()
        self.last_emit = 0.0
        self._raw_total = max(0, int(total_bytes or 0))
        self.total_bytes = max(1, self._raw_total)
        self.total_files = int(total_files or 0)
        self.bytes_processed = 0
        self.bytes_network = 0
        self.files_done = 0
        self.files_reused = 0
        self.files_sent = 0
        self.files_received = 0
        self.files_retries = 0
        self.resumed_files = 0
        self.ops_done = 0
        self.ops_failed = 0
        self.ops_total = 0
        self.failures = []
        # 真实字节的滑动窗口采样：用于平滑实时速度与 ETA，避免瞬时抖动/样本不足导致离谱数值
        self._samples = deque([(self.t0, 0, 0)])
        self._rate_span = 0.0
        self._rate_dn = 0
        self._rate_dp = 0
        self._last_data_t = self.t0
        self.speed = 0.0
        self.processed_speed = 0.0
        self.avg_speed = 0.0
        self.lock = threading.RLock()
        self.concurrency = 0
        self.retrying = False
        self.blocked = False
        self.compress_saved = 0
        self.channels = 1
        self.tunnel_type = "unknown"
        self.phase = "准备"

    def add_bytes(self, network=0, processed=0, compressed_saved=0):
        with self.lock:
            if network:
                self.bytes_network += int(network)
            if processed:
                self.bytes_processed += int(processed)
            if compressed_saved:
                self.compress_saved += int(compressed_saved)
            if network or processed:
                self._last_data_t = time.time()

    def reset_transfer_clock(self, now=None):
        """传输真正开始时重置计时与滑动窗口，避免把等待确认的时间算进速度/ETA。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            self.t0 = now
            self.last_emit = 0.0
            self._last_data_t = now
            self._samples = deque([(now, self.bytes_network, self.bytes_processed)])
            self._rate_span = 0.0
            self._rate_dn = 0
            self._rate_dp = 0
            self.speed = 0.0
            self.processed_speed = 0.0
            self.avg_speed = 0.0

    def tick_speed(self, now=None):
        with self.lock:
            now = time.time() if now is None else float(now)
            if now - self._samples[-1][0] < 0.04:
                self._samples[-1] = (now, self.bytes_network, self.bytes_processed)
            else:
                self._samples.append((now, self.bytes_network, self.bytes_processed))
            while len(self._samples) > 2 and \
                    (now - self._samples[1][0]) >= _ETA_RATE_WINDOW:
                self._samples.popleft()
            t0s, n0, p0 = self._samples[0]
            t1s, n1, p1 = self._samples[-1]
            span = max(0.0, t1s - t0s)
            dn = max(0, n1 - n0)
            dp = max(0, p1 - p0)
            self._rate_span = span
            self._rate_dn = dn
            self._rate_dp = dp
            if span >= _ETA_RATE_MIN_SPAN and dn > 0:
                self.speed = float(dn) / span
            else:
                self.speed = 0.0
            if span >= _ETA_RATE_MIN_SPAN and dp > 0:
                self.processed_speed = float(dp) / span
            else:
                self.processed_speed = 0.0
            elapsed = max(0.0, now - self.t0)
            if elapsed >= _ETA_RATE_MIN_SPAN and self.bytes_network > 0:
                self.avg_speed = float(self.bytes_network) / elapsed
            else:
                self.avg_speed = 0.0
            return self.speed

    def eta_snapshot(self, now=None):
        """返回 (state, eta_sec)：仅用真实已完成字节与稳定窗口吞吐计算，样本不足时不猜。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            elapsed = max(0.0, now - self.t0)
            raw_total = self._raw_total
            processed = self.bytes_processed
            remaining = max(0, raw_total - processed) if raw_total > 0 else 0
            if raw_total > 0 and processed >= raw_total:
                return "done", 0.0
            if elapsed >= 1.0 and (now - self._last_data_t) >= _ETA_IDLE_SEC:
                return "waiting", -1.0
            if raw_total > 0 and remaining <= _ETA_SMALL_REMAIN and elapsed >= 0.15 \
                    and (processed > 0 or self.bytes_network > 0):
                return "soon", -1.0
            min_sample = min(_ETA_RATE_MIN_BYTES, max(1, raw_total))
            if elapsed < 0.5 or self._rate_span < _ETA_RATE_MIN_SPAN \
                    or self._rate_dp < min_sample or self.processed_speed <= 0:
                return "calculating", -1.0
            eta = float(remaining) / self.processed_speed
            if eta < 0.75:
                return "soon", eta
            return "ok", eta


def _emit_progress(emit, stats: _Stats, force=False, **kw):
    # 串行化进度节流与速度统计；emit 回调在锁内只做快速 UI 事件入队
    with stats.lock:
        return _emit_progress_inner(emit, stats, force=force, **kw)


def _emit_progress_inner(emit, stats: _Stats, force=False, **kw):
    now = time.time()
    if not force and (now - stats.last_emit) < PROGRESS_MIN_INTERVAL:
        return
    stats.last_emit = now
    speed = stats.tick_speed(now)
    eta_state, eta_sec = stats.eta_snapshot(now)
    overall = min(1.0, float(stats.bytes_processed) / float(stats.total_bytes)) if stats.total_bytes else 0.0
    ev = {
        "type": "progress",
        "overall": overall,
        "cum_bytes": stats.bytes_processed,
        "network_bytes": stats.bytes_network,
        "speed": speed,
        "avg_speed": stats.avg_speed,
        "processed_speed": stats.processed_speed,
        "eta_state": eta_state,
        "eta_sec": eta_sec,
        "elapsed": now - stats.t0,
        "files_done": stats.files_done,
        "files_reused": stats.files_reused,
        "files_sent": stats.files_sent,
        "files_received": stats.files_received,
        "files_retries": stats.files_retries,
        "resumed_files": stats.resumed_files,
        "done_ops": stats.ops_done,
        "failed_ops": stats.ops_failed,
        "total_ops": stats.ops_total,
        "pending_ops": max(0, stats.ops_total - stats.ops_done - stats.ops_failed),
        "total_bytes": stats.total_bytes,
        "concurrency": int(getattr(stats, "concurrency", 0) or 0),
        "retrying": bool(getattr(stats, "retrying", False)),
        "blocked": bool(getattr(stats, "blocked", False)),
        "compress_saved": int(getattr(stats, "compress_saved", 0) or 0),
        "channels": int(getattr(stats, "channels", 1) or 1),
        "tunnel_type": getattr(stats, "tunnel_type", "unknown") or "unknown",
        "phase": getattr(stats, "phase", "准备") or "准备",
    }
    ev.update(kw)
    emit(ev)


# ================================================================== 传输：发送方 / 接收方

def _op_dir_label(op, side):
    if op.get("from") == side:
        return "发送"
    return "接收"


def _sender_op(con: Conn, op, side, sender_man, emit, stats: _Stats, cancel) -> dict:
    rec = (sender_man.get("mods") or {}).get(op.get("provider_key") or "")
    if not rec:
        con.send_msg({"t": "op_begin", "idx": op["idx"], "pkg": op["pkg"]})
        con.send_msg({"t": "op_error", "idx": op["idx"], "error": "本机缺少该 Mod 记录"})
        try:
            con.recv_msg(cancel=cancel)
        except Exception:
            pass
        return {"ok": False, "error": "本机缺少该 Mod 记录"}
    root = rec.get("path") or ""
    con.send_msg({"t": "op_begin", "idx": op["idx"], "pkg": op["pkg"],
                  "name": op.get("name"), "kind": op.get("kind"),
                  "files_total": int(rec.get("fileCount") or 0)})
    offers = []
    err = ""
    for f in rec.get("files") or []:
        _check_cancel(cancel)
        rel = f.get("p") or ""
        size = int(f.get("s") or 0)
        sha = f.get("sha") or ""
        if not _safe_rel(rel):
            err = "非法文件路径：{}".format(rel)
            break
        full = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.isfile(full):
            err = "本机 Mod 文件缺失：{}".format(rel)
            break
        if not sha or len(sha) != 64:
            sha = MA.Scanner._sha256(full, cancel=cancel)
            if sha == "ERR":
                err = "读取本机文件失败：{}".format(rel)
                break
        offers.append({"rel": rel, "size": size, "sha": sha})
    if err:
        con.send_msg({"t": "op_error", "idx": op["idx"], "error": err})
        try:
            con.recv_msg(cancel=cancel)
        except Exception:
            pass
        return {"ok": False, "error": err}
    con.send_msg({"t": "file_offer", "files": offers})
    msg = con.recv_msg(cancel=cancel)
    if msg.get("t") != "file_need":
        return {"ok": False, "error": msg.get("error") or "接收方中止"}
    need = msg.get("need") or []
    reused_bytes = int(msg.get("reuse_bytes") or 0)
    stats.files_reused += int(msg.get("reused_files") or 0)
    stats.bytes_processed += reused_bytes
    _emit_progress(emit, stats, force=True, op_idx=op["idx"], pkg=op["pkg"],
                   name=op.get("name"), direction=_op_dir_label(op, side), file="", file_done=0, file_size=0)
    for item in need:
        _check_cancel(cancel)
        rel = item.get("rel") or ""
        size = int(item.get("size") or 0)
        sha = item.get("sha") or ""
        offset = int(item.get("offset") or 0)
        if offset < 0 or offset > size:
            offset = 0
        full = os.path.join(root, rel.replace("/", os.sep))
        if not _safe_rel(rel) or not os.path.isfile(full):
            con.send_msg({"t": "op_error", "idx": op["idx"], "error": "本机文件缺失：{}".format(rel)})
            resp = con.recv_msg(cancel=cancel)
            return {"ok": False, "error": resp.get("error") or "本机文件缺失：{}".format(rel)}
        sent_ok = False
        last_err = ""
        for attempt in range(3):
            _check_cancel(cancel)
            try:
                with open(full, "rb") as fh:
                    fh.seek(offset)
                    con.send_msg({"t": "file_begin", "rel": rel, "size": size, "sha": sha, "offset": offset})
                    pos = offset
                    _emit_progress(emit, stats, force=True, op_idx=op["idx"], pkg=op["pkg"],
                                   name=op.get("name"), direction=_op_dir_label(op, side),
                                   file=rel, file_done=pos, file_size=size)
                    while pos < size:
                        _check_cancel(cancel)
                        data = fh.read(min(CHUNK_SIZE, size - pos))
                        if not data:
                            break
                        con.send_chunk({"sha": sha, "rel": rel, "off": pos}, data)
                        pos += len(data)
                        stats.bytes_network += len(data)
                        stats.bytes_processed += len(data)
                        _emit_progress(emit, stats, op_idx=op["idx"], pkg=op["pkg"],
                                       name=op.get("name"), direction=_op_dir_label(op, side),
                                       file=rel, file_done=pos, file_size=size)
                    if pos < size:
                        raise SyncError("本机文件长度异常（可能被修改）：{}".format(rel))
                    con.send_msg({"t": "file_end", "rel": rel, "sha": sha, "size": size})
            except SyncError:
                raise
            except MA.TaskCancelled:
                raise
            except Exception as e:
                raise SyncError("发送失败：{}".format(e))
            resp = con.recv_msg(cancel=cancel)
            if resp.get("t") == "file_ok":
                stats.files_sent += 1
                sent_ok = True
                break
            if resp.get("t") == "file_bad":
                stats.files_retries += 1
                last_err = resp.get("error") or "接收方校验失败"
                offset = 0
                if attempt >= 2:
                    break
                emit({"type": "stage", "stage": "retry",
                      "text": "文件校验失败，重试：{}".format(rel)})
                continue
            if resp.get("t") in ("op_error", "op_result"):
                return {"ok": False, "error": resp.get("error") or "接收方中止"}
            raise SyncError("同步协议错误：{}".format(resp.get("t")))
        if not sent_ok:
            con.send_msg({"t": "op_error", "idx": op["idx"],
                          "error": "文件传输校验失败：{}（{}）".format(rel, last_err)})
            resp = con.recv_msg(cancel=cancel)
            return {"ok": False, "error": resp.get("error") or "文件校验失败：{}".format(rel)}
    con.send_msg({"t": "op_end", "idx": op["idx"]})
    res = con.recv_msg(cancel=cancel)
    if res.get("t") != "op_result":
        raise SyncError("同步协议错误：期望 op_result，收到 {}".format(res.get("t")))
    return {"ok": bool(res.get("ok")), "error": res.get("error") or "", "dest": res.get("dest") or ""}


def _install_dir(ctx, op, prow, receiver_man, stage_dir, cancel) -> str:
    dest = dest_path_for(receiver_man, prow)
    parent = os.path.dirname(dest)
    os.makedirs(parent, exist_ok=True)
    olds = []
    for m in (receiver_man.get("mods") or {}).values():
        if (m.get("pkg") or "").lower() != op["pkg"].lower():
            continue
        p = m.get("path") or ""
        if p and os.path.isdir(p) and os.path.abspath(p) not in [os.path.abspath(x) for x in olds]:
            olds.append(p)
    if os.path.isdir(dest) and os.path.abspath(dest) not in [os.path.abspath(x) for x in olds]:
        olds.append(dest)
    broot = os.path.join(ctx["backup_root"], ctx["backup_ts"])
    backed = []
    backup_used = ""
    placed_started = False
    temp_dest = os.path.join(parent, ".mcsync_new_{}_{}".format(
        os.path.basename(dest.rstrip("\\/")), int(time.time() * 1000)))
    try:
        # 1) 先完整备份将被替换/移除的旧目录（复制，不动原件，直到备份完成）
        for d in olds:
            _check_cancel(cancel)
            folder = os.path.basename(d.rstrip("\\/")) or "mod"
            safe_pkg = re.sub(r"[^A-Za-z0-9_.-]", "_", op["pkg"])[:80] or "mod"
            bdest = os.path.join(broot, "mods", safe_pkg, folder)
            n = 1
            while os.path.exists(bdest):
                bdest = os.path.join(broot, "mods", safe_pkg, "{}_{}".format(folder, n))
                n += 1
            os.makedirs(os.path.dirname(bdest), exist_ok=True)
            shutil.copytree(d, bdest)
            backed.append((d, bdest))
        backup_used = broot if backed else ""
        # 2) 复制新内容到目标同卷的临时目录，再原子改名替换
        _check_cancel(cancel)
        _rmtree(temp_dest)
        shutil.copytree(stage_dir, temp_dest)
        _check_cancel(cancel)
        placed_started = True
        for d, _ in backed:
            if os.path.isdir(d):
                _rmtree(d)
        if os.path.exists(dest):
            _rmtree(dest)
        try:
            os.replace(temp_dest, dest)
        except OSError:
            if os.path.isdir(dest):
                _rmtree(dest)
            os.rename(temp_dest, dest)
        ctx.setdefault("touched_dirs", []).append(dest)
        return backup_used
    except Exception as e:
        # 失败回滚：删除半成品，恢复备份的原目录（未开始替换时不动原目录）
        try:
            _rmtree(temp_dest)
        except Exception:
            pass
        if placed_started:
            try:
                if os.path.isdir(dest):
                    _rmtree(dest)
            except Exception:
                pass
            for d, b in backed:
                try:
                    if not os.path.isdir(d) and os.path.isdir(b):
                        os.makedirs(os.path.dirname(d), exist_ok=True)
                        shutil.copytree(b, d)
                except Exception:
                    pass
        if isinstance(e, MA.TaskCancelled):
            raise
        raise SyncError("安装 Mod 失败（已回滚本地旧目录）：{}".format(e))


def _receiver_op(con: Conn, op, side, host_man, guest_man, receiver_man, ctx,
                 emit, stats: _Stats, cancel) -> dict:
    msg = con.recv_msg(cancel=cancel)
    if msg.get("t") == "op_error":
        err = msg.get("error") or "发送方出错"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    if msg.get("t") != "op_begin":
        raise SyncError("同步协议错误：期望 op_begin，收到 {}".format(msg.get("t")))
    msg2 = con.recv_msg(cancel=cancel)
    if msg2.get("t") == "op_error":
        err = msg2.get("error") or "发送方出错"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    if msg2.get("t") != "file_offer":
        raise SyncError("同步协议错误：期望 file_offer，收到 {}".format(msg2.get("t")))
    offers = msg2.get("files") or []
    sender_man = host_man if op["from"] == "host" else guest_man
    prow = (sender_man.get("mods") or {}).get(op.get("provider_key") or "")
    if not prow:
        err = "接收方缺少提供方清单记录"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    expected_hash = prow.get("contentHash") or op.get("provider_hash") or ""
    try:
        dest = dest_path_for(receiver_man, prow)
    except Exception as e:
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": str(e)})
        return {"ok": False, "error": str(e)}
    stage_dir = os.path.join(ctx["stage_root"], "op_{}".format(op["idx"]))
    _rmtree(stage_dir)
    os.makedirs(stage_dir, exist_ok=True)
    stats.ops_total = max(stats.ops_total, int(op.get("idx", 0)) + 1)

    hidx = _build_hash_index(ctx, receiver_man)
    need = []
    reuse = []
    need_shas = set()
    reuse_bytes = 0
    reused_files = 0
    for off in offers:
        _check_cancel(cancel)
        rel = off.get("rel") or ""
        size = int(off.get("size") or 0)
        sha = off.get("sha") or ""
        if not _safe_rel(rel) or len(sha) != 64:
            err = "非法文件信息：{}".format(rel)
            _rmtree(stage_dir)
            con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
            return {"ok": False, "error": err}
        cand = hidx.get(sha)
        if cand and os.path.isfile(cand) and os.path.getsize(cand) == size and _verify_sha(cand, sha, cancel):
            reuse.append((off, cand))
            reuse_bytes += size
            reused_files += 1
            continue
        cpath = _cache_path(ctx, sha)
        if os.path.isfile(cpath) and os.path.getsize(cpath) == size and _verify_sha(cpath, sha, cancel):
            reuse.append((off, cpath))
            reuse_bytes += size
            reused_files += 1
            continue
        if sha in need_shas:
            # 同一 Mod 内重复内容的文件：第一个文件到齐后从缓存复制
            continue
        pp = _part_path(ctx, sha)
        offset = 0
        if os.path.isfile(pp):
            try:
                ps = os.path.getsize(pp)
            except OSError:
                ps = 0
            if ps == size and _verify_sha(pp, sha, cancel):
                _ensure_parent(cpath)
                try:
                    shutil.copy2(pp, cpath)
                    reuse.append((off, cpath))
                    reuse_bytes += size
                    reused_files += 1
                    os.remove(pp)
                    continue
                except Exception:
                    pass
            elif 0 < ps < size:
                offset = ps
                stats.resumed_files += 1
            else:
                try:
                    os.remove(pp)
                except OSError:
                    pass
        need.append({"rel": rel, "size": size, "sha": sha, "offset": offset})
        need_shas.add(sha)
    con.send_msg({"t": "file_need", "need": need, "reuse_bytes": reuse_bytes,
                  "reused_files": reused_files})
    stats.bytes_processed += reuse_bytes
    stats.files_reused += reused_files
    _emit_progress(emit, stats, force=True, op_idx=op["idx"], pkg=op["pkg"],
                   name=op.get("name"), direction=_op_dir_label(op, side), file="", file_done=0, file_size=0)

    error = ""
    for off, cand in reuse:
        _check_cancel(cancel)
        dst = os.path.join(stage_dir, off["rel"].replace("/", os.sep))
        if not _copy_verify(cand, dst, off["sha"], int(off["size"]), cancel):
            error = "本地复用文件校验失败：{}".format(off["rel"])
    cur = None
    try:
        while True:
            _check_cancel(cancel)
            fr = con.recv_frame(cancel=cancel)
            if fr.get("kind") == "msg":
                m = fr["data"]
                t = m.get("t")
                if t == "op_end":
                    break
                if t == "op_error":
                    if not error:
                        error = m.get("error") or "发送方出错"
                    break
                if t == "file_begin":
                    rel = m.get("rel") or ""
                    size = int(m.get("size") or 0)
                    sha = m.get("sha") or ""
                    offset = int(m.get("offset") or 0)
                    if not _safe_rel(rel):
                        raise SyncError("非法文件路径：{}".format(rel))
                    pp = _part_path(ctx, sha)
                    _ensure_parent(pp)
                    if offset <= 0:
                        fh = open(pp, "wb")
                        offset = 0
                    else:
                        fh = open(pp, "r+b") if os.path.isfile(pp) else open(pp, "wb")
                        fh.seek(0, os.SEEK_END)
                        cur_sz = fh.tell()
                        if cur_sz != offset:
                            # 与发送方续传位置不一致：截断后按绝对偏移写入会校验失败并由发送方从 0 重发
                            fh.truncate(0)
                            offset = 0
                        fh.seek(offset)
                    cur = {"rel": rel, "size": size, "sha": sha, "pos": offset,
                           "fh": fh, "pp": pp}
                    continue
                if t == "file_end":
                    if cur is None:
                        raise SyncError("同步协议错误：缺少 file_begin")
                    rel, sha, size, pp = cur["rel"], cur["sha"], cur["size"], cur["pp"]
                    try:
                        cur["fh"].close()
                    except Exception:
                        pass
                    cur = None
                    ok = False
                    if os.path.isfile(pp) and os.path.getsize(pp) == size and _verify_sha(pp, sha, cancel):
                        cpath = _cache_path(ctx, sha)
                        try:
                            _ensure_parent(cpath)
                            shutil.copy2(pp, cpath)
                        except Exception:
                            pass
                        dst = os.path.join(stage_dir, rel.replace("/", os.sep))
                        try:
                            _ensure_parent(dst)
                            shutil.copy2(pp, dst)
                            os.remove(pp)
                            ok = True
                        except Exception as e:
                            error = error or "写入暂存文件失败：{}".format(e)
                    if not ok and not error:
                        try:
                            os.remove(pp)
                        except OSError:
                            pass
                    if ok:
                        stats.files_received += 1
                        stats.files_done += 1
                        con.send_msg({"t": "file_ok", "rel": rel, "sha": sha})
                    else:
                        con.send_msg({"t": "file_bad", "rel": rel, "sha": sha,
                                      "error": error or "校验失败"})
                    continue
                raise SyncError("同步协议错误：未知消息 {}".format(t))
            else:
                if cur is None:
                    raise SyncError("同步协议错误：未收到 file_begin 就收到数据块")
                hdr = fr.get("header") or {}
                data = fr.get("data") or b""
                off = int(hdr.get("off") or 0)
                try:
                    cur["fh"].seek(off)
                    cur["fh"].write(data)
                    cur["fh"].flush()
                except OSError as e:
                    error = error or "写入临时文件失败：{}".format(e)
                cur["pos"] = off + len(data)
                stats.bytes_network += len(data)
                stats.bytes_processed += len(data)
                _emit_progress(emit, stats, op_idx=op["idx"], pkg=op["pkg"],
                               name=op.get("name"), direction=_op_dir_label(op, side),
                               file=cur["rel"], file_done=cur["pos"], file_size=cur["size"])
    finally:
        if cur is not None:
            try:
                cur["fh"].close()
            except Exception:
                pass

    if error:
        _rmtree(stage_dir)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": error})
        return {"ok": False, "error": error}
    # 物化重复内容 / 复用缓存中缺失的文件
    for off in offers:
        dst = os.path.join(stage_dir, off["rel"].replace("/", os.sep))
        if os.path.isfile(dst):
            continue
        cpath = _cache_path(ctx, off["sha"])
        if os.path.isfile(cpath) and _copy_verify(cpath, dst, off["sha"], int(off["size"]), cancel):
            stats.files_reused += 1
            stats.bytes_processed += int(off["size"])
        else:
            error = "缺少文件：{}".format(off["rel"])
            break
    if error:
        _rmtree(stage_dir)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": error})
        return {"ok": False, "error": error}
    # 重新计算实际文件内容哈希，与提供方清单比对
    try:
        got_hash = _content_hash_dir(stage_dir, cancel=cancel)
    except MA.TaskCancelled:
        _rmtree(stage_dir)
        raise
    except Exception as e:
        got_hash = ""
        error = "校验暂存文件失败：{}".format(e)
    if not error and expected_hash and got_hash != expected_hash:
        error = "文件内容校验不一致（实际 {} != 期望 {}）".format(got_hash[:16], expected_hash[:16])
    if error:
        _rmtree(stage_dir)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": error})
        return {"ok": False, "error": error}
    try:
        backup_used = _install_dir(ctx, op, prow, receiver_man, stage_dir, cancel)
    except MA.TaskCancelled:
        _rmtree(stage_dir)
        raise
    except Exception as e:
        _rmtree(stage_dir)
        err = str(e)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    _rmtree(stage_dir)
    con.send_msg({"t": "op_result", "idx": op["idx"], "ok": True, "error": "",
                  "dest": dest, "backup": backup_used or ""})
    return {"ok": True, "dest": dest, "backup": backup_used or ""}


# ================================================================== V2 并行传输引擎

def _close_conn_raw(conn):
    if conn is None:
        return
    sock = getattr(conn, "sock", conn)
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass


class _ConcurrencyController:
    """按真实吞吐/错误动态调整并发；只控制网络任务并发，不按 CPU 核数决定。"""

    def __init__(self, stats: _Stats):
        self.stats = stats
        self.lock = threading.RLock()
        self.large_workers = LARGE_WORKERS_INIT
        self.small_workers = SMALL_WORKERS_INIT
        self.large_max = LARGE_WORKERS_MAX
        self.small_max = SMALL_WORKERS_MAX
        self.last_speed = 0.0
        self.good_streak = 0
        self.error_streak = 0
        self.blocked = False
        self.retrying = False
        self.active = 0
        self.publish()

    def publish(self):
        with self.lock:
            self.stats.concurrency = int(self.active)
            self.stats.retrying = bool(self.retrying)
            self.stats.blocked = bool(self.blocked)

    def set_active(self, n):
        with self.lock:
            self.active = max(0, int(n))
        self.publish()

    def _reduce_locked(self):
        self.small_workers = max(1, self.small_workers - 1)
        self.large_workers = max(1, self.large_workers - 1)
        self.good_streak = 0
        self.blocked = True
        self.retrying = True

    def note_retry(self, reason=""):
        with self.lock:
            self.error_streak += 1
            self._reduce_locked()
        self.publish()

    def observe(self, bytes_done, elapsed, errors=0):
        """每完成一个文件批次/大文件后按真实字节与真实耗时采样。"""
        try:
            speed = float(bytes_done) / max(0.05, float(elapsed))
        except Exception:
            speed = 0.0
        with self.lock:
            if errors > 0:
                self.error_streak += int(errors)
                self._reduce_locked()
            elif self.last_speed > 0 and speed < self.last_speed * 0.55:
                # 速度明显下降：先降并发，避免继续堆任务造成拥塞
                self._reduce_locked()
            else:
                self.retrying = False
                self.error_streak = 0
                if self.blocked and speed >= max(1.0, self.last_speed * 0.8):
                    self.blocked = False
                self.good_streak += 1
                if self.good_streak >= 2 and self.last_speed > 0 and speed >= self.last_speed * 0.9:
                    if self.small_workers < self.small_max:
                        self.small_workers += 1
                    if self.large_workers < self.large_max:
                        self.large_workers += 1
                    self.good_streak = 0
            if speed > 0:
                self.last_speed = speed
        self.publish()


class _ChannelPool:
    """复用主连接 + 可选第二条数据连接（仍走现有 OpenP2P 隧道）。"""

    def __init__(self, main: Conn, extra: Conn = None, stats=None):
        self.main = main
        self.extra = extra
        self.stats = stats
        self.lock = threading.Lock()
        self.rr = 0
        self.extra_dead = False
        self.channel_count = 2 if extra is not None else 1
        if stats is not None:
            stats.channels = self.channel_count

    def _pick(self):
        with self.lock:
            live = [self.main]
            if self.extra is not None and not self.extra_dead:
                live.append(self.extra)
            idx = self.rr % len(live)
            self.rr += 1
            return live[idx]

    def notify_extra_dead(self):
        with self.lock:
            self.extra_dead = True
            self.channel_count = 1
            if self.stats is not None:
                try:
                    self.stats.channels = 1
                except Exception:
                    pass

    def send_chunk(self, header: dict, data: bytes, cancel=None):
        ch = self._pick()
        if ch is self.main:
            self.main.send_chunk(header, data)
            return
        try:
            ch.send_chunk(header, data)
        except MA.TaskCancelled:
            raise
        except Exception as e:
            # 第二通道中断不影响会话：关闭该通道并标记失效，本块改走主通道，缺失块由 file_retry 补齐
            self.notify_extra_dead()
            if self.extra is not None:
                _close_conn_raw(self.extra)
            if cancel is not None and cancel.is_set():
                raise MA.TaskCancelled("用户手动停止")
            try:
                self.main.send_chunk(header, data)
            except MA.TaskCancelled:
                raise
            except Exception:
                raise SyncError("发送数据块失败：{}".format(e))


def _host_setup_extra_channel(srv, con: Conn, diag, cancel, logf):
    """房主：在主连接上协商并接受好友通过 OpenP2P 隧道建立的第二条数据连接。成功返回 socket 或 None。"""
    token = uuid.uuid4().hex
    q = queue.Queue()
    stop_evt = threading.Event()
    sock_lock = threading.Lock()
    pending_sock = {"s": None}

    def _accept_worker():
        deadline = time.time() + 6.0
        while not stop_evt.is_set() and time.time() < deadline:
            try:
                srv.settimeout(0.2)
                s, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                _configure_tcp_socket(s)
                s.settimeout(0.5)
                fr = MA.recv_frame(s, cancel=stop_evt, stall_timeout=2.5, phase="extra_auth")
                if fr.get("t") == "chan_auth" and str(fr.get("token") or "") == token:
                    MA.send_frame(s, {"t": "chan_auth_ok"}, cancel=stop_evt,
                                  timeout=2.5, phase="extra_auth")
                    with sock_lock:
                        if stop_evt.is_set():
                            try:
                                s.close()
                            except Exception:
                                pass
                            return
                        pending_sock["s"] = s
                    q.put(s)
                    return
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass

    def _take_pending(s):
        with sock_lock:
            if pending_sock["s"] is s:
                pending_sock["s"] = None

    th = threading.Thread(target=_accept_worker, name="modsync-extra-accept", daemon=True)
    th.start()
    sock = None
    try:
        con.send_msg({"t": "chan_setup", "token": token, "want": 1}, waiting="chan_setup")
        msg = con.recv_msg(cancel=cancel, stall_timeout=15.0, waiting="chan_ready")
        count = int(msg.get("count") or 0) if (isinstance(msg, dict) and msg.get("t") == "chan_ready") else 0
        if count > 0:
            try:
                sock = q.get(timeout=4.0)
                _take_pending(sock)
            except queue.Empty:
                sock = None
        actual = 1 if sock is not None else 0
        try:
            con.send_msg({"t": "chan_confirm", "count": actual}, waiting="chan_confirm")
        except Exception:
            pass
        if actual == 0 and sock is not None:
            try:
                sock.close()
            except Exception:
                pass
            sock = None
        if diag is not None:
            try:
                diag.extra_channel = "on" if sock is not None else "off"
            except Exception:
                pass
        if logf:
            logf("[mod] 第二数据通道协商结果：{}".format("已建立" if sock is not None else "未启用，使用主连接"))
    except MA.TaskCancelled:
        stop_evt.set()
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        raise
    except Exception as e:
        stop_evt.set()
        if logf:
            logf("[mod] 第二数据通道协商失败，回退单连接：{}".format(e))
        try:
            con.send_msg({"t": "chan_confirm", "count": 0}, waiting="chan_confirm")
        except Exception:
            pass
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        sock = None
        if diag is not None:
            try:
                diag.extra_channel = "failed"
            except Exception:
                pass
    finally:
        stop_evt.set()
        with sock_lock:
            ps = pending_sock["s"]
            pending_sock["s"] = None
        if ps is not None:
            try:
                ps.close()
            except Exception:
                pass
    return sock


def _guest_setup_extra_channel(con: Conn, proxy_port, diag, cancel, logf):
    """好友：收到房主 chan_setup 后，通过本机 OpenP2P 代理端口再建立一条数据连接；失败回退。"""
    sock = None
    setup_recv = False
    sent_ready = False
    try:
        msg = con.recv_msg(cancel=cancel, stall_timeout=10.0, waiting="chan_setup")
        if not isinstance(msg, dict) or msg.get("t") != "chan_setup":
            return None
        setup_recv = True
        token = str(msg.get("token") or "")
        want = int(msg.get("want") or 0)
        if want > 0 and token:
            s = None
            try:
                s = socket.create_connection(("127.0.0.1", int(proxy_port)), timeout=4.0)
                _configure_tcp_socket(s)
                s.settimeout(0.5)
                MA.send_frame(s, {"t": "chan_auth", "token": token}, cancel=cancel,
                              timeout=3.0, phase="extra_auth")
                fr = MA.recv_frame(s, cancel=cancel, stall_timeout=3.0, phase="extra_auth")
                if fr.get("t") == "chan_auth_ok":
                    sock = s
                else:
                    try:
                        s.close()
                    except Exception:
                        pass
            except MA.TaskCancelled:
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
                raise
            except Exception as e:
                if logf:
                    logf("[mod] 建立第二数据通道失败，回退单连接：{}".format(e))
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
                sock = None
        con.send_msg({"t": "chan_ready", "count": 1 if sock is not None else 0},
                     waiting="chan_ready")
        sent_ready = True
        conf = con.recv_msg(cancel=cancel, stall_timeout=8.0, waiting="chan_confirm")
        if (not isinstance(conf, dict) or conf.get("t") != "chan_confirm"
                or int(conf.get("count") or 0) < 1):
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None
        if diag is not None:
            try:
                diag.extra_channel = "on" if sock is not None else "off"
            except Exception:
                pass
        if logf:
            logf("[mod] 第二数据通道协商结果：{}".format("已建立" if sock is not None else "未启用，使用主连接"))
        return sock
    except MA.TaskCancelled:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        raise
    except Exception as e:
        if logf:
            logf("[mod] 第二数据通道协商失败，回退单连接：{}".format(e))
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if setup_recv and not sent_ready:
            try:
                con.send_msg({"t": "chan_ready", "count": 0}, waiting="chan_ready")
                # 必须消费房主的 confirm，避免残留帧被下一个 op_begin 误读
                con.recv_msg(cancel=cancel, stall_timeout=8.0, waiting="chan_confirm")
            except Exception:
                pass
        if diag is not None:
            try:
                diag.extra_channel = "failed"
            except Exception:
                pass
        return None


class _V2FileState:
    """接收端单个文件状态：只允许通过 write_chunk 在 write_lock 内写入。"""

    def __init__(self, ctx, rel, sha, size, chunk_size=TRANSFER_CHUNK_SIZE,
                 done_crcs=None, extra=False):
        self.ctx = ctx
        self.rel = rel
        self.sha = sha
        self.size = int(size or 0)
        self.cs = int(chunk_size or TRANSFER_CHUNK_SIZE)
        self.total = _chunk_count(self.size, self.cs)
        self.done = {}
        for k, v in (done_crcs or {}).items():
            try:
                idx = int(k)
                if 0 <= idx < self.total:
                    self.done[idx] = int(v) & 0xFFFFFFFF
            except Exception:
                pass
        self.missing = set(range(self.total)) - set(self.done.keys())
        self.pp = _part_path(ctx, sha)
        self.extra = bool(extra)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.fh = None
        self.last_save_t = 0.0
        self.saved_chunks = 0
        self.retry_rounds = 0
        self.last_error = ""
        if self.total == 0:
            # 空文件也要落一个 0 字节临时文件，后续才能按完整 SHA-256 校验并进入缓存/暂存
            try:
                _ensure_parent(self.pp)
                with open(self.pp, "wb"):
                    pass
            except OSError:
                pass

    def open_handle(self):
        with self.lock:
            if self.fh is None:
                _ensure_parent(self.pp)
                exists = os.path.isfile(self.pp)
                if exists:
                    try:
                        if os.path.getsize(self.pp) > self.size:
                            with open(self.pp, "r+b") as tmp:
                                tmp.truncate(self.size)
                    except OSError:
                        pass
                    self.fh = open(self.pp, "r+b", buffering=0)
                else:
                    self.fh = open(self.pp, "w+b", buffering=0)
            return self.fh

    def close_handle(self):
        with self.lock:
            fh, self.fh = self.fh, None
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass

    def missing_indices(self):
        with self.lock:
            return sorted(set(range(self.total)) - set(self.done.keys()))

    def save_state(self, force=False):
        with self.lock:
            if not force and self.saved_chunks < PARTSTATE_SAVE_CHUNKS \
                    and (time.time() - self.last_save_t) < PARTSTATE_SAVE_INTERVAL:
                return
            snap = dict(self.done)
            self.saved_chunks = 0
            self.last_save_t = time.time()
        _save_part_state(self.ctx, self.sha, self.size, snap, self.cs)


class _V2RecvCtx:
    """会话级 V2 接收上下文：主线程与控制连接通信，另有一个线程只读第二数据通道的二进制块。"""

    def __init__(self, con: Conn, extra_conn: Conn, emit, stats: _Stats, cancel, logf,
                 diag=None, controller=None, pool=None):
        self.con = con
        self.extra_conn = extra_conn
        self.emit = emit
        self.stats = stats
        self.cancel = cancel
        self.log = logf
        self.diag = diag
        self.controller = controller
        self.pool = pool
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.states = {}
        self.op_meta = None
        self.extra_stop = threading.Event()
        self.extra_thread = None
        self.extra_broken = False
        self.error = ""

    def start_extra_reader(self):
        if self.extra_conn is None:
            return
        self.extra_stop.clear()
        self.extra_thread = threading.Thread(target=self._extra_loop,
                                             name="modsync-extra-rx", daemon=True)
        self.extra_thread.start()

    def stop_extra_reader(self):
        self.extra_stop.set()
        if self.pool is not None and self.extra_conn is not None:
            self.pool.notify_extra_dead()
        th = self.extra_thread
        self.extra_thread = None
        if th is not None and th.is_alive():
            th.join(timeout=2.0)

    def _extra_loop(self):
        while not self.extra_stop.is_set():
            try:
                fr = self.extra_conn.recv_frame(cancel=self.extra_stop,
                                                stall_timeout=3600.0, waiting="extra_chunk")
            except MA.TaskCancelled:
                break
            except Exception as e:
                if not self.extra_stop.is_set():
                    self.extra_broken = True
                    if self.pool is not None:
                        self.pool.notify_extra_dead()
                    try:
                        if self.log:
                            self.log("[mod] 第二数据通道读取中断，缺失块将由主通道重传：{}".format(e))
                    except Exception:
                        pass
                break
            if fr.get("kind") == "bin":
                self.accept_chunk(fr.get("header") or {}, fr.get("data") or b"", source="extra")
            else:
                try:
                    if self.log:
                        self.log("[mod] 第二数据通道收到非数据帧，已忽略")
                except Exception:
                    pass

    def register_state(self, st):
        with self.lock:
            self.states[st.sha] = st

    def get_state(self, sha):
        with self.lock:
            return self.states.get(sha)

    def remove_state(self, sha):
        with self.lock:
            return self.states.pop(sha, None)

    def active_states(self):
        with self.lock:
            return list(self.states.values())

    def save_all_states(self):
        with self.write_lock:
            for st in self.active_states():
                try:
                    st.save_state(force=True)
                except Exception:
                    pass

    def close_all_states(self):
        for st in self.active_states():
            try:
                st.close_handle()
            except Exception:
                pass

    def _progress_meta(self, st):
        meta = self.op_meta or {}
        return {
            "op_idx": meta.get("idx"),
            "pkg": meta.get("pkg"),
            "name": meta.get("name"),
            "direction": meta.get("direction") or "",
        }

    def accept_chunk(self, hdr: dict, data: bytes, source="main"):
        if not isinstance(hdr, dict):
            return
        sha = str(hdr.get("sha") or "")
        st = self.get_state(sha)
        if st is None:
            # 可能来自上一阶段/已结束文件的迟到块；不静默写入任何未知文件
            return
        try:
            idx = int(hdr.get("idx"))
            off = int(hdr.get("off"))
            length = int(hdr.get("len"))
            crc = int(hdr.get("crc")) & 0xFFFFFFFF
        except Exception:
            st.last_error = "数据块头字段缺失"
            return
        enc = str(hdr.get("enc") or "")
        emit_info = None
        with self.write_lock:
            st2 = self.get_state(sha)
            if st2 is None or st2 is not st:
                return
            with st.lock:
                if idx in st.done:
                    # 重复块：仍计入网络字节，但不重复写盘/不重复累计进度
                    self.stats.add_bytes(network=len(data))
                    return
                if idx < 0 or idx >= st.total:
                    st.last_error = "数据块索引越界：{}".format(idx)
                    return
                exp_off, exp_len = _chunk_bounds(idx, st.size, st.cs)
                if off != exp_off or length != exp_len:
                    st.last_error = "数据块偏移/长度不匹配：idx={} off={} len={}".format(idx, off, length)
                    return
                payload_len = len(data)
                self.stats.add_bytes(network=payload_len)
                try:
                    raw = _decompress_chunk(data, enc, length)
                    got_crc = zlib.crc32(raw) & 0xFFFFFFFF
                    if got_crc != crc:
                        raise ValueError("CRC32 不匹配")
                except Exception as e:
                    st.last_error = "数据块校验失败：idx={} {}".format(idx, e)
                    return
                try:
                    fh = st.open_handle()
                    fh.seek(off)
                    view = memoryview(raw)
                    written = 0
                    while written < len(view):
                        n = fh.write(view[written:])
                        if not n:
                            raise OSError("写入 0 字节")
                        written += n
                except Exception as e:
                    st.last_error = "写入临时文件失败：{}".format(e)
                    self.error = self.error or st.last_error
                    return
                st.done[idx] = crc
                st.missing.discard(idx)
                st.saved_chunks += 1
                saved_bytes = max(0, payload_len - len(raw)) if enc else 0
                self.stats.add_bytes(processed=len(raw), compressed_saved=saved_bytes)
                try:
                    st.save_state(force=False)
                except Exception:
                    pass
                st.cond.notify_all()
                done_bytes = sum(_chunk_bounds(i, st.size, st.cs)[1] for i in st.done.keys())
            emit_info = (self._progress_meta(st), st.rel, st.size, done_bytes)
        if emit_info is not None:
            meta, rel, size, done_bytes = emit_info
            _emit_progress(self.emit, self.stats, op_idx=meta["op_idx"], pkg=meta["pkg"],
                           name=meta["name"], direction=meta["direction"],
                           file=rel, file_done=done_bytes, file_size=size)


def _log_v2_retry(emit, stats, controller, rel, reason):
    stats.files_retries += 1
    if controller is not None:
        controller.note_retry(reason)
    emit({"type": "stage", "stage": "retry",
          "text": "传输受阻，正在重试（{}）：{}".format(reason, rel)})


def _send_v2_chunk_workers(con_pool: _ChannelPool, full: str, rel: str, sha: str,
                           size: int, todo, done_crcs: dict, workers: int,
                           op, side, emit, stats: _Stats, cancel, controller,
                           progress_seen=None) -> None:
    """并行读取并发送指定数据块索引；同一文件按唯一块索引累计进度，重传不虚增进度。"""
    if not todo:
        return
    cs = TRANSFER_CHUNK_SIZE
    total = _chunk_count(size, cs)
    prog_lock = threading.Lock()
    seen = progress_seen if progress_seen is not None else set(
        int(x) for x in done_crcs if 0 <= int(x) < total)
    done_bytes = sum(_chunk_bounds(i, size, cs)[1] for i in seen)
    errors = []
    err_lock = threading.Lock()
    stop_local = threading.Event()
    q = queue.Queue()
    for idx in todo:
        q.put(int(idx))

    def worker():
        nonlocal done_bytes
        try:
            with open(full, "rb") as fh:
                while not stop_local.is_set():
                    _check_cancel(cancel)
                    try:
                        idx = q.get_nowait()
                    except queue.Empty:
                        break
                    off, ln = _chunk_bounds(idx, size, cs)
                    if ln <= 0:
                        continue
                    fh.seek(off)
                    data = fh.read(ln)
                    if len(data) != ln:
                        raise SyncError("本机文件长度异常（可能被修改）：{}".format(rel))
                    crc = zlib.crc32(data) & 0xFFFFFFFF
                    payload, enc = _compress_chunk(data, rel)
                    hdr = {"v": 2, "sha": sha, "rel": rel, "off": off, "len": ln,
                           "idx": idx, "crc": crc}
                    if enc:
                        hdr["enc"] = enc
                    con_pool.send_chunk(hdr, payload, cancel=cancel)
                    net = len(payload)
                    saved = max(0, ln - net) if enc else 0
                    with prog_lock:
                        first = idx not in seen
                        if first:
                            seen.add(idx)
                            done_bytes += ln
                        cur_done = done_bytes
                    stats.add_bytes(network=net, processed=(ln if first else 0),
                                    compressed_saved=saved)
                    _emit_progress(emit, stats, op_idx=op.get("idx"), pkg=op.get("pkg"),
                                   name=op.get("name"), direction=_op_dir_label(op, side),
                                   file=rel, file_done=cur_done, file_size=size)
        except MA.TaskCancelled:
            stop_local.set()
            with err_lock:
                errors.append(MA.TaskCancelled("用户手动停止"))
        except Exception as e:
            stop_local.set()
            with err_lock:
                errors.append(e)

    n = max(1, min(int(workers or 1), len(todo)))
    stats.concurrency = n
    if controller is not None:
        controller.set_active(n)
    threads = [threading.Thread(target=worker, name="modsync-send-%d" % i, daemon=True)
               for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if controller is not None:
        controller.set_active(0)
    if errors:
        err = errors[0]
        if isinstance(err, MA.TaskCancelled):
            raise err
        if isinstance(err, SyncError):
            raise err
        raise SyncError("发送数据块失败：{}".format(err))


def _sender_v2_file_begin(con: Conn, rel, size, sha, extra=False, attempt=0):
    total = _chunk_count(size, TRANSFER_CHUNK_SIZE)
    con.send_msg({"t": "file_begin", "v": 2, "rel": rel, "size": int(size), "sha": sha,
                  "offset": 0, "chunk_size": TRANSFER_CHUNK_SIZE, "total_chunks": total,
                  "extra": bool(extra), "attempt": int(attempt)}, waiting="file_begin")


def _sender_v2_file_end(con: Conn, rel, size, sha):
    con.send_msg({"t": "file_end", "v": 2, "rel": rel, "sha": sha, "size": int(size)},
                 waiting="file_end")


def _sender_op_v2(con: Conn, op, side, sender_man, emit, stats: _Stats, cancel,
                  pool: _ChannelPool = None, controller: _ConcurrencyController = None) -> dict:
    pool = pool or _ChannelPool(con)
    controller = controller or _ConcurrencyController(stats)
    rec = (sender_man.get("mods") or {}).get(op.get("provider_key") or "")
    if not rec:
        con.send_msg({"t": "op_begin", "idx": op["idx"], "pkg": op["pkg"]})
        con.send_msg({"t": "op_error", "idx": op["idx"], "error": "本机缺少该 Mod 记录"})
        try:
            con.recv_msg(cancel=cancel)
        except Exception:
            pass
        return {"ok": False, "error": "本机缺少该 Mod 记录"}
    root = rec.get("path") or ""
    con.send_msg({"t": "op_begin", "idx": op["idx"], "pkg": op["pkg"],
                  "name": op.get("name"), "kind": op.get("kind"),
                  "files_total": int(rec.get("fileCount") or 0)})
    offers = []
    err = ""
    for f in rec.get("files") or []:
        _check_cancel(cancel)
        rel = f.get("p") or ""
        size = int(f.get("s") or 0)
        sha = f.get("sha") or ""
        if not _safe_rel(rel):
            err = "非法文件路径：{}".format(rel)
            break
        full = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.isfile(full):
            err = "本机 Mod 文件缺失：{}".format(rel)
            break
        if not sha or len(sha) != 64:
            sha = MA.Scanner._sha256(full, cancel=cancel)
            if sha == "ERR":
                err = "读取本机文件失败：{}".format(rel)
                break
        offers.append({"rel": rel, "size": size, "sha": sha})
    if err:
        con.send_msg({"t": "op_error", "idx": op["idx"], "error": err})
        try:
            con.recv_msg(cancel=cancel)
        except Exception:
            pass
        return {"ok": False, "error": err}
    con.send_msg({"t": "file_offer", "files": offers})
    msg = con.recv_msg(cancel=cancel, waiting="file_need", stall_timeout=FINALIZE_TIMEOUT)
    if msg.get("t") != "file_need":
        return {"ok": False, "error": msg.get("error") or "接收方中止"}
    need = msg.get("need") or []
    reused_bytes = int(msg.get("reuse_bytes") or 0)
    stats.files_reused += int(msg.get("reused_files") or 0)
    stats.add_bytes(processed=reused_bytes)
    if msg.get("transport") not in (None, "v2"):
        # 协商阶段已保证双方能力一致；若对端异常回退，则立刻明确报错，绝不静默当作成功
        raise SyncError("同步协议版本不一致：接收方未启用并行传输")

    entries = []
    resume_total = 0
    for item in need:
        _check_cancel(cancel)
        rel = item.get("rel") or ""
        size = int(item.get("size") or 0)
        sha = item.get("sha") or ""
        chunk_size = int(item.get("chunk_size") or TRANSFER_CHUNK_SIZE)
        if chunk_size != TRANSFER_CHUNK_SIZE:
            raise SyncError("数据块大小不一致：{} != {}".format(chunk_size, TRANSFER_CHUNK_SIZE))
        full = os.path.join(root, rel.replace("/", os.sep))
        if not _safe_rel(rel) or not os.path.isfile(full):
            con.send_msg({"t": "op_error", "idx": op["idx"], "error": "本机文件缺失：{}".format(rel)})
            resp = con.recv_msg(cancel=cancel)
            return {"ok": False, "error": resp.get("error") or "本机文件缺失：{}".format(rel)}
        total = _chunk_count(size, chunk_size)
        done = set()
        for x in (item.get("done") or []):
            try:
                xi = int(x)
                if 0 <= xi < total:
                    done.add(xi)
            except Exception:
                pass
        done_bytes = sum(_chunk_bounds(i, size, chunk_size)[1] for i in done)
        resume_total += done_bytes
        entries.append({"rel": rel, "size": size, "sha": sha, "full": full,
                        "done": done, "attempts": 0, "chunk_size": chunk_size})
    if resume_total:
        stats.add_bytes(processed=resume_total)
        stats.resumed_files += sum(1 for e in entries if e["done"])
    _emit_progress(emit, stats, force=True, op_idx=op["idx"], pkg=op["pkg"],
                   name=op.get("name"), direction=_op_dir_label(op, side),
                   file="", file_done=0, file_size=0)

    extra_available = bool(pool.extra is not None)

    def _abort_op(err_text):
        try:
            con.send_msg({"t": "op_error", "idx": op["idx"], "error": err_text})
            resp = con.recv_msg(cancel=cancel, stall_timeout=FINALIZE_TIMEOUT,
                                waiting="op_result")
            return {"ok": False, "error": resp.get("error") or err_text}
        except MA.TaskCancelled:
            raise
        except Exception:
            return {"ok": False, "error": err_text}

    # ---------- 大文件：块级并行 + 可选双数据连接 + 缺失块重试 ----------
    for e in entries:
        if e["size"] < LARGE_FILE_THRESHOLD:
            continue
        rel, size, sha, full = e["rel"], e["size"], e["sha"], e["full"]
        total = _chunk_count(size)
        all_chunks = list(range(total))
        base_done = set(e["done"])
        use_extra = bool(extra_available and size >= LARGE_FILE_THRESHOLD
                         and pool.extra is not None and not pool.extra_dead)
        sent_once = set(base_done)
        last_err = ""
        sent_ok = False
        for attempt in range(3):
            _check_cancel(cancel)
            began = False
            # 首次尝试只补未完成块；整文件校验失败后接收端已清理临时文件，必须重发全部块
            todo = [i for i in all_chunks if i not in (base_done if attempt == 0 else set())]
            retry_round = 0
            while True:
                _check_cancel(cancel)
                try:
                    if not began:
                        _sender_v2_file_begin(con, rel, size, sha, extra=use_extra, attempt=attempt)
                        if use_extra:
                            ack = con.recv_msg(cancel=cancel, waiting="file_begin_ack")
                            if ack.get("t") != "file_begin_ack" or ack.get("sha") != sha:
                                if ack.get("t") in ("op_error", "op_result"):
                                    return {"ok": False, "error": ack.get("error") or "接收方中止"}
                                raise SyncError("同步协议错误：期望 file_begin_ack，收到 {}".format(ack.get("t")))
                            if ack.get("extra_ok") is False:
                                # 接收方没有可用的第二通道：本文件起全部块走主连接，接收端按顺序落盘
                                use_extra = False
                                pool.notify_extra_dead()
                                if pool.extra is not None:
                                    _close_conn_raw(pool.extra)
                        began = True
                    t0 = time.time()
                    bytes_before = stats.bytes_network
                    _send_v2_chunk_workers(pool, full, rel, sha, size, todo, base_done,
                                           controller.large_workers, op, side, emit, stats,
                                           cancel, controller, progress_seen=sent_once)
                    _sender_v2_file_end(con, rel, size, sha)
                    resp = con.recv_msg(cancel=cancel, waiting="file_result",
                                        stall_timeout=FINALIZE_TIMEOUT)
                except MA.TaskCancelled:
                    raise
                except SyncError:
                    raise
                except Exception as ex:
                    raise SyncError("发送失败：{}".format(ex))
                elapsed = max(0.05, time.time() - t0)
                controller.observe(max(0, stats.bytes_network - bytes_before), elapsed)
                t = resp.get("t")
                if t == "file_ok":
                    stats.files_sent += 1
                    stats.files_done += 1
                    sent_ok = True
                    break
                if t == "file_retry":
                    retry_round += 1
                    last_err = resp.get("error") or "对端缺少部分数据块"
                    _log_v2_retry(emit, stats, controller, rel, last_err)
                    if use_extra:
                        # 出现缺失块说明第二通道可能已不可靠，后续补块统一走主连接
                        use_extra = False
                        pool.notify_extra_dead()
                        if pool.extra is not None:
                            _close_conn_raw(pool.extra)
                    try:
                        todo = sorted(set(int(x) for x in (resp.get("chunks") or [])
                                          if 0 <= int(x) < total))
                    except Exception:
                        todo = []
                    if not todo or retry_round > CHUNK_RETRY_ROUNDS:
                        # 超过块级重试上限：明确失败并让接收端清理，不把超时/失败当成功
                        return _abort_op("数据块多次重传仍不完整：{}（{}）".format(rel, last_err))
                    continue
                if t == "file_bad":
                    last_err = resp.get("error") or "接收方校验失败"
                    _log_v2_retry(emit, stats, controller, rel, last_err)
                    if attempt >= 2:
                        return _abort_op("文件传输校验失败：{}（{}）".format(rel, last_err))
                    break
                if t in ("op_error", "op_result"):
                    return {"ok": False, "error": resp.get("error") or "接收方中止"}
                raise SyncError("同步协议错误：{}".format(t))
            if sent_ok:
                break
        if not sent_ok:
            return _abort_op("文件传输校验失败：{}（{}）".format(rel, last_err or "未知错误"))

    # ---------- 小文件：有限并发批处理 + 失败整文件重试 ----------
    pending = [e for e in entries if e["size"] < LARGE_FILE_THRESHOLD]
    while pending:
        _check_cancel(cancel)
        batch = []
        batch_bytes = 0
        rest = []
        for e in pending:
            if len(batch) < SMALL_BATCH_MAX_FILES and (not batch or
                                                       batch_bytes + e["size"] <= SMALL_BATCH_MAX_BYTES):
                batch.append(e)
                batch_bytes += e["size"]
            else:
                rest.append(e)
        pending = rest
        for e in batch:
            _sender_v2_file_begin(con, e["rel"], e["size"], e["sha"], extra=False,
                                  attempt=e["attempts"])
        workers = max(1, min(controller.small_workers, len(batch)))
        errors = []
        err_lock = threading.Lock()
        q = queue.Queue()
        for e in batch:
            q.put(e)
        t0 = time.time()
        bytes_before = stats.bytes_network

        def small_worker():
            try:
                while True:
                    _check_cancel(cancel)
                    try:
                        e = q.get_nowait()
                    except queue.Empty:
                        break
                    rel, size, sha, full = e["rel"], e["size"], e["sha"], e["full"]
                    total = _chunk_count(size)
                    done = set(e["done"])
                    sent_once = e.setdefault("sent_once", set(done))
                    todo = [i for i in range(total) if i not in done]
                    with open(full, "rb") as fh:
                        cur_done = sum(_chunk_bounds(i, size)[1] for i in sent_once)
                        for idx in todo:
                            _check_cancel(cancel)
                            off, ln = _chunk_bounds(idx, size)
                            if ln <= 0:
                                continue
                            fh.seek(off)
                            data = fh.read(ln)
                            if len(data) != ln:
                                raise SyncError("本机文件长度异常（可能被修改）：{}".format(rel))
                            crc = zlib.crc32(data) & 0xFFFFFFFF
                            payload, enc = _compress_chunk(data, rel)
                            hdr = {"v": 2, "sha": sha, "rel": rel, "off": off,
                                   "len": ln, "idx": idx, "crc": crc}
                            if enc:
                                hdr["enc"] = enc
                            con.send_chunk(hdr, payload)
                            net = len(payload)
                            saved = max(0, ln - net) if enc else 0
                            first = idx not in sent_once
                            if first:
                                sent_once.add(idx)
                                cur_done += ln
                            stats.add_bytes(network=net, processed=(ln if first else 0),
                                            compressed_saved=saved)
                            _emit_progress(emit, stats, op_idx=op.get("idx"), pkg=op.get("pkg"),
                                           name=op.get("name"),
                                           direction=_op_dir_label(op, side),
                                           file=rel, file_done=cur_done, file_size=size)
                    _sender_v2_file_end(con, rel, size, sha)
            except MA.TaskCancelled:
                with err_lock:
                    errors.append(MA.TaskCancelled("用户手动停止"))
            except Exception as ex:
                with err_lock:
                    errors.append(ex)

        stats.concurrency = workers
        controller.set_active(workers)
        ths = [threading.Thread(target=small_worker, name="modsync-small-%d" % i, daemon=True)
               for i in range(workers)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        controller.set_active(0)
        if errors:
            err = errors[0]
            if isinstance(err, MA.TaskCancelled):
                raise err
            if isinstance(err, SyncError):
                raise err
            raise SyncError("发送小文件失败：{}".format(err))
        controller.observe(max(0, stats.bytes_network - bytes_before),
                           max(0.05, time.time() - t0))

        remaining = {e["sha"]: e for e in batch}
        retry_next = []
        fatal = ""
        while remaining:
            _check_cancel(cancel)
            resp = con.recv_msg(cancel=cancel, waiting="file_result",
                                stall_timeout=FINALIZE_TIMEOUT)
            t = resp.get("t")
            sha = resp.get("sha") or ""
            e = remaining.get(sha)
            if e is None and len(remaining) == 1:
                e = next(iter(remaining.values()))
            if e is None:
                if t in ("op_error", "op_result"):
                    return {"ok": False, "error": resp.get("error") or "接收方中止"}
                raise SyncError("同步协议错误：未知响应或文件标识")
            remaining.pop(e["sha"], None)
            if t == "file_ok":
                stats.files_sent += 1
                stats.files_done += 1
            elif t == "file_retry":
                retry_rounds = int(e.get("retry_rounds") or 0) + 1
                e["retry_rounds"] = retry_rounds
                err_text = resp.get("error") or "对端缺少部分数据块"
                _log_v2_retry(emit, stats, controller, e["rel"], err_text)
                try:
                    retry_chunks = sorted(set(
                        int(x) for x in (resp.get("chunks") or [])
                        if 0 <= int(x) < _chunk_count(e["size"])))
                except Exception:
                    retry_chunks = []
                if not retry_chunks or retry_rounds > CHUNK_RETRY_ROUNDS:
                    fatal = "数据块多次重传仍不完整：{}（{}）".format(e["rel"], err_text)
                    break
                # 只重传缺失块：不重新 file_begin，接收端保留已校验块状态
                rel, size, sha, full = e["rel"], e["size"], e["sha"], e["full"]
                sent_once = e.setdefault("sent_once", set(e["done"]))
                cur_done = sum(_chunk_bounds(i, size)[1] for i in sent_once)
                with open(full, "rb") as fh:
                    for idx in retry_chunks:
                        _check_cancel(cancel)
                        off, ln = _chunk_bounds(idx, size)
                        if ln <= 0:
                            continue
                        fh.seek(off)
                        data = fh.read(ln)
                        if len(data) != ln:
                            raise SyncError("本机文件长度异常（可能被修改）：{}".format(rel))
                        crc = zlib.crc32(data) & 0xFFFFFFFF
                        payload, enc = _compress_chunk(data, rel)
                        hdr = {"v": 2, "sha": sha, "rel": rel, "off": off,
                               "len": ln, "idx": idx, "crc": crc}
                        if enc:
                            hdr["enc"] = enc
                        con.send_chunk(hdr, payload)
                        net = len(payload)
                        saved = max(0, ln - net) if enc else 0
                        first = idx not in sent_once
                        if first:
                            sent_once.add(idx)
                            cur_done += ln
                        stats.add_bytes(network=net, processed=(ln if first else 0),
                                        compressed_saved=saved)
                        _emit_progress(emit, stats, op_idx=op.get("idx"), pkg=op.get("pkg"),
                                       name=op.get("name"),
                                       direction=_op_dir_label(op, side),
                                       file=rel, file_done=cur_done, file_size=size)
                _sender_v2_file_end(con, rel, size, sha)
                remaining[e["sha"]] = e
            elif t == "file_bad":
                e["attempts"] += 1
                _log_v2_retry(emit, stats, controller, e["rel"],
                              resp.get("error") or "接收方校验失败")
                if e["attempts"] < 3:
                    e["done"] = set()
                    e["retry_rounds"] = 0
                    retry_next.append(e)
                else:
                    fatal = "文件传输校验失败：{}（{}）".format(
                        e["rel"], resp.get("error") or "校验失败")
                    break
            elif t in ("op_error", "op_result"):
                return {"ok": False, "error": resp.get("error") or "接收方中止"}
            else:
                raise SyncError("同步协议错误：{}".format(t))
        if fatal:
            return _abort_op(fatal)
        if retry_next:
            pending = retry_next + pending

    con.send_msg({"t": "op_end", "idx": op["idx"]})
    res = con.recv_msg(cancel=cancel, waiting="op_result",
                       stall_timeout=FINALIZE_TIMEOUT)
    if res.get("t") != "op_result":
        raise SyncError("同步协议错误：期望 op_result，收到 {}".format(res.get("t")))
    return {"ok": bool(res.get("ok")), "error": res.get("error") or "", "dest": res.get("dest") or ""}


def _receiver_op_v2(con: Conn, op, side, host_man, guest_man, receiver_man, ctx,
                    emit, stats: _Stats, cancel, recv_ctx: _V2RecvCtx = None) -> dict:
    if recv_ctx is None:
        raise SyncError("内部错误：缺少 V2 接收上下文")
    recv_ctx.op_meta = {"idx": op["idx"], "pkg": op["pkg"], "name": op.get("name"),
                        "direction": _op_dir_label(op, side)}
    recv_ctx.states = {}
    stats.concurrency = 2 if (recv_ctx.extra_conn is not None
                              and not recv_ctx.extra_broken) else 1
    msg = con.recv_msg(cancel=cancel, waiting="op_begin")
    if msg.get("t") == "op_error":
        err = msg.get("error") or "发送方出错"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    if msg.get("t") != "op_begin":
        raise SyncError("同步协议错误：期望 op_begin，收到 {}".format(msg.get("t")))
    msg2 = con.recv_msg(cancel=cancel, waiting="file_offer")
    if msg2.get("t") == "op_error":
        err = msg2.get("error") or "发送方出错"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    if msg2.get("t") != "file_offer":
        raise SyncError("同步协议错误：期望 file_offer，收到 {}".format(msg2.get("t")))
    offers = msg2.get("files") or []
    sender_man = host_man if op["from"] == "host" else guest_man
    prow = (sender_man.get("mods") or {}).get(op.get("provider_key") or "")
    if not prow:
        err = "接收方缺少提供方清单记录"
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    expected_hash = prow.get("contentHash") or op.get("provider_hash") or ""
    try:
        dest = dest_path_for(receiver_man, prow)
    except Exception as e:
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": str(e)})
        return {"ok": False, "error": str(e)}
    stage_dir = os.path.join(ctx["stage_root"], "op_{}".format(op["idx"]))
    _rmtree(stage_dir)
    os.makedirs(stage_dir, exist_ok=True)
    stats.ops_total = max(stats.ops_total, int(op.get("idx", 0)) + 1)

    hidx = _build_hash_index(ctx, receiver_man)
    need = []
    reuse = []
    need_shas = set()
    resume_info = {}
    reuse_bytes = 0
    resumed_bytes = 0
    resumed_files = 0
    reused_files = 0
    for off in offers:
        _check_cancel(cancel)
        rel = off.get("rel") or ""
        size = int(off.get("size") or 0)
        sha = off.get("sha") or ""
        if not _safe_rel(rel) or len(sha) != 64:
            err = "非法文件信息：{}".format(rel)
            _rmtree(stage_dir)
            con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
            return {"ok": False, "error": err}
        cand = hidx.get(sha)
        if cand and os.path.isfile(cand) and os.path.getsize(cand) == size and _verify_sha(cand, sha, cancel):
            reuse.append((off, cand))
            reuse_bytes += size
            reused_files += 1
            continue
        cpath = _cache_path(ctx, sha)
        if os.path.isfile(cpath) and os.path.getsize(cpath) == size and _verify_sha(cpath, sha, cancel):
            reuse.append((off, cpath))
            reuse_bytes += size
            reused_files += 1
            continue
        if sha in need_shas:
            continue
        pp = _part_path(ctx, sha)
        if os.path.isfile(pp):
            try:
                ps = os.path.getsize(pp)
            except OSError:
                ps = 0
            if ps == size and _verify_sha(pp, sha, cancel):
                try:
                    _ensure_parent(cpath)
                    if not (os.path.isfile(cpath) and os.path.getsize(cpath) == size):
                        try:
                            if os.path.exists(cpath):
                                os.remove(cpath)
                            os.link(pp, cpath)
                        except Exception:
                            shutil.copy2(pp, cpath)
                    reuse.append((off, cpath))
                    reuse_bytes += size
                    reused_files += 1
                    try:
                        os.remove(pp)
                    except OSError:
                        pass
                    sp = _part_state_path(ctx, sha)
                    if os.path.isfile(sp):
                        try:
                            os.remove(sp)
                        except OSError:
                            pass
                    continue
                except Exception:
                    pass
            # 不完整的 .part 需要逐块 CRC 复核；整文件长度错误时直接清理
            if ps == 0 or ps > size:
                try:
                    os.remove(pp)
                except OSError:
                    pass
                sp = _part_state_path(ctx, sha)
                if os.path.isfile(sp):
                    try:
                        os.remove(sp)
                    except OSError:
                        pass
        done_crcs = _load_v2_resume(ctx, sha, size, cancel=cancel)
        if done_crcs:
            done_bytes = sum(_chunk_bounds(i, size)[1] for i in done_crcs)
            if done_bytes > 0:
                resumed_bytes += done_bytes
                resumed_files += 1
                resume_info[sha] = dict(done_crcs)
        need.append({"rel": rel, "size": size, "sha": sha, "offset": 0,
                     "done": sorted(done_crcs.keys()), "chunk_size": TRANSFER_CHUNK_SIZE,
                     "total_chunks": _chunk_count(size)})
        need_shas.add(sha)
    con.send_msg({"t": "file_need", "need": need, "reuse_bytes": reuse_bytes,
                  "reused_files": reused_files, "transport": "v2", "chunk_size": TRANSFER_CHUNK_SIZE})
    if reuse_bytes:
        stats.add_bytes(processed=reuse_bytes)
    if resumed_bytes:
        stats.add_bytes(processed=resumed_bytes)
    stats.files_reused += reused_files
    stats.resumed_files += resumed_files
    _emit_progress(emit, stats, force=True, op_idx=op["idx"], pkg=op["pkg"],
                   name=op.get("name"), direction=_op_dir_label(op, side),
                   file="", file_done=0, file_size=0)

    error = ""
    for off, cand in reuse:
        _check_cancel(cancel)
        dst = os.path.join(stage_dir, off["rel"].replace("/", os.sep))
        if not _copy_verify(cand, dst, off["sha"], int(off["size"]), cancel):
            error = "本地复用文件校验失败：{}".format(off["rel"])

    def _cleanup_state(st, remove_part=False):
        with recv_ctx.write_lock:
            try:
                st.save_state(force=True)
            except Exception:
                pass
            st.close_handle()
            recv_ctx.remove_state(st.sha)
            if remove_part:
                try:
                    os.remove(st.pp)
                except OSError:
                    pass
                sp = _part_state_path(ctx, st.sha)
                if os.path.isfile(sp):
                    try:
                        os.remove(sp)
                    except OSError:
                        pass

    try:
        while True:
            _check_cancel(cancel)
            fr = con.recv_frame(cancel=cancel, waiting="op_frame")
            if fr.get("kind") == "bin":
                recv_ctx.accept_chunk(fr.get("header") or {}, fr.get("data") or b"", source="main")
                continue
            m = fr["data"]
            t = m.get("t")
            if t == "op_end":
                break
            if t == "op_error":
                if not error:
                    error = m.get("error") or "发送方出错"
                break
            if t == "file_begin":
                rel = m.get("rel") or ""
                size = int(m.get("size") or 0)
                sha = m.get("sha") or ""
                cs = int(m.get("chunk_size") or TRANSFER_CHUNK_SIZE)
                extra = bool(m.get("extra"))
                if not _safe_rel(rel) or len(sha) != 64 or cs != TRANSFER_CHUNK_SIZE:
                    raise SyncError("非法文件信息：{}".format(rel))
                done_crcs = resume_info.pop(sha, {})
                extra_state = bool(extra and recv_ctx.extra_conn is not None
                                   and not recv_ctx.extra_broken)
                st = _V2FileState(ctx, rel, sha, size, cs, done_crcs=done_crcs,
                                  extra=extra_state)
                recv_ctx.register_state(st)
                if extra:
                    con.send_msg({"t": "file_begin_ack", "sha": sha, "rel": rel,
                                  "extra_ok": extra_state}, waiting="file_begin_ack")
                continue
            if t == "file_end":
                rel = m.get("rel") or ""
                sha = m.get("sha") or ""
                size = int(m.get("size") or 0)
                st = recv_ctx.get_state(sha)
                if st is None or st.size != size or st.rel != rel:
                    # 可能是之前已失败/已结束文件的重复结束帧，或头信息不一致
                    if not error:
                        error = "同步协议错误：文件头不一致或缺少 file_begin（{}）".format(rel)
                    continue
                # 等待所有块到达（第二通道可能稍晚于主通道 file_end）
                wait_limit = max(8.0, float(TRANSFER_STALL_TIMEOUT))
                deadline = time.time() + wait_limit
                extra_wait_since = time.time()
                last_seen = len(st.done)
                with st.lock:
                    while len(st.done) < st.total and not (cancel is not None and cancel.is_set()):
                        # 小文件/单通道文件都从主连接按序到达，file_end 之前已全部处理；
                        # 只有启用了第二数据通道的块才可能乱序晚到，不能在这里无条件长等
                        if not st.extra or recv_ctx.error:
                            break
                        if recv_ctx.extra_broken and (time.time() - extra_wait_since) > 1.5:
                            break
                        if time.time() >= deadline:
                            break
                        if len(st.done) != last_seen:
                            last_seen = len(st.done)
                            extra_wait_since = time.time()
                            deadline = time.time() + wait_limit
                        st.cond.wait(0.2)
                missing = st.missing_indices()
                if missing:
                    with recv_ctx.write_lock:
                        st.close_handle()
                    # 大小文件都支持按缺失块独立重试；连续缺失/校验失败才退回整文件重试
                    if st.retry_rounds < CHUNK_RETRY_ROUNDS:
                        st.retry_rounds += 1
                        st.extra = False
                        st.last_error = "缺少 {} 个数据块".format(len(missing))
                        stats.files_retries += 1
                        con.send_msg({"t": "file_retry", "rel": rel, "sha": sha,
                                      "chunks": missing, "error": st.last_error},
                                     waiting="file_retry")
                        continue
                    err = "接收不完整：缺少 {} 个数据块（{}）".format(len(missing), rel)
                    _cleanup_state(st, remove_part=True)
                    # 单文件缺块只回 file_bad，由发送方整文件重试；不把整次操作直接判死
                    con.send_msg({"t": "file_bad", "rel": rel, "sha": sha, "error": err},
                                 waiting="file_bad")
                    continue
                with recv_ctx.write_lock:
                    st.close_handle()
                    recv_ctx.remove_state(sha)
                ok = False
                if os.path.isfile(st.pp) and os.path.getsize(st.pp) == size \
                        and _verify_sha(st.pp, sha, cancel):
                    cpath = _cache_path(ctx, sha)
                    dst = os.path.join(stage_dir, rel.replace("/", os.sep))
                    ok = _cache_and_place_part(st.pp, cpath, dst, size)
                    if ok:
                        sp = _part_state_path(ctx, sha)
                        if os.path.isfile(sp):
                            try:
                                os.remove(sp)
                            except OSError:
                                pass
                if ok:
                    stats.files_received += 1
                    stats.files_done += 1
                    con.send_msg({"t": "file_ok", "rel": rel, "sha": sha}, waiting="file_ok")
                else:
                    try:
                        st.save_state(force=True)
                    except Exception:
                        pass
                    for p in (st.pp, _part_state_path(ctx, sha)):
                        if os.path.isfile(p):
                            try:
                                os.remove(p)
                            except OSError:
                                pass
                    con.send_msg({"t": "file_bad", "rel": rel, "sha": sha,
                                  "error": "文件 SHA-256 校验失败"}, waiting="file_bad")
                continue
            raise SyncError("同步协议错误：未知消息 {}".format(t))
    finally:
        # 取消/异常/正常结束：持有 write_lock 期间先保存块状态并关闭句柄，
        # 确保第二数据通道线程不会在文件句柄关闭后继续写入
        with recv_ctx.write_lock:
            for st in recv_ctx.active_states():
                try:
                    st.save_state(force=True)
                except Exception:
                    pass
                st.close_handle()
            # 只清理本 op 的内存状态；不删除 .part / 已校验块状态，便于断点续传
            recv_ctx.states = {}
            recv_ctx.op_meta = None

    if error or recv_ctx.error:
        err = error or recv_ctx.error
        _rmtree(stage_dir)
        try:
            con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        except Exception:
            pass
        return {"ok": False, "error": err}
    # 物化重复内容 / 复用缓存中缺失的文件
    for off in offers:
        dst = os.path.join(stage_dir, off["rel"].replace("/", os.sep))
        if os.path.isfile(dst):
            continue
        cpath = _cache_path(ctx, off["sha"])
        if os.path.isfile(cpath) and _copy_verify(cpath, dst, off["sha"], int(off["size"]), cancel):
            stats.files_reused += 1
            stats.add_bytes(processed=int(off["size"]))
        else:
            error = "缺少文件：{}".format(off["rel"])
            break
    if error:
        _rmtree(stage_dir)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": error})
        return {"ok": False, "error": error}
    try:
        got_hash = _content_hash_dir(stage_dir, cancel=cancel)
    except MA.TaskCancelled:
        _rmtree(stage_dir)
        raise
    except Exception as e:
        got_hash = ""
        error = "校验暂存文件失败：{}".format(e)
    if not error and expected_hash and got_hash != expected_hash:
        error = "文件内容校验不一致（实际 {} != 期望 {}）".format(got_hash[:16], expected_hash[:16])
    if error:
        _rmtree(stage_dir)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": error})
        return {"ok": False, "error": error}
    try:
        backup_used = _install_dir(ctx, op, prow, receiver_man, stage_dir, cancel)
    except MA.TaskCancelled:
        _rmtree(stage_dir)
        raise
    except Exception as e:
        _rmtree(stage_dir)
        err = str(e)
        con.send_msg({"t": "op_result", "idx": op["idx"], "ok": False, "error": err})
        return {"ok": False, "error": err}
    _rmtree(stage_dir)
    con.send_msg({"t": "op_result", "idx": op["idx"], "ok": True, "error": "",
                  "dest": dest, "backup": backup_used or ""})
    return {"ok": True, "dest": dest, "backup": backup_used or ""}


def _execute_ops(con: Conn, side, plan, host_man, guest_man, ctx, emit, stats: _Stats,
                 log, cancel, v2=False, extra_conn=None):
    ops = plan.get("ops") or []
    raw_total = max(0, int((plan.get("summary") or {}).get("total_bytes") or 0))
    stats._raw_total = raw_total
    stats.total_bytes = max(1, raw_total)
    stats.ops_total = len(ops)
    # 传输统计从真正开始执行操作算起，避免等待双方确认的时间被算进平均速度/ETA
    stats.reset_transfer_clock()
    stats.phase = "传输"
    results = []
    my_man = host_man if side == "host" else guest_man
    peer_man = guest_man if side == "host" else host_man
    controller = _ConcurrencyController(stats)
    pool = _ChannelPool(con, extra_conn, stats=stats)
    recv_ctx = None
    if v2:
        recv_ctx = _V2RecvCtx(con, extra_conn, emit, stats, cancel, log, diag=con.diag,
                              controller=controller, pool=pool)
        if extra_conn is not None:
            recv_ctx.start_extra_reader()
    try:
        for i, op in enumerate(ops):
            _check_cancel(cancel)
            direction = _op_dir_label(op, side)
            log("[mod] [{}/{}] {}：{}（{:.1f} KB）".format(
                i + 1, len(ops), "发送" if op["from"] == side else "接收",
                op.get("name") or op["pkg"], (op.get("provider_bytes") or 0) / 1024.0))
            emit({"type": "op_start", "idx": i, "total": len(ops),
                  "op": {k: op.get(k) for k in ("pkg", "name", "kind", "diff", "from", "to", "reason",
                                                "provider_ver", "receiver_ver", "provider_bytes",
                                                "provider_files")},
                  "direction": direction, "side": side})
            stats.bytes_processed_before = stats.bytes_processed
            try:
                if op["from"] == side:
                    if v2:
                        res = _sender_op_v2(con, op, side, my_man, emit, stats, cancel,
                                            pool=pool, controller=controller)
                    else:
                        res = _sender_op(con, op, side, my_man, emit, stats, cancel)
                else:
                    if v2:
                        res = _receiver_op_v2(con, op, side, host_man, guest_man, my_man, ctx,
                                              emit, stats, cancel, recv_ctx=recv_ctx)
                    else:
                        res = _receiver_op(con, op, side, host_man, guest_man, my_man, ctx,
                                           emit, stats, cancel)
            except MA.TaskCancelled:
                raise
            except SyncError:
                raise
            except Exception as e:
                raise SyncError("处理 Mod {} 失败：{}".format(op.get("name") or op["pkg"], e))
            ok = bool(res.get("ok"))
            if ok:
                stats.ops_done += 1
            else:
                stats.ops_failed += 1
                stats.failures.append({"pkg": op["pkg"], "name": op.get("name") or op["pkg"],
                                       "error": res.get("error") or "失败"})
            results.append({"idx": i, "pkg": op["pkg"], "ok": ok,
                            "error": res.get("error") or "", "dest": res.get("dest") or "",
                            "backup": res.get("backup") or ""})
            emit({"type": "op_result", "idx": i, "total": len(ops), "ok": ok,
                  "error": res.get("error") or "", "op": op.get("name") or op["pkg"],
                  "pkg": op["pkg"], "direction": direction,
                  "done_ops": stats.ops_done, "failed_ops": stats.ops_failed,
                  "pending_ops": max(0, len(ops) - stats.ops_done - stats.ops_failed)})
            _emit_progress(emit, stats, force=True, op_idx=i, pkg=op["pkg"], name=op.get("name"),
                           direction=direction, file="", file_done=0, file_size=0)
            if not ok:
                log("[mod] 失败：{} — {}".format(op.get("name") or op["pkg"], res.get("error") or ""))
    finally:
        if recv_ctx is not None:
            recv_ctx.stop_extra_reader()
            recv_ctx.save_all_states()
            recv_ctx.close_all_states()
        stats.concurrency = 0
        stats.retrying = False
        stats.blocked = False
        if extra_conn is not None and v2:
            _close_conn_raw(extra_conn)
    stats.phase = "校验"
    _emit_progress(emit, stats, force=True, file="", file_done=0, file_size=0)
    return results


# ================================================================== 配置对齐 / 重扫 / 最终验证

def _write_modsconfig(path: str, order, ctx) -> str:
    """兼容旧调用：通过 V4.6 安全写入流程更新 ModsConfig.xml。"""
    runtime_root = (ctx or {}).get("runtime_root") or ""
    backup_root = (ctx or {}).get("backup_root") or os.path.join(runtime_root or ".", "mod_sync_backups")
    backup_ts = (ctx or {}).get("backup_ts") or ""
    res = MC.apply_modsconfig(path, list(order or []), runtime_root, backup_root,
                              backup_ts, cancel=(ctx or {}).get("cancel"))
    if not res.get("ok"):
        raise SyncError(res.get("error") or "写入 ModsConfig.xml 失败")
    return res.get("backup") or ""


def _verify_received_ops(plan, side, ops_results, cancel=None, progress=None):
    """接收完成后再对落盘目录复算 SHA-256，传输成功不等于内容一定完整。"""
    out = {}
    items = []
    for op, ores in zip(plan.get("ops") or [], ops_results or []):
        if op.get("to") != side or not ores.get("ok"):
            continue
        items.append((op, ores))
    total = len(items)
    if total == 0 and progress is not None:
        try:
            progress({"type": "verify_progress", "done": 0, "total": 0,
                      "pkg": "", "name": "", "ok": True})
        except Exception:
            pass
    for idx, (op, ores) in enumerate(items, 1):
        _check_cancel(cancel)
        pkg = (op.get("pkg") or "").strip().lower()
        dest = ores.get("dest") or ""
        want = op.get("provider_hash") or op.get("content_hash") or ""
        # 优先从 op 的 provider 记录取得 contentHash
        if not want:
            p = op.get("provider") or {}
            want = p.get("contentHash") or p.get("content_hash") or ""
        if not dest or not os.path.isdir(dest):
            result = {"ok": False, "reason": "接收目录不存在，无法复核 SHA-256"}
        elif len(want) != 64:
            result = {"ok": False, "reason": "缺少目标 SHA-256，无法确认接收文件完整性"}
        else:
            try:
                got = _content_hash_dir(dest, cancel=cancel)
            except MA.TaskCancelled:
                raise
            except Exception as e:
                result = {"ok": False, "reason": "复核接收文件失败：{}".format(e)}
            else:
                if got != want:
                    result = {"ok": False, "reason": "接收后文件 SHA-256 校验不一致"}
                else:
                    result = {"ok": True, "reason": ""}
        out[pkg] = result
        if progress is not None:
            try:
                progress({"type": "verify_progress", "done": idx, "total": total,
                          "pkg": pkg, "name": op.get("name") or pkg,
                          "ok": bool(result.get("ok")),
                          "reason": result.get("reason") or ""})
            except Exception:
                pass
    return out


def _apply_config(ctx, side, local_man, plan, ops_results) -> dict:
    """兼容旧接口：调用 V4.6 自动配置（含依赖校验与安全写入）。"""
    res = MC.auto_configure(
        plan, side, local_man, ctx.get("peer_man") or {}, ops_results, ctx,
        cancel=ctx.get("cancel"))
    return {
        "changed": bool(res.get("config_changed")),
        "backup": res.get("config_backup") or "",
        "order": res.get("order") or [],
        "removed": res.get("extra_disabled") or [],
        "result": res,
    }


def _default_rescan(ctx, cancel, fresh_dirs):
    sc = MA.Scanner(ctx["paths"], ctx["cache_path"], cancel=cancel, fresh_dirs=fresh_dirs)
    man = sc.scan(role="A")
    sc.save_cache()
    return man


def _pack_manifest(man: dict) -> str:
    raw = json.dumps(man, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw, 3)).decode("ascii")


def _unpack_manifest(s: str) -> dict:
    raw = zlib.decompress(base64.b64decode(s))
    return json.loads(raw.decode("utf-8"))


def _exchange_final_manifest(con: Conn, side, final_man, cancel):
    payload = _pack_manifest(final_man)
    if side == "host":
        con.send_msg({"t": "final_manifest", "z": payload}, waiting="final_manifest")
        m = con.recv_msg(cancel=cancel, waiting="final_manifest",
                         stall_timeout=FINALIZE_TIMEOUT)
    else:
        m = con.recv_msg(cancel=cancel, waiting="final_manifest",
                         stall_timeout=FINALIZE_TIMEOUT)
        con.send_msg({"t": "final_manifest", "z": payload}, waiting="final_manifest")
    if m.get("t") != "final_manifest":
        raise SyncError("验证阶段未收到对方最终清单")
    return _unpack_manifest(m.get("z") or "")


def _post_sync(con, side, plan, ops_results, local_man, peer_man, ctx, emit, stats: _Stats,
               log, cancel, scan_callback, apply_order_flag):
    _check_cancel(cancel)
    # 1) 文件校验：对已落盘的接收目录重新计算 SHA-256
    if getattr(con, "diag", None) is not None:
        con.diag.set_phase("verify_files", "verify_files")
    emit({"type": "stage", "stage": "verify_files", "text": "正在校验已接收文件（SHA-256 完整性校验）…"})
    recv_verify = _verify_received_ops(plan, side, ops_results, cancel=cancel,
                                       progress=emit)
    # 2) 依赖、游戏版本、DLC 兼容性检查 + 3) 自动生成并安全写入 ModsConfig.xml
    if getattr(con, "diag", None) is not None:
        con.diag.set_phase("deps", "deps")
    emit({"type": "stage", "stage": "deps", "text": "正在检查依赖、游戏版本与 DLC 兼容性…"})
    cfg = MC.auto_configure(
        plan, side, local_man, peer_man, ops_results, ctx,
        cancel=cancel, emit=emit, log=log,
        received_verify=recv_verify)
    if cfg.get("config_changed"):
        log("[mod] ModsConfig.xml 已自动配置并同步加载顺序（备份：{}）".format(
            cfg.get("config_backup") or ""))
    # 4) 重新读取配置并重新扫描本机真实环境
    if getattr(con, "diag", None) is not None:
        con.diag.set_phase("rescan", "rescan")
    emit({"type": "stage", "stage": "rescan", "text": "正在重新读取配置并扫描验证最终环境…"})
    fresh = list(ctx.get("touched_dirs") or [])
    if scan_callback is not None:
        final_man = scan_callback(cancel, fresh)
    else:
        final_man = _default_rescan(ctx, cancel, fresh)
    _check_cancel(cancel)
    if getattr(con, "diag", None) is not None:
        con.diag.set_phase("final_exchange", "final_manifest")
    emit({"type": "stage", "stage": "final_exchange", "text": "正在交换最终清单并验证双方环境一致性…"})
    peer_final = _exchange_final_manifest(con, side, final_man, cancel)
    emit({"type": "stage", "stage": "final_exchange",
          "text": "最终清单已交换，正在逐项比较双方文件、启用列表与加载顺序…"})
    res = MA.compare(final_man, peer_final, hide_paths=True, cancel=cancel)
    # 5) 双方最终环境严格校验（配置实际内容、完整性、启用列表、顺序、依赖、重复）
    emit({"type": "stage", "stage": "final_exchange",
          "text": "正在核对最终环境：配置内容、依赖、重复项与双方一致性…"})
    final_validation = MC.validate_final_environment(
        final_man, peer_final, cfg.get("order") or [], cfg,
        compare_res=res, plan=plan)
    unresolved = plan.get("unresolved") or []
    conflicts = plan.get("conflicts") or []
    extra_plan = [x for x in (plan.get("extra_mods") or []) if x.get("side") == side]
    auto_ok = bool(cfg.get("ok"))
    all_ok = (bool(res.get("ok"))
              and bool(final_validation.get("ok"))
              and auto_ok
              and int(cfg.get("failed_count") or 0) == 0
              and int(cfg.get("unprocessed_count") or 0) == 0
              and stats.ops_failed == 0
              and not unresolved
              and not conflicts)
    session = {
        "side": side,
        "ok": bool(all_ok),
        "compare_ok": bool(res.get("ok")),
        "final_validation_ok": bool(final_validation.get("ok")),
        "final_validation": final_validation,
        "ops_total": stats.ops_total,
        "ops_done": stats.ops_done,
        "ops_failed": stats.ops_failed,
        "failed": list(stats.failures),
        "unresolved": len(unresolved),
        "conflicts": len(conflicts),
        "duplicates": len(plan.get("duplicates") or []),
        "files_sent": stats.files_sent,
        "files_received": stats.files_received,
        "files_reused": stats.files_reused,
        "files_retries": stats.files_retries,
        "resumed_files": stats.resumed_files,
        "bytes_network": stats.bytes_network,
        "bytes_processed": stats.bytes_processed,
        "elapsed": round(time.time() - stats.t0, 2),
        "config_changed": bool(cfg.get("config_changed")),
        "config_written": bool(cfg.get("config_written")),
        "config_backup": cfg.get("config_backup") or "",
        "config_error": cfg.get("config_error") or "",
        "config_status": cfg.get("status") or "failed",
        "config_ok": auto_ok,
        "auto_result": cfg,
        "installed_count": int(cfg.get("installed_count") or 0),
        "auto_enabled_count": int(cfg.get("auto_enabled_count") or 0),
        "newly_enabled_count": int(cfg.get("newly_enabled_count") or 0),
        "order_adjusted_count": int(cfg.get("order_adjusted_count") or 0),
        "auto_config_failed_count": int(cfg.get("failed_count") or 0),
        "unprocessed_count": int(cfg.get("unprocessed_count") or 0),
        "failed_items": list(cfg.get("failed_items") or []),
        "pending_items": list(cfg.get("pending_items") or []),
        "auto_resolved": list(cfg.get("auto_resolved") or []),
        "auto_resolved_count": len(cfg.get("auto_resolved") or []),
        "config_order": list(cfg.get("order") or []),
        "order_target": (plan.get("order") or {}).get("target") or [],
        "config_validation": cfg.get("validation") or {},
        "backup_dir": os.path.join(ctx["backup_root"], ctx["backup_ts"]),
        "policy": plan.get("policy"),
        "target": plan.get("target") or "",
        "apply_order": bool(plan.get("apply_order")),
        "extra_mods": len(extra_plan),
        "extra_mods_plan": extra_plan,
        "extra_disabled": list(cfg.get("extra_disabled") or []),
        "unresolved_items": unresolved,
        "conflict_items": conflicts,
    }
    emit({"type": "final", "compare": res, "session": session,
          "config": cfg, "final_validation": final_validation})
    return {
        "local_manifest": final_man,
        "peer_manifest": peer_final,
        "compare": res,
        "session": session,
        "config": cfg,
        "final_validation": final_validation,
        "summary": session,
    }


# ================================================================== 会话入口

def _build_result(plan, stats, res):
    return res


def _stage_error_category(phase: str) -> str:
    phase = phase or ""
    if phase in ("init", "service_start", "connecting", "listen"):
        return "连接失败"
    if phase == "handshake":
        return "握手失败"
    if phase in ("recv_manifest", "send_manifest", "parse_manifest", "exchange_manifest"):
        return "清单交换失败"
    if phase in ("compare", "plan"):
        return "比较失败"
    return "同步失败"


def _stage_error_text(cat: str, msg: str, diag=None) -> str:
    msg = (str(msg) or "未知错误").strip()
    if msg.startswith(cat):
        text = msg
    else:
        text = "{}：{}".format(cat, msg)
    if diag is not None:
        try:
            snap = diag.snapshot()
            extra = "阶段={} · 等待={} · 已发送={}B · 已接收={}B".format(
                snap.get("phase") or "-", snap.get("waiting_for") or "-",
                int(snap.get("bytes_sent") or 0), int(snap.get("bytes_received") or 0))
            if snap.get("timeout_phase"):
                extra += " · 超时阶段={}".format(snap.get("timeout_phase"))
            text = "{}（{}）".format(text, extra)
        except Exception:
            pass
    return text


_TRACE_LOCK = threading.Lock()


def _trace_session(runtime_root, side, session_id, msg):
    """把关键连接生命周期追加到运行目录日志，便于双方按会话 ID / 时间对齐。"""
    if not runtime_root:
        return
    try:
        os.makedirs(runtime_root, exist_ok=True)
        path = os.path.join(runtime_root, "mod_sync_session.log")
        line = "[{}][{}][{}] {}\n".format(
            time.strftime("%Y-%m-%d %H:%M:%S"), side, session_id or "-", msg)
        with _TRACE_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _handshake_error_is_fatal(e) -> bool:
    msg = str(e or "")
    fatal = ("配对码不匹配", "对方拒绝连接", "拒绝连接", "帧解析失败",
             "帧长度异常", "单帧过大", "协议版本", "同步协议")
    return any(k in msg for k in fatal)


def _handshake_error_is_retryable(e) -> bool:
    """握手完成前连接被中止/重置，或握手等待超时：在总连接超时内重试。

    双方启动时间有先后时，本地 OpenP2P 代理可能已接受 TCP，而远端房主隧道/服务
    尚未就绪；握手会表现为等待超时（已接收 0 字节）。在总超时内关闭本次 Socket
    重试即可自动等到对方就绪；配对错误、协议错误仍立即失败。
    """
    msg = str(e or "")
    if _handshake_error_is_fatal(e):
        return False
    retry_markers = (
        "发送失败", "接收失败", "连接被对方关闭", "接收不完整", "连接已断开",
        "接收超时", "发送超时",
        "WinError 10053", "WinError 10054", "WinError 10061",
        "ConnectionResetError", "ConnectionAbortedError",
    )
    return any(k in msg for k in retry_markers)


def _safe_close_socket(sock, diag=None, reason="", by="local"):
    """幂等关闭会话 socket：只由所属会话线程调用，并记录关闭方与关闭原因。"""
    if sock is None:
        return
    if diag is not None:
        try:
            diag.note_close(reason, by)
        except Exception:
            pass
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass


def _wait_retry(cancel, seconds: float):
    delay = max(0.0, float(seconds))
    if cancel is not None:
        if cancel.wait(delay):
            raise MA.TaskCancelled("用户手动停止")
    elif delay > 0:
        time.sleep(delay)


def _accept_loop(srv, cancel, timeout, emit=None, diag=None):
    deadline = time.time() + max(0.05, float(timeout))
    srv.settimeout(LISTEN_POLL)
    if diag is not None:
        try:
            diag.set_waiting("accept")
            diag.last_socket_op = "accept"
        except Exception:
            pass
    while time.time() < deadline:
        _check_cancel(cancel)
        try:
            conn, addr = srv.accept()
            return conn, addr
        except socket.timeout:
            continue
        except OSError as e:
            if cancel is not None and cancel.is_set():
                raise MA.TaskCancelled("用户手动停止")
            raise SyncError("接受连接失败：{}".format(e))
    raise SyncError("等待对方连接超时（{} 秒）".format(int(float(timeout))))


def server_session(bind_port, pair, mine, runtime_root, paths, cache_path="",
                   policy="auto", apply_order=True, confirm_evt=None, reject_evt=None,
                   on_event=None, log=None, cancel=None, timeout=CONNECT_TIMEOUT,
                   scan_callback=None, handshake_timeout=None, send_timeout=None,
                   recv_timeout=None, confirm_timeout=None, diag_ctx=None) -> dict:
    """房主端：监听 → 配对握手 → 交换清单 → 发送计划 → 双方确认 → 双向传输 → 重扫验证

    握手完成前的连接中断（OpenP2P 代理提前接受/远端服务未就绪/对端重试）只关闭
    该次 Socket 并继续 accept；握手完成后的任何断开都按真实会话失败上报。
    """
    emit = _emit_cb(on_event)
    logf = log or (lambda s: None)
    diag = CommsDiag("host")
    diag.apply_context(diag_ctx or {})
    with _DIAG_LOCK:
        LAST_DIAGNOSTICS["host"] = diag
    hs_to = HANDSHAKE_TIMEOUT if handshake_timeout is None else max(0.05, float(handshake_timeout))
    send_to = MANIFEST_TIMEOUT if send_timeout is None else max(0.05, float(send_timeout))
    recv_to = MANIFEST_TIMEOUT if recv_timeout is None else max(0.05, float(recv_timeout))

    def _stage(name, text, waiting=""):
        diag.set_phase(name, waiting)
        emit({"type": "stage", "stage": name, "text": text, "phase": name,
              "diag": diag.snapshot()})

    srv = None
    conn = None
    con = None
    ctx = None
    extra_conn = None
    v2 = False

    def _close_srv():
        nonlocal srv
        s = srv
        srv = None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    _trace_session(runtime_root, "host", diag.session_id,
                   "session_start tunnel_pid={} bind_port={}".format(diag.tunnel_pid, bind_port))
    try:
        _check_cancel(cancel)
        _stage("service_start", "正在启动清单交换服务（端口 {}）…".format(bind_port), "bind")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", int(bind_port)))
        srv.listen(4)
        diag.set_socket("listening")
        logf("[mod] 双向同步已监听 127.0.0.1:{}，等待对方通过隧道连入…（会话 {}，OpenP2P PID {}）".format(
            bind_port, diag.session_id, diag.tunnel_pid if diag.tunnel_pid else "-"))
        deadline = time.time() + max(0.05, float(timeout))
        attempt = 0
        last_hs_error = ""
        while True:
            _check_cancel(cancel)
            remain = deadline - time.time()
            if remain <= 0:
                msg = "等待对方连接超时（{} 秒）".format(int(float(timeout)))
                if last_hs_error:
                    msg += "；最近一次握手失败：{}".format(last_hs_error)
                raise SyncError(msg)
            diag.set_socket("listening")
            if attempt == 0:
                _stage("connecting",
                       "清单交换服务已启动，正在连接对方（等待好友连入端口 {}；请确认好友已点击「开始同步」并使用相同 UID/配对码）…".format(bind_port),
                       "accept")
            else:
                _stage("connecting",
                       "上一次连接在握手完成前中断（{}）；继续等待好友重连（第 {} 次）…".format(
                           last_hs_error[:100], attempt + 1), "accept")
            conn, addr = _accept_loop(srv, cancel, remain, emit, diag=diag)
            attempt += 1
            diag.begin_attempt()
            _configure_tcp_socket(conn)
            conn.settimeout(0.5)
            diag.mark_connected(addr)
            _stage("handshake",
                   "已建立 TCP 连接（{}，第 {} 次），正在进行握手与配对码校验…".format(addr[0], attempt),
                   "hello")
            logf("[mod] 对方已连入：{}:{}（第 {} 次）".format(addr[0], addr[1], attempt))
            try:
                hello = MA._handshake_server(
                    conn, pair, cancel=cancel,
                    timeout=min(hs_to, max(0.05, deadline - time.time())),
                    diag=diag) or {}
            except MA.TaskCancelled:
                raise
            except Exception as e:
                if not _handshake_error_is_retryable(e):
                    raise
                last_hs_error = str(e)
                diag.note_attempt_failed(last_hs_error)
                logf("[mod] 入站连接在握手完成前未完成（第 {} 次）：{}；关闭该 Socket 并继续等待对方重连".format(
                    attempt, last_hs_error))
                _trace_session(runtime_root, "host", diag.session_id,
                               "handshake_aborted attempt={} error={}".format(attempt, last_hs_error))
                _safe_close_socket(conn, diag, "handshake_aborted_retry", "host")
                conn = None
                if time.time() >= deadline:
                    raise SyncError("握手阶段连接未完成且等待重连超时：{}".format(last_hs_error))
                _wait_retry(cancel, 0.2)
                continue
            peer_caps = hello.get("caps") if isinstance(hello, dict) else None
            v2 = bool(isinstance(peer_caps, (list, tuple)) and TRANSFER_CAP in peer_caps)
            diag.transport = "v2" if v2 else "legacy"
            diag.mark_handshake()
            break
        _stage("recv_manifest", "握手完成，正在接收对方清单…", "manifest_begin")
        logf("[mod] 配对码校验通过")
        peer = _server_exchange_manifest(conn, mine, cancel, emit, logf, diag=diag,
                                         recv_timeout=recv_to, send_timeout=send_to)
        _stage("compare", "完整清单已交换，正在比较双方环境并生成同步计划…",
               "build_plan")
        plan = build_plan(mine, peer, policy=policy, apply_order=apply_order,
                          progress=emit)
        con = Conn(conn, cancel, diag=diag, send_timeout=send_to, recv_timeout=recv_to)
        diag.set_waiting("send_plan")
        con.send_msg({"t": "plan", "plan": plan}, waiting="send_plan")
        emit({"type": "plan", "plan": plan, "side": "host"})
        _confirm_phase(con, "host", confirm_evt, reject_evt, emit, logf, cancel,
                       confirm_timeout=confirm_timeout)
        if v2 and (plan.get("ops") or []):
            try:
                xs = _host_setup_extra_channel(srv, con, diag, cancel, logf)
                if xs is not None:
                    _configure_tcp_socket(xs)
                    extra_conn = Conn(xs, cancel, diag=diag,
                                      send_timeout=15.0,
                                      recv_timeout=max(recv_to, TRANSFER_STALL_TIMEOUT))
            except MA.TaskCancelled:
                raise
            except Exception as e:
                logf("[mod] 第二数据通道启用失败，继续使用主连接：{}".format(e))
                extra_conn = None
        ctx = _session_ctx(runtime_root, "host", mine, peer, paths, cache_path, cancel)
        stats = _Stats((plan.get("summary") or {}).get("total_bytes", 0),
                       (plan.get("summary") or {}).get("total_files", 0))
        stats.tunnel_type = diag.tunnel_conn_type or "unknown"
        diag.set_phase("transfer", "op")
        ops_results = _execute_ops(con, "host", plan, mine, peer, ctx, emit, stats, logf, cancel,
                                   v2=v2, extra_conn=extra_conn)
        extra_conn = None
        out = _post_sync(con, "host", plan, ops_results, mine, peer, ctx, emit, stats, logf,
                         cancel, scan_callback, apply_order)
        _safe_close_socket(conn, diag, "session_done", "host")
        conn = None
        _close_srv()
        diag.finish("done")
        snap = diag.snapshot()
        _trace_session(runtime_root, "host", diag.session_id,
                       "session_done phase={} sent={} received={}".format(
                           snap.get("phase"), snap.get("bytes_sent"), snap.get("bytes_received")))
        out["diagnostics"] = snap
        try:
            out["session"]["diagnostics"] = snap
        except Exception:
            pass
        emit({"type": "diag", "diag": snap})
        return out
    except MA.TaskCancelled:
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            _safe_close_socket(conn, diag, "cancelled_local", "host")
            conn = None
        _close_srv()
        diag.finish("cancelled")
        _trace_session(runtime_root, "host", diag.session_id, "cancelled")
        raise
    except Exception as e:
        if cancel is not None and cancel.is_set():
            if extra_conn is not None:
                _close_conn_raw(extra_conn)
                extra_conn = None
            if conn is not None:
                _safe_close_socket(conn, diag, "cancelled_local", "host")
                conn = None
            _close_srv()
            diag.finish("cancelled")
            _trace_session(runtime_root, "host", diag.session_id,
                           "cancelled_after_error error={}".format(e))
            raise MA.TaskCancelled("用户手动停止") from e
        phase = diag.snapshot().get("phase") or "init"
        diag.note_error(phase, str(e))
        if "超时" in str(e) and not diag.snapshot().get("timeout_phase"):
            diag.note_timeout(phase, str(e))
        cat = _stage_error_category(phase)
        friendly = _stage_error_text(cat, str(e), diag)
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            _safe_close_socket(conn, diag, "local_error_" + str(phase), "host")
            conn = None
        _close_srv()
        diag.finish("failed")
        snap = diag.snapshot()
        _trace_session(runtime_root, "host", diag.session_id,
                       "failed phase={} error={} close_reason={} attempts={} waiting={}".format(
                           phase, str(e), snap.get("close_reason"),
                           snap.get("connect_attempts"), snap.get("waiting_for")))
        try:
            emit({"type": "stage", "stage": "error", "phase": phase, "category": cat,
                  "text": friendly, "diag": snap})
        except Exception:
            pass
        raise SyncError(friendly) from e
    finally:
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            try:
                _safe_close_socket(conn, diag,
                                   diag.snapshot().get("close_reason") or "finally_cleanup", "host")
            except Exception:
                pass
            conn = None
        _close_srv()
        diag.set_socket("closed")
        if ctx is not None:
            _rmtree(ctx.get("stage_root") or "")
            os.makedirs(ctx["stage_root"], exist_ok=True)


def client_session(peer_uid, proxy_port, pair, mine, runtime_root, paths, cache_path="",
                   policy="auto", apply_order=True, confirm_evt=None, reject_evt=None,
                   on_event=None, log=None, cancel=None, timeout=CONNECT_TIMEOUT,
                   scan_callback=None, handshake_timeout=None, send_timeout=None,
                   recv_timeout=None, confirm_timeout=None, diag_ctx=None) -> dict:
    """好友端：连接本机代理端口 → 配对握手 → 交换清单 → 收到计划 → 双方确认 → 双向传输 → 重扫验证

    OpenP2P 本地代理会在远端房主隧道/服务就绪前先 accept，然后中止连接（Windows
    表现为 WinError 10053）。握手完成前的中断属于“连接建立阶段”，关闭本次 Socket
    并在总超时内重试；一旦握手完成，后续任何断开都按真实会话失败上报，不自动重连。
    """
    emit = _emit_cb(on_event)
    logf = log or (lambda s: None)
    diag = CommsDiag("guest")
    diag.apply_context(diag_ctx or {})
    with _DIAG_LOCK:
        LAST_DIAGNOSTICS["guest"] = diag
    hs_to = HANDSHAKE_TIMEOUT if handshake_timeout is None else max(0.05, float(handshake_timeout))
    send_to = MANIFEST_TIMEOUT if send_timeout is None else max(0.05, float(send_timeout))
    recv_to = MANIFEST_TIMEOUT if recv_timeout is None else max(0.05, float(recv_timeout))

    def _stage(name, text, waiting=""):
        diag.set_phase(name, waiting)
        emit({"type": "stage", "stage": name, "text": text, "phase": name,
              "diag": diag.snapshot()})

    conn = None
    con = None
    ctx = None
    extra_conn = None
    v2 = False
    _trace_session(runtime_root, "guest", diag.session_id,
                   "session_start tunnel_pid={} proxy_port={} peer_uid={}".format(
                       diag.tunnel_pid, proxy_port, peer_uid))
    try:
        _check_cancel(cancel)
        deadline = time.time() + max(0.05, float(timeout))
        last = ""
        attempt = 0
        diag.set_socket("connecting")
        while True:
            _check_cancel(cancel)
            remain = deadline - time.time()
            if remain <= 0:
                raise SyncError("连接对方超时（约 {:.0f} 秒，共尝试 {} 次）：{}".format(
                    float(timeout), attempt, last or "无法连接"))
            attempt += 1
            diag.begin_attempt()
            diag.set_socket("connecting")
            _stage("connecting",
                   "正在连接对方（本机代理端口 {}，第 {} 次尝试）…".format(proxy_port, attempt),
                   "tcp_connect")
            try:
                conn = socket.create_connection(("127.0.0.1", int(proxy_port)),
                                                timeout=min(6.0, remain))
            except OSError as e:
                conn = None
                last = str(e)
                diag.note_attempt_failed(last)
                diag.set_waiting("tcp_connect_retry")
                wait = min(1.0, max(0.0, deadline - time.time()))
                _wait_retry(cancel, wait)
                continue
            _check_cancel(cancel)
            _configure_tcp_socket(conn)
            conn.settimeout(0.5)
            diag.mark_connected("127.0.0.1:{}".format(proxy_port))
            _stage("handshake",
                   "已建立 TCP 连接（第 {} 次），正在进行握手与配对码校验…".format(attempt),
                   "hello_ok")
            logf("[mod] 已连上本地代理 127.0.0.1:{}（第 {} 次尝试，会话 {}）".format(
                proxy_port, attempt, diag.session_id))
            try:
                hello_resp = MA._handshake_client(
                    conn, pair, mine, cancel=cancel,
                    timeout=min(hs_to, max(0.05, deadline - time.time())),
                    diag=diag) or {}
            except MA.TaskCancelled:
                raise
            except Exception as e:
                last = str(e)
                if not _handshake_error_is_retryable(e):
                    raise
                diag.note_attempt_failed(last)
                logf("[mod] 本地代理已接受连接，但握手完成前未完成（第 {} 次）：{}；关闭本次 Socket 并在总超时内重试".format(
                    attempt, last))
                _trace_session(runtime_root, "guest", diag.session_id,
                               "handshake_aborted attempt={} error={}".format(attempt, last))
                _safe_close_socket(conn, diag, "handshake_aborted_before_session", "guest")
                conn = None
                diag.set_waiting("handshake_retry")
                wait = min(0.5, max(0.0, deadline - time.time()))
                _wait_retry(cancel, wait)
                continue
            peer_caps = hello_resp.get("caps") if isinstance(hello_resp, dict) else None
            v2 = bool(isinstance(peer_caps, (list, tuple)) and TRANSFER_CAP in peer_caps)
            diag.transport = "v2" if v2 else "legacy"
            diag.mark_handshake()
            break
        _stage("send_manifest", "握手完成，正在发送本机清单…", "send_manifest")
        logf("[mod] 配对码校验通过")
        peer = _client_exchange_manifest(conn, mine, cancel, emit, logf, diag=diag,
                                         recv_timeout=recv_to, send_timeout=send_to)
        _stage("compare", "完整清单已交换，正在比较双方环境并等待同步计划…", "plan")
        con = Conn(conn, cancel, diag=diag, send_timeout=send_to, recv_timeout=recv_to)
        msg = con.recv_msg(cancel=cancel, waiting="plan")
        if msg.get("t") != "plan":
            raise SyncError("同步协议错误：期望同步计划，收到 {}".format(msg.get("t")))
        plan = msg.get("plan") or {}
        if int(plan.get("schema") or 0) != SYNC_SCHEMA:
            raise SyncError("对方同步协议版本不兼容（schema={}）".format(plan.get("schema")))
        emit({"type": "plan", "plan": plan, "side": "guest"})
        _confirm_phase(con, "guest", confirm_evt, reject_evt, emit, logf, cancel,
                       confirm_timeout=confirm_timeout)
        if v2 and (plan.get("ops") or []):
            try:
                xs = _guest_setup_extra_channel(con, proxy_port, diag, cancel, logf)
                if xs is not None:
                    _configure_tcp_socket(xs)
                    extra_conn = Conn(xs, cancel, diag=diag,
                                      send_timeout=15.0,
                                      recv_timeout=max(recv_to, TRANSFER_STALL_TIMEOUT))
            except MA.TaskCancelled:
                raise
            except Exception as e:
                logf("[mod] 第二数据通道启用失败，继续使用主连接：{}".format(e))
                extra_conn = None
        ctx = _session_ctx(runtime_root, "guest", mine, peer, paths, cache_path, cancel)
        stats = _Stats((plan.get("summary") or {}).get("total_bytes", 0),
                       (plan.get("summary") or {}).get("total_files", 0))
        stats.tunnel_type = diag.tunnel_conn_type or "unknown"
        diag.set_phase("transfer", "op")
        ops_results = _execute_ops(con, "guest", plan, peer, mine, ctx, emit, stats, logf, cancel,
                                   v2=v2, extra_conn=extra_conn)
        extra_conn = None
        out = _post_sync(con, "guest", plan, ops_results, mine, peer, ctx, emit, stats, logf,
                         cancel, scan_callback, plan.get("apply_order", True))
        _safe_close_socket(conn, diag, "session_done", "guest")
        conn = None
        diag.finish("done")
        snap = diag.snapshot()
        _trace_session(runtime_root, "guest", diag.session_id,
                       "session_done phase={} sent={} received={}".format(
                           snap.get("phase"), snap.get("bytes_sent"), snap.get("bytes_received")))
        out["diagnostics"] = snap
        try:
            out["session"]["diagnostics"] = snap
        except Exception:
            pass
        emit({"type": "diag", "diag": snap})
        return out
    except MA.TaskCancelled:
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            _safe_close_socket(conn, diag, "cancelled_local", "guest")
            conn = None
        diag.finish("cancelled")
        _trace_session(runtime_root, "guest", diag.session_id, "cancelled")
        raise
    except Exception as e:
        if cancel is not None and cancel.is_set():
            if extra_conn is not None:
                _close_conn_raw(extra_conn)
                extra_conn = None
            if conn is not None:
                _safe_close_socket(conn, diag, "cancelled_local", "guest")
                conn = None
            diag.finish("cancelled")
            _trace_session(runtime_root, "guest", diag.session_id,
                           "cancelled_after_error error={}".format(e))
            raise MA.TaskCancelled("用户手动停止") from e
        phase = diag.snapshot().get("phase") or "init"
        diag.note_error(phase, str(e))
        if "超时" in str(e) and not diag.snapshot().get("timeout_phase"):
            diag.note_timeout(phase, str(e))
        cat = _stage_error_category(phase)
        friendly = _stage_error_text(cat, str(e), diag)
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            _safe_close_socket(conn, diag, "local_error_" + str(phase), "guest")
            conn = None
        diag.finish("failed")
        snap = diag.snapshot()
        _trace_session(runtime_root, "guest", diag.session_id,
                       "failed phase={} error={} close_reason={} attempts={} waiting={}".format(
                           phase, str(e), snap.get("close_reason"),
                           snap.get("connect_attempts"), snap.get("waiting_for")))
        try:
            emit({"type": "stage", "stage": "error", "phase": phase, "category": cat,
                  "text": friendly, "diag": snap})
        except Exception:
            pass
        raise SyncError(friendly) from e
    finally:
        if extra_conn is not None:
            _close_conn_raw(extra_conn)
            extra_conn = None
        if conn is not None:
            try:
                _safe_close_socket(conn, diag,
                                   diag.snapshot().get("close_reason") or "finally_cleanup", "guest")
            except Exception:
                pass
            conn = None
        diag.set_socket("closed")
        if ctx is not None:
            _rmtree(ctx.get("stage_root") or "")
            os.makedirs(ctx["stage_root"], exist_ok=True)


# ================================================================== 回滚最近一次备份

def rollback_backup(backup_dir: str, paths: dict, log=None, cancel=None) -> dict:
    """把某次同步备份的 Mod 目录与 ModsConfig.xml 恢复到原位置（显式操作，供界面按钮调用）"""
    logf = log or (lambda s: None)
    if not backup_dir or not os.path.isdir(backup_dir):
        raise SyncError("找不到备份目录：{}".format(backup_dir))
    restored = []
    # ModsConfig
    mc_path = (paths or {}).get("modsconfig") or ""
    for name in sorted(os.listdir(backup_dir)):
        if name.lower().endswith(".xml") and mc_path:
            src = os.path.join(backup_dir, name)
            _ensure_parent(mc_path)
            shutil.copy2(src, mc_path)
            restored.append(mc_path)
            logf("[mod] 已恢复 ModsConfig.xml 备份：{}".format(src))
            break
    # Mods: backup/<backup_ts>/mods/<safe_pkg>/<folder>
    mroot = os.path.join(backup_dir, "mods")
    if os.path.isdir(mroot):
        # 备份目录只记录了原目录名，没有原始根路径；借助当前清单/常规目录结构恢复
        ws = (paths or {}).get("workshop") or ""
        lm = _visible_mods_root(paths or {})
        for pkg in sorted(os.listdir(mroot)):
            pd = os.path.join(mroot, pkg)
            if not os.path.isdir(pd):
                continue
            for folder in sorted(os.listdir(pd)):
                src = os.path.join(pd, folder)
                if not os.path.isdir(src):
                    continue
                # 原位置判定：纯数字且 workshop 存在 → 创意工坊；否则本地 Mods
                target = None
                if ws and folder.isdigit():
                    target = os.path.join(ws, folder)
                elif lm:
                    target = os.path.join(lm, folder)
                if not target:
                    continue
                _rmtree(target)
                _ensure_parent(target)
                shutil.copytree(src, target)
                restored.append(target)
                logf("[mod] 已恢复 Mod 目录：{}".format(target))
    return {"restored": restored, "backup_dir": backup_dir}