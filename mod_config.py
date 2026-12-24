# -*- coding: utf-8 -*-
"""V4.6 Mod 自动启用与加载顺序同步（ModsConfig.xml 安全配置）。

职责：
  * 以目标方有效启用列表与加载顺序为基准，校验 PackageId / 依赖 / 循环 /
    重复 / 游戏版本 / DLC；
  * 使用临时文件 + 重新解析校验 + 原子替换写回 ModsConfig.xml；
  * 写前完整备份，失败/取消/异常退出可回滚恢复；
  * 为最终双方验证提供统一校验。
本模块只处理配置与校验，不修改同步协议、OpenP2P 或 Mod 文件传输。
"""
import hashlib
import heapq
import json
import os
import platform
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape

import mod_align as MA

OFFICIAL_PREFIX = getattr(MA, "OFFICIAL_PREFIX", "ludeon.rimworld")
TASK_DIRNAME = "mod_config_tasks"
JOURNAL_NAME = "apply_state.json"
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class ConfigError(Exception):
    pass


# ================================================================== 基础工具

def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise MA.TaskCancelled("用户手动停止")


def _lower(s):
    return str(s or "").strip().lower()


def _unique(seq):
    out = []
    for x in seq or []:
        k = _lower(x)
        if k and k not in out:
            out.append(k)
    return out


def valid_package_id(pkg):
    p = _lower(pkg)
    if not p or "." not in p:
        return False
    if p.startswith(".") or p.endswith(".") or ".." in p:
        return False
    return bool(_PKG_RE.match(p))


def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def cmp_version(a, b):
    ka, kb = _ver_tuple(a), _ver_tuple(b)
    if not ka or not kb:
        return None
    n = max(len(ka), len(kb))
    ka = ka + (0,) * (n - len(ka))
    kb = kb + (0,) * (n - len(kb))
    return (ka > kb) - (ka < kb)


def version_supported(game_ver, supported):
    """游戏版本是否命中 supportedVersions（空列表视为未声明，不拦截）。"""
    if not supported:
        return True
    gv = _ver_tuple(game_ver)
    if not gv:
        return True       # 未检测到游戏版本时不臆测不兼容
    for s in supported:
        sv = _ver_tuple(s)
        if not sv:
            continue
        n = min(len(gv), len(sv))
        if gv[:n] == sv[:n] and (len(sv) <= len(gv) or len(gv) <= len(sv)):
            return True
    return False


def _official_rank(pkg):
    p = _lower(pkg)
    if p == OFFICIAL_PREFIX:
        return 0
    if p.startswith(OFFICIAL_PREFIX + "."):
        return 1
    if p.startswith(OFFICIAL_PREFIX):
        return 2
    return 3


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path, cancel=None):
    h = hashlib.sha256()
    buf = bytearray(1024 * 1024)
    mv = memoryview(buf)
    try:
        with open(path, "rb", buffering=0) as f:
            while True:
                _check_cancel(cancel)
                n = f.readinto(mv)
                if not n:
                    break
                h.update(mv[:n])
    finally:
        try:
            mv.release()
        except Exception:
            pass
    return h.hexdigest()


def _content_hash_dir(root, cancel=None):
    """与 Scanner.fingerprint / mod_sync._content_hash_dir 相同公式"""
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        _check_cancel(cancel)
        dirnames[:] = sorted([x for x in dirnames
                              if x.lower() not in getattr(MA, "SKIP_DIRS", set())])
        for fn in sorted(filenames):
            if fn.lower() in getattr(MA, "JUNK_NAMES", set()):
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


def _read_raw_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    elif raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        enc = "utf-16"
    else:
        enc = "utf-8"
    try:
        txt = raw.decode(enc)
    except Exception:
        enc = "utf-8"
        txt = raw.decode("utf-8", errors="replace")
    return raw, txt, enc


# ================================================================== ModsConfig.xml 解析 / 写入

def parse_config_strict(path):
    """严格读取 ModsConfig.xml：保留原文、编码、active 原始顺序与重复项。"""
    out = {"ok": False, "path": path or "", "error": "",
           "raw": b"", "text": "", "enc": "utf-8", "sha": "",
           "tag": "activeMods", "active": [], "active_raw": [],
           "duplicates": [], "known": [], "mtime": 0}
    if not path:
        out["error"] = "未设置 ModsConfig.xml 路径"
        return out
    if not os.path.isfile(path):
        out["error"] = "ModsConfig.xml 不存在"
        return out
    try:
        raw, txt, enc = _read_raw_text(path)
        out["mtime"] = int(os.path.getmtime(path))
    except Exception as e:
        out["error"] = "读取 ModsConfig.xml 失败：{}".format(e)
        return out
    out.update(raw=raw, text=txt, enc=enc, sha=_sha256_bytes(raw))
    if not txt.strip():
        out["error"] = "ModsConfig.xml 为空"
        return out
    try:
        # 兼容 BOM / XML 声明，直接按 UTF-8 字节解析
        root = ET.fromstring(txt.encode("utf-8"))
    except Exception as e:
        out["error"] = "XML 解析失败：{}".format(e)
        return out
    if root is None or not str(root.tag):
        out["error"] = "XML 根节点无效"
        return out
    out["root_tag"] = str(root.tag)
    node = root.find("activeMods")
    tag = "activeMods"
    if node is None:
        for alt in ("mods", "activeModsByVersion"):
            node = root.find(alt)
            if node is not None:
                tag = alt
                break
    if node is None:
        out["error"] = "缺少 <activeMods> 节点，无法安全生成配置"
        return out
    out["tag"] = tag
    raw_active = []
    seen = set()
    dups = []
    for li in node.findall("li"):
        v = _lower(li.text)
        if not v:
            continue
        raw_active.append(v)
        if v in seen and v not in dups:
            dups.append(v)
        seen.add(v)
    out["active_raw"] = raw_active
    out["active"] = _unique(raw_active)
    out["duplicates"] = dups
    kn = root.find("knownExpansions")
    if kn is not None:
        for li in kn.findall("li"):
            v = _lower(li.text)
            if v:
                out["known"].append(v)
    out["ok"] = True
    return out


def _new_config_text(txt, tag, order):
    pattern = re.compile(r"<%s>\s*(?:<li>.*?</li>\s*)*</%s>" %
                         (re.escape(tag), re.escape(tag)), re.S | re.I)
    body = "\n".join("    <li>{}</li>".format(_xml_escape(str(p)))
                     for p in order)
    new_node = ("<{0}>\n{1}\n  </{0}>".format(tag, body) if order
                else "<{0}>\n  </{0}>".format(tag))
    new_txt, cnt = pattern.subn(lambda m: new_node, txt, count=1)
    if cnt != 1:
        raise ConfigError("ModsConfig.xml 中找不到 <{}> 节点".format(tag))
    return new_txt


def _backup_config(path, backup_root, backup_ts):
    broot = os.path.join(backup_root, backup_ts or
                         (time.strftime("%Y%m%d_%H%M%S") + "_autoconfig"))
    os.makedirs(broot, exist_ok=True)
    bpath = os.path.join(broot, "ModsConfig.xml")
    n = 1
    while os.path.exists(bpath):
        bpath = os.path.join(broot, "ModsConfig_{}.xml".format(n))
        n += 1
    shutil.copy2(path, bpath)
    # 备份必须与修改前内容逐字节一致
    if _sha256_file(bpath) != _sha256_file(path):
        raise ConfigError("ModsConfig.xml 备份校验失败")
    return bpath


def _task_journal_path(runtime_root):
    if not runtime_root:
        return ""
    return os.path.join(runtime_root, TASK_DIRNAME, JOURNAL_NAME)


def _write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _remove_quiet(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def recover_interrupted_config(paths, runtime_root, log=None):
    """识别并恢复上次异常退出遗留的 ModsConfig 配置任务。

    返回 {found, recovered, completed, restored, error}。
    """
    logf = log or (lambda s: None)
    jpath = _task_journal_path(runtime_root)
    if not jpath or not os.path.isfile(jpath):
        return {"found": False, "recovered": False, "completed": False,
                "restored": "", "error": ""}
    try:
        with open(jpath, "r", encoding="utf-8") as f:
            j = json.load(f)
    except Exception as e:
        _remove_quiet(jpath)
        return {"found": True, "recovered": False, "completed": False,
                "restored": "", "error": "未完成任务记录损坏：{}".format(e)}
    config_path = (paths or {}).get("modsconfig") or j.get("config_path") or ""
    backup = j.get("backup") or ""
    tmp = j.get("tmp") or ""
    target_order = _unique(j.get("target_order") or [])
    original_sha = j.get("original_sha") or ""
    new_sha = j.get("new_sha") or ""
    _remove_quiet(tmp)
    if not backup or not os.path.isfile(backup):
        # 没有可用备份：如果原配置本身仍存在且可解析，不冒险改动
        _remove_quiet(jpath)
        return {"found": True, "recovered": False, "completed": False,
                "restored": "", "error": "找不到未完成配置任务的备份文件"}
    cur = parse_config_strict(config_path)
    cur_sha = cur.get("sha") or ""
    if cur.get("ok") and ((new_sha and cur_sha == new_sha) or
                          (target_order and _unique(cur.get("active")) == target_order)):
        _remove_quiet(jpath)
        logf("[mod-config] 检测到上次配置任务已完成，清理恢复记录")
        return {"found": True, "recovered": False, "completed": True,
                "restored": "", "error": ""}
    if cur.get("ok") and original_sha and cur_sha == original_sha:
        _remove_quiet(jpath)
        logf("[mod-config] 上次配置任务在写入前中断，原配置保持完整")
        return {"found": True, "recovered": False, "completed": False,
                "restored": "", "error": ""}
    # 当前配置缺失/损坏/与预期不符 → 从备份恢复
    try:
        _ensure_parent_dir(config_path)
        restore_tmp = config_path + ".mcon_restore.tmp"
        shutil.copy2(backup, restore_tmp)
        os.replace(restore_tmp, config_path)
        chk = parse_config_strict(config_path)
        if not chk.get("ok"):
            raise ConfigError("备份恢复后 XML 仍无法解析")
        _remove_quiet(jpath)
        logf("[mod-config] 已从备份恢复未完成的 ModsConfig.xml 配置：{}".format(backup))
        return {"found": True, "recovered": True, "completed": False,
                "restored": backup, "error": ""}
    except Exception as e:
        return {"found": True, "recovered": False, "completed": False,
                "restored": "", "error": "恢复备份失败：{}".format(e)}


def _ensure_parent_dir(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def is_game_running(paths=None):
    """尽力检测 RimWorld 是否正在运行（检测失败按未运行处理，不阻塞）。"""
    try:
        if os.name == "nt":
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, timeout=2,
                               creationflags=creation)
            low = (r.stdout or "").lower()
            return ("rimworldwin64.exe" in low) or ("rimworld.exe" in low)
        r = subprocess.run(["pgrep", "-f", "RimWorld"],
                           capture_output=True, text=True, timeout=2)
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except Exception:
        return False


GAME_IMAGE_NAMES = ("RimWorldWin64.exe", "RimWorld.exe")


def close_game(graceful_timeout=2.5, force_timeout=5.0, log=None):
    """自动完全退出 RimWorld：先尝试正常关闭，超时未退出再强制结束进程树并确认。

    返回 {"was_running": bool, "closed": bool, "still_running": bool, "error": str}；
    closed=True 表示当前可以确认游戏已完全退出（含本来就没运行的情况）。
    """
    logf = log or (lambda s: None)
    res = {"was_running": False, "closed": True, "still_running": False, "error": ""}
    try:
        if not is_game_running():
            return res
    except Exception:
        return res
    res["was_running"] = True
    res["closed"] = False
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    def _taskkill(force: bool) -> None:
        for name in GAME_IMAGE_NAMES:
            cmd = ["taskkill"]
            if force:
                cmd.append("/F")
            cmd += ["/T", "/IM", name]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=6,
                                   creationflags=creation, check=False)
                if force and getattr(r, "returncode", 0) not in (0, 128):
                    logf("[mod-config] 强制结束 {} 返回码 {}".format(name, r.returncode))
            except Exception as e:
                logf("[mod-config] 结束 {} 失败：{}".format(name, e))

    def _wait_gone(timeout: float) -> bool:
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            try:
                if not is_game_running():
                    return True
            except Exception:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.3)

    if os.name != "nt":
        # 非 Windows 平台仅做尽力而为（本项目主要运行在 Windows）
        try:
            subprocess.run(["pkill", "-f", "RimWorld"], capture_output=True,
                           timeout=3, check=False)
        except Exception:
            pass
        if _wait_gone(float(graceful_timeout) + float(force_timeout)):
            res["closed"] = True
            return res
        res["still_running"] = True
        res["error"] = "自动退出 RimWorld 失败，请手动完全关闭游戏后重试"
        return res

    # 1) 先请求正常关闭，给游戏自行退出的机会
    _taskkill(False)
    if _wait_gone(graceful_timeout):
        res["closed"] = True
        return res
    # 2) 仍未退出：强制结束整个进程树，并确认进程真的消失
    logf("[mod-config] RimWorld 正常关闭超时，强制结束游戏进程")
    _taskkill(True)
    if _wait_gone(force_timeout):
        res["closed"] = True
        return res
    res["still_running"] = True
    res["error"] = "自动退出 RimWorld 失败，请手动完全关闭游戏后重试"
    return res


def apply_modsconfig(path, new_order, runtime_root, backup_root,
                     backup_ts="", cancel=None, original_info=None,
                     game_running=None, log=None, paths=None):
    """安全写入 ModsConfig.xml：备份 → 临时文件 → 重新解析校验 → 原子替换 → 复核 / 回滚。"""
    logf = log or (lambda s: None)
    res = {"ok": False, "changed": False, "backup": "", "error": "",
           "order": list(new_order), "recovered": None}
    _check_cancel(cancel)
    if not path or not os.path.isfile(path):
        res["error"] = "ModsConfig.xml 不存在"
        return res
    try:
        info = original_info or parse_config_strict(path)
    except Exception as e:
        res["error"] = "读取 ModsConfig.xml 失败：{}".format(e)
        return res
    if not info.get("ok"):
        res["error"] = info.get("error") or "ModsConfig.xml 无法解析"
        return res
    if _unique(new_order) != list(new_order):
        res["error"] = "目标启用列表包含重复条目"
        return res
    if list(info.get("active") or []) == list(new_order):
        res["ok"] = True
        res["changed"] = False
        return res
    # 游戏运行中 / 配置被其他程序修改占用检查
    gr = is_game_running(paths) if game_running is None else bool(game_running)
    if gr:
        res["error"] = "游戏正在运行，请先关闭游戏后再应用配置"
        res["game_running"] = True
        return res
    tmp = path + ".mcon_autoconfig.tmp"
    jpath = _task_journal_path(runtime_root)
    backup = ""
    committed = False
    try:
        # 备份（先于任何修改）
        try:
            backup = _backup_config(path, backup_root, backup_ts)
            res["backup"] = backup
        except Exception as e:
            res["error"] = "备份 ModsConfig.xml 失败：{}".format(e)
            return res
        new_txt = _new_config_text(info.get("text") or "", info.get("tag") or "activeMods",
                                   new_order)
        _check_cancel(cancel)
        # 写临时文件
        with open(tmp, "w", encoding=info.get("enc") or "utf-8", newline="\n") as f:
            f.write(new_txt)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        # 重新解析临时文件确认格式完整
        chk_tmp = parse_config_strict(tmp)
        if not chk_tmp.get("ok"):
            res["error"] = "临时配置校验失败：{}".format(chk_tmp.get("error") or "未知错误")
            return res
        if _unique(chk_tmp.get("active")) != list(new_order):
            res["error"] = "临时配置启用列表与目标不一致"
            return res
        if chk_tmp.get("duplicates"):
            res["error"] = "临时配置存在重复 PackageId"
            return res
        try:
            new_sha = _sha256_file(tmp)
        except Exception:
            new_sha = ""
        # 取消检查（提交前）
        _check_cancel(cancel)
        # 检查原配置是否被其他程序修改/占用
        try:
            cur_sha = _sha256_file(path)
        except PermissionError:
            res["error"] = "配置文件被其他程序占用，已暂停写入"
            return res
        except OSError as e:
            res["error"] = "无法读取配置文件（可能被占用）：{}".format(e)
            return res
        if info.get("sha") and cur_sha != info.get("sha"):
            res["error"] = "配置文件已被其他程序修改，已暂停写入以避免覆盖"
            return res
        try:
            with open(path, "r+b"):
                pass
        except PermissionError:
            res["error"] = "配置文件被其他程序占用，已暂停写入"
            return res
        except OSError as e:
            res["error"] = "配置文件无法写入（可能被占用）：{}".format(e)
            return res
        # 写任务日志（用于异常退出恢复）
        if jpath:
            _write_json_atomic(jpath, {
                "v": 1, "ts": time.time(), "config_path": os.path.abspath(path),
                "backup": backup, "tmp": tmp, "original_sha": info.get("sha") or "",
                "new_sha": new_sha, "target_order": list(new_order),
            })
        # 原子替换
        try:
            os.replace(tmp, path)
            committed = True
        except PermissionError:
            res["error"] = "配置文件被其他程序占用，已暂停写入"
            return res
        except OSError as e:
            res["error"] = "写入 ModsConfig.xml 失败：{}".format(e)
            return res
        # 写入后重新读取验证
        final_chk = parse_config_strict(path)
        if (not final_chk.get("ok")
                or _unique(final_chk.get("active")) != list(new_order)
                or final_chk.get("duplicates")):
            res["error"] = "写入后校验失败：{}".format(final_chk.get("error") or "启用列表不一致")
            # 回滚
            try:
                rb_tmp = path + ".mcon_rollback.tmp"
                shutil.copy2(backup, rb_tmp)
                os.replace(rb_tmp, path)
                rb_chk = parse_config_strict(path)
                if rb_chk.get("ok") and _unique(rb_chk.get("active")) == _unique(info.get("active")):
                    res["error"] += "；已恢复修改前备份"
                    _remove_quiet(jpath)
                else:
                    res["error"] += "；恢复备份后校验仍不一致"
            except Exception as re:
                res["error"] += "；恢复备份失败：{}".format(re)
            return res
        res["ok"] = True
        res["changed"] = True
        res["order"] = list(new_order)
        res["new_sha"] = new_sha
        logf("[mod-config] ModsConfig.xml 已更新（备份：{}）".format(backup))
        return res
    except MA.TaskCancelled:
        raise
    except ConfigError as e:
        res["error"] = str(e)
        return res
    except Exception as e:
        res["error"] = "自动配置 ModsConfig.xml 失败：{}".format(e)
        # 尽力回滚
        if committed and backup and os.path.isfile(backup):
            try:
                rb_tmp = path + ".mcon_rollback.tmp"
                shutil.copy2(backup, rb_tmp)
                os.replace(rb_tmp, path)
                res["error"] += "；已恢复备份"
                _remove_quiet(jpath)
            except Exception:
                pass
        return res
    finally:
        _remove_quiet(tmp)
        if not committed:
            # 未提交：清理任务记录；备份保留供人工排查
            _remove_quiet(jpath)
        elif res.get("ok"):
            _remove_quiet(jpath)


# ================================================================== 元数据 / 顺序 / 依赖校验

def _merge_meta(dst, src):
    if not src:
        return dst
    for k in ("name", "ver", "supported", "deps", "loadAfter", "loadBefore",
              "forceLoadAfter", "forceLoadBefore", "incompatibleWith"):
        if not dst.get(k) and src.get(k):
            dst[k] = list(src.get(k)) if isinstance(src.get(k), list) else src.get(k)
    for k in ("valid", "missingDir", "missingAbout", "fileCount", "path",
              "src", "folder", "workshopId", "contentHash", "enabled",
              "scanError", "files"):
        if k in src and k not in dst:
            dst[k] = src[k]
    return dst


def collect_meta(man):
    """合并 mods 与 installedMods 的元数据（同 PackageId 多副本时确定性选出主记录）。"""
    out = {}
    by_mods = _pkg_dir_records(man or {}, only_mods=True)
    for pkg, recs in by_mods.items():
        best = select_package_record(recs)
        if best is None:
            continue
        d = out.setdefault(pkg, {"pkg": pkg})
        _merge_meta(d, best)
        if _rec_ok(best):
            d["present"] = True
    for x in (man or {}).get("installedMods") or []:
        pkg = _lower(x.get("pkg"))
        if not pkg or not x.get("valid", True):
            continue
        d = out.setdefault(pkg, {"pkg": pkg})
        # installedMods 元数据作为补充，不能覆盖活动记录的哈希/文件信息
        for k in ("name", "ver", "supported", "deps", "loadAfter", "loadBefore",
                  "forceLoadAfter", "forceLoadBefore", "incompatibleWith",
                  "src", "folder", "workshopId", "path"):
            if not d.get(k) and x.get(k):
                d[k] = list(x[k]) if isinstance(x[k], list) else x[k]
        d.setdefault("valid", True)
        d["enabled"] = bool(x.get("enabled"))
        if _rec_ok(x):
            d.setdefault("present", True)
    return out


def _rec_ok(rec):
    if not rec:
        return False
    if rec.get("missingDir") or rec.get("missingAbout") or rec.get("scanError"):
        return False
    if rec.get("valid") is False:
        return False
    if "fileCount" in rec and rec.get("fileCount") is not None:
        if int(rec.get("fileCount") or 0) <= 0:
            return False
    for f in rec.get("files") or []:
        if (f.get("sha") or "") == "ERR" or (f.get("h") or "") == "ERR":
            return False
    return True


def _rec_rank(rec):
    """同 PackageId 多副本的确定性优先级：有效 > workshop > mods > data > 目录名。"""
    order = {"workshop": 0, "mods": 1, "data": 2}
    return (0 if _rec_ok(rec) else 1,
            order.get(rec.get("src"), 9),
            str(rec.get("folder") or ""),
            str(rec.get("key") or ""),
            str(rec.get("path") or "").lower())


def select_package_record(records, want_hash=""):
    """在多个同 PackageId 副本里选主记录；提供 want_hash 时优先与目标内容一致的副本。"""
    recs = [r for r in (records or []) if isinstance(r, dict)]
    if not recs:
        return None
    pool = [r for r in recs if _rec_ok(r)] or recs
    if want_hash:
        matched = [r for r in pool if (r.get("contentHash") or "") == want_hash]
        if matched:
            pool = matched
    return sorted(pool, key=_rec_rank)[0]


def _pkg_dir_records(man, only_mods=False):
    """按 PackageId 聚合全部物理副本（mods + installedMods，按目录去重，不合并内容）。"""
    out = {}
    seen = set()
    sources = [(man.get("mods") or {}).values()]
    if not only_mods:
        sources.append(man.get("installedMods") or [])
    for seq in sources:
        for m in seq:
            if not isinstance(m, dict):
                continue
            pkg = _lower(m.get("pkg"))
            path = str(m.get("path") or "").strip()
            if not pkg:
                continue
            if path:
                pk = os.path.normcase(os.path.normpath(os.path.abspath(path)))
            else:
                pk = "key:" + str(m.get("key") or id(m))
            key = (pkg, pk)
            if key in seen:
                continue
            seen.add(key)
            out.setdefault(pkg, []).append(m)
    return out


def _mod_roots_for_manifest(man):
    paths = (man or {}).get("paths") or {}
    roots = []

    def _add(p):
        if not p:
            return
        try:
            roots.append(os.path.normcase(os.path.normpath(os.path.abspath(p))))
        except Exception:
            pass

    _add(paths.get("workshop"))
    for x in paths.get("workshop_extra") or []:
        _add(x)
    _add(paths.get("mods"))
    for x in paths.get("mods_extra") or []:
        _add(x)
    gd = paths.get("game_dir")
    if gd:
        _add(os.path.join(gd, "Mods"))
    return roots


def _safe_removable_mod_dir(path, roots):
    """只允许移出明确位于 Mod 扫描根目录下、且带 About.xml 的 Mod 子目录。"""
    if not path:
        return False
    try:
        ap = os.path.normpath(os.path.abspath(path))
    except Exception:
        return False
    if not os.path.isdir(ap):
        return False
    low = os.path.normcase(ap)
    inside = False
    for r in roots:
        if low != r and low.startswith(r.rstrip("\\/") + os.sep):
            inside = True
            break
    if not inside:
        return False
    return (os.path.isfile(os.path.join(ap, "About", "About.xml"))
            or os.path.isfile(os.path.join(ap, "About.xml")))


def _fs_long_path(path):
    """Windows 下为超长路径补 \\\\?\\ 前缀，绕过 260 字符 MAX_PATH 限制。"""
    if os.name != "nt" or not path:
        return path
    try:
        p = os.path.abspath(str(path))
    except Exception:
        p = str(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p.replace("/", "\\")


def _brief_fs_error(exc):
    """把 copytree/rmtree 的大量文件错误压成简短可读提示。"""
    try:
        if isinstance(exc, shutil.Error):
            items = exc.args[0] if exc.args else []
            if isinstance(items, list) and items:
                first = items[0]
                why = str(first[2]) if isinstance(first, (list, tuple)) and len(first) >= 3 else str(exc)
                if len(items) > 1:
                    why += "（另有 {} 个文件失败）".format(len(items) - 1)
                return why[:240]
    except Exception:
        pass
    return str(exc)[:240]


def _auto_resolve_duplicate_copies(local_man, target_meta, target_base, skip_pkgs,
                                   op_dest_by_pkg, backup_dir, cancel=None):
    """自动处理同 PackageId 多副本：只保留与目标环境一致的一份，其余完整备份后移出扫描目录。

    返回 (resolved, errors)。resolved 记录已自动处理的 Mod 与备份位置；errors 记录无法安全处理的具体原因。
    """
    resolved = []
    errors = []
    by_pkg = _pkg_dir_records(local_man or {})
    roots = _mod_roots_for_manifest(local_man or {})
    for raw_pkg in target_base or []:
        _check_cancel(cancel)
        p = _lower(raw_pkg)
        if not p or p in skip_pkgs or MA.is_official_dlc(p):
            continue
        recs = by_pkg.get(p) or []
        dir_recs = []
        seen = set()
        for r in recs:
            rp = str(r.get("path") or "").strip()
            if not rp or not os.path.isdir(rp):
                continue
            rk = os.path.normcase(os.path.normpath(os.path.abspath(rp)))
            if rk in seen:
                continue
            seen.add(rk)
            dir_recs.append((rk, r))
        dest = str(op_dest_by_pkg.get(p) or "").strip()
        dest_key = os.path.normcase(os.path.normpath(os.path.abspath(dest))) if dest else ""
        if dest_key and os.path.isdir(dest_key) and dest_key not in seen:
            seen.add(dest_key)
            dir_recs.append((dest_key, None))
        if len(dir_recs) <= 1:
            continue
        keeper_key = ""
        why = ""
        if dest_key and os.path.isdir(dest_key):
            keeper_key = dest_key
            why = "保留本次同步写入的目标副本"
        else:
            want_hash = str((target_meta.get(p) or {}).get("contentHash") or "")
            valid = [r for _, r in dir_recs if r is not None and _rec_ok(r)]
            if want_hash:
                matched = [r for r in valid if (r.get("contentHash") or "") == want_hash]
            else:
                matched = valid
            if not matched:
                # 没有与目标内容一致的本地副本：交给传输替换或后续校验明确报告，不能盲目删除
                continue
            keeper = select_package_record(matched, want_hash)
            keeper_key = os.path.normcase(os.path.normpath(
                os.path.abspath(str(keeper.get("path") or ""))))
            why = "保留与目标环境内容一致的副本"
        extras = [(k, r) for k, r in dir_recs if k != keeper_key]
        if not extras:
            continue
        unsafe = []
        for k, r in extras:
            ep = str((r or {}).get("path") or k)
            if not _safe_removable_mod_dir(ep, roots):
                unsafe.append(ep)
        if unsafe:
            errors.append({
                "pkg": p,
                "reason": "重复 PackageId 自动处理失败：多余副本不在可安全整理的 Mod 目录中（{}）".format(
                    "、".join(unsafe[:2])),
            })
            continue
        safe_pkg = re.sub(r"[^A-Za-z0-9_.-]", "_", p)[:80] or "mod"
        removed = []
        backups = []
        failed_reason = ""
        for k, r in extras:
            _check_cancel(cancel)
            ep = str((r or {}).get("path") or k)
            folder = os.path.basename(ep.rstrip("\\/")) or "mod"
            bdest = os.path.join(backup_dir, safe_pkg, folder)
            n = 1
            while os.path.exists(_fs_long_path(bdest)):
                bdest = os.path.join(backup_dir, safe_pkg, "{}_{}".format(folder, n))
                n += 1
            copied = False
            try:
                os.makedirs(_fs_long_path(os.path.dirname(bdest)), exist_ok=True)
                shutil.copytree(_fs_long_path(ep), _fs_long_path(bdest))
                copied = True
                backups.append(bdest)
                shutil.rmtree(_fs_long_path(ep))
                removed.append(ep)
            except Exception as e:
                if not copied:
                    try:
                        shutil.rmtree(_fs_long_path(bdest), ignore_errors=True)
                    except Exception:
                        pass
                failed_reason = "重复 PackageId 自动处理失败：移出多余副本 {} 失败（{}）".format(
                    ep, _brief_fs_error(e))
                break
        if failed_reason:
            errors.append({"pkg": p, "reason": failed_reason})
        else:
            resolved.append({
                "pkg": p,
                "name": str((target_meta.get(p) or {}).get("name") or p),
                "kept": keeper_key,
                "removed": removed,
                "backup": backups,
                "reason": why + "，多余副本已完整备份并移出 Mod 扫描目录",
            })
    return resolved, errors


def _deps_of(rec):
    out = []
    for d in (rec or {}).get("deps") or []:
        if isinstance(d, dict):
            p = _lower(d.get("pkg"))
            if p:
                out.append({"pkg": p, "name": d.get("name") or p,
                            "ver": d.get("ver") or "",
                            "minVer": d.get("minVer") or ""})
        elif isinstance(d, str) and d.strip():
            out.append({"pkg": _lower(d), "name": _lower(d), "ver": "", "minVer": ""})
    return out


def _constraints_for(order, records):
    nodes = _unique(order)
    node_set = set(nodes)
    deps = {}
    edges = {p: set() for p in nodes}        # dependency/target edges: a -> b means a before b
    edge_reasons = {}
    for pkg in nodes:
        rec = records.get(pkg) or {}
        dep_list = []
        for d in _deps_of(rec):
            dp = d["pkg"]
            dep_list.append(dp)
            if dp == pkg:
                edges.setdefault(pkg, set()).add(pkg)
                edge_reasons.setdefault((pkg, pkg), "依赖自身")
            elif dp in node_set:
                edges.setdefault(dp, set()).add(pkg)
                edge_reasons.setdefault((dp, pkg), "依赖")
        deps[pkg] = dep_list
        for key in ("loadAfter", "forceLoadAfter"):
            for x in rec.get(key) or []:
                xp = _lower(x)
                if xp == pkg:
                    edges.setdefault(pkg, set()).add(pkg)
                    edge_reasons.setdefault((pkg, pkg), "loadAfter 自身")
                elif xp in node_set:
                    edges.setdefault(xp, set()).add(pkg)
                    edge_reasons.setdefault((xp, pkg), "loadAfter")
        for key in ("loadBefore", "forceLoadBefore"):
            for x in rec.get(key) or []:
                xp = _lower(x)
                if xp == pkg:
                    edges.setdefault(pkg, set()).add(pkg)
                    edge_reasons.setdefault((pkg, pkg), "loadBefore 自身")
                elif xp in node_set:
                    edges.setdefault(pkg, set()).add(xp)
                    edge_reasons.setdefault((pkg, xp), "loadBefore")
    return nodes, deps, edges, edge_reasons


def _find_cycle_groups(nodes, edges):
    """Tarjan 强连通分量，返回真正的循环组（含自环）。"""
    idx = [0]
    stack = []
    on_stack = set()
    indices = {}
    low = {}
    groups = []

    def strong(v):
        indices[v] = low[v] = idx[0]
        idx[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges.get(v) or ()):
            if w not in indices:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or (len(comp) == 1 and v in (edges.get(v) or ())):
                groups.append(sorted(comp))

    for n in nodes:
        if n not in indices:
            strong(n)
    return groups


def resolve_order(base_order, records):
    """以目标方顺序为基准做稳定拓扑排序：Core/官方 DLC 优先、依赖/加载声明不破坏。"""
    base = _unique(base_order)
    if not base:
        return {"order": [], "cycles": [], "cycle_paths": [], "repaired": False,
                "changes": [], "base": []}
    nodes, deps, edges, edge_reasons = _constraints_for(base, records)
    pos = {p: i for i, p in enumerate(nodes)}
    indeg = {p: 0 for p in nodes}
    children = {p: [] for p in nodes}
    for a, bs in edges.items():
        for b in sorted(bs):
            if a in indeg and b in indeg:
                children[a].append(b)
                indeg[b] += 1
    heap = []
    for p in nodes:
        if indeg[p] == 0:
            heapq.heappush(heap, (_official_rank(p), pos[p], p))
    order = []
    while heap:
        _, _, p = heapq.heappop(heap)
        order.append(p)
        for ch in children[p]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                heapq.heappush(heap, (_official_rank(ch), pos[ch], ch))
    if len(order) < len(nodes):
        remaining = [p for p in nodes if p not in set(order)]
        groups = _find_cycle_groups(remaining, edges)
        if not groups:
            groups = [ [p] for p in remaining ]
        cycle_paths = [" → ".join(g + [g[0]] if len(g) > 1 else g + [g[0]]) for g in groups]
        return {"order": order, "cycles": groups, "cycle_paths": cycle_paths,
                "repaired": order != base, "changes": [], "base": base}
    repaired = order != base
    changes = []
    if repaired:
        for i, p in enumerate(order):
            if i < len(base) and base[i] != p:
                changes.append({"old": base[i], "new": p})
                if len(changes) >= 8:
                    break
    return {"order": order, "cycles": [], "cycle_paths": [],
            "repaired": repaired, "changes": changes, "base": base}


def verify_preinstalled(plan, side, local_man, cancel=None):
    """校验「已安装但未启用」的目标 Mod：必须与目标清单 SHA-256 一致才可自动启用。"""
    out = {}
    local_disabled = {}
    for x in local_man.get("installedMods") or []:
        pkg = _lower(x.get("pkg"))
        if not pkg or not x.get("valid", True):
            continue
        if x.get("enabled"):
            continue
        local_disabled.setdefault(pkg, []).append(x)
    for item in plan.get("preinstalled") or []:
        if item.get("to") != side:
            continue
        pkg = _lower(item.get("pkg"))
        if not pkg:
            continue
        _check_cancel(cancel)
        cands = local_disabled.get(pkg) or []
        if len(cands) != 1:
            out[pkg] = {"ok": False, "path": "",
                        "reason": "已安装的未启用 Mod 目录数量异常（{} 个），无法确定要启用的副本".format(len(cands))}
            continue
        path = cands[0].get("path") or ""
        want = item.get("target_hash") or ""
        if not path or not os.path.isdir(path):
            out[pkg] = {"ok": False, "path": path, "reason": "已安装但未启用的 Mod 目录不存在"}
            continue
        if len(want) != 64:
            out[pkg] = {"ok": False, "path": path,
                        "reason": "目标清单缺少 SHA-256，无法校验已安装的未启用 Mod"}
            continue
        try:
            got = _content_hash_dir(path, cancel=cancel)
        except MA.TaskCancelled:
            raise
        except Exception as e:
            out[pkg] = {"ok": False, "path": path, "reason": "校验已安装 Mod 失败：{}".format(e)}
            continue
        if got != want:
            out[pkg] = {"ok": False, "path": path,
                        "reason": "已安装但未启用的 Mod 文件与目标不一致（SHA-256 校验失败）"}
        else:
            out[pkg] = {"ok": True, "path": path, "reason": ""}
    return out


# ================================================================== 自动配置主流程

def _display_name(pkg, *metas):
    for meta in metas:
        rec = (meta or {}).get(pkg) or {}
        nm = (rec.get("name") or "").strip()
        if nm:
            try:
                return MA.clean_display_name(nm) or nm
            except Exception:
                return nm
    return pkg


def auto_configure(plan, side, local_man, peer_man, ops_results, ctx,
                   cancel=None, emit=None, log=None,
                   preinstalled_results=None, received_verify=None,
                   game_running=None):
    """执行 V4.6 自动配置：校验 → 生成目标配置 → 备份 → 临时写入 → 复核/回滚。"""
    logf = log or (lambda s: None)

    def _emit(stage, text):
        if emit is not None:
            try:
                emit({"type": "stage", "stage": stage, "text": text})
            except Exception:
                pass
        logf("[mod-config] {}".format(text))

    _prog_last = [0.0]

    def _progress(stage, done, total, text, force=False):
        """细粒度真实进度：仅转发已完成/总数与当前步骤，不伪造百分比。"""
        if emit is None:
            return
        total = max(1, int(total or 0))
        now = time.time()
        if not force and done < total and (now - _prog_last[0]) < 0.12:
            return
        _prog_last[0] = now
        try:
            emit({"type": "config_progress", "stage": stage,
                  "done": int(done), "total": int(total), "text": text})
        except Exception:
            pass

    ctx = ctx or {}
    paths = ctx.get("paths") or {}
    config_path = paths.get("modsconfig") or ""
    runtime_root = ctx.get("runtime_root") or ""
    backup_root = ctx.get("backup_root") or os.path.join(runtime_root or ".", "mod_sync_backups")
    backup_ts = ctx.get("backup_ts") or ""
    target_side = plan.get("target") or ""
    target_set_initial = _unique((plan.get("order") or {}).get("target") or [])
    if target_side:
        target_man = local_man if target_side == side else peer_man
    else:
        target_man = None
    local_meta = collect_meta(local_man)
    peer_meta = collect_meta(peer_man)
    if target_side:
        target_meta = collect_meta(target_man)
        target_base = _unique(target_man.get("activeOrder") or []) or list(target_set_initial)
    else:
        target_meta = dict(local_meta)
        for k, v in peer_meta.items():
            if k in target_meta:
                _merge_meta(target_meta[k], v)
            else:
                target_meta[k] = dict(v)
        target_base = target_set_initial
    if not target_base:
        target_base = list(target_set_initial)
    # 目标启用列表里本机未安装的官方 DLC 直接过滤掉（仅信息提示，不判失败、不阻断），
    # 避免后续任何校验/待处理统计把官方 DLC 当作 Mod。
    _local_dlc_early = set(
        _lower(d.get("pkg")) for d in
        (((local_man or {}).get("game") or {}).get("dlcs") or []) if d.get("pkg"))
    _pre_dropped_dlcs = []
    _kept_tb = []
    for _p in target_base:
        _pk = _lower(_p)
        if MA.is_official_dlc(_pk) and _pk not in _local_dlc_early:
            if _pk not in _pre_dropped_dlcs:
                _pre_dropped_dlcs.append(_pk)
            continue
        _kept_tb.append(_pk)
    target_base = _kept_tb

    # 同步计划中会安装/替换的 Mod，最终环境内容来自提供方。
    # 用提供方的有效元数据更新 target_meta，避免目标方原始目录缺失/损坏时
    # 配置阶段仍拿着旧的损坏记录而误判失败（文件是否真的到位由 present/最终重扫校验）。
    for op in plan.get("ops") or []:
        pkg = _lower(op.get("pkg"))
        if not pkg:
            continue
        provider_man = local_man if op.get("from") == side else peer_man
        prow = (provider_man.get("mods") or {}).get(op.get("provider_key") or "")
        if not prow:
            want_hash = op.get("provider_hash") or ""
            for cand in (provider_man.get("mods") or {}).values():
                if _lower(cand.get("pkg")) == pkg and (
                        not want_hash or (cand.get("contentHash") or "") == want_hash) \
                        and _rec_ok(cand):
                    prow = cand
                    break
        if not prow or not _rec_ok(prow):
            continue
        d = target_meta.setdefault(pkg, {"pkg": pkg})
        for k in ("name", "ver", "supported", "deps", "loadAfter", "loadBefore",
                  "forceLoadAfter", "forceLoadBefore", "incompatibleWith",
                  "valid", "fileCount", "contentHash", "files", "bytes"):
            if k in prow:
                d[k] = list(prow[k]) if isinstance(prow[k], list) else prow[k]
        d["missingDir"] = False
        d["missingAbout"] = False
        d["scanError"] = ""
        d["valid"] = True
        d["enabled"] = True

    res = {
        "ok": False, "status": "failed", "attempted": True,
        "target_side": target_side, "side": side,
        "config_path": config_path, "config_changed": False,
        "config_written": False, "config_backup": "", "backup_dir": "",
        "config_error": "", "config_ok": False,
        "old_order": [], "order": [], "target_order": list(target_base),
        "resolved_target_order": [], "removed_from_active": [],
        "extra_disabled": [], "order_repaired": False, "order_changes": [],
        "installed_count": 0, "auto_enabled_count": 0,
        "newly_enabled_count": 0, "order_adjusted_count": 0,
        "failed_count": 0, "unprocessed_count": 0, "pending_count": 0,
        "failed_items": [], "pending_items": [], "skipped_items": [],
        "compat_warnings": [], "notes": [], "validation": {}, "recovered": None,
        "auto_resolved": [],
    }
    failed = {}
    pending = []
    dlc_names = {}

    def _name(pkg):
        pk = _lower(pkg)
        return _display_name(pkg, target_meta, local_meta, peer_meta) \
            if not dlc_names.get(pk) else dlc_names.get(pk)

    def add_fail(pkg, reason, retryable=True, kind="", name=None):
        p = _lower(pkg)
        # 同一个 Mod 只记录一次失败原因，避免重复统计
        if p:
            for k in failed:
                if k[0] == p:
                    return
            key = (p, "", "")
        else:
            key = ("", str(kind), str(reason))
            if key in failed:
                return
        failed[key] = {"pkg": p, "name": name or (_name(p) if p else "—"),
                       "reason": str(reason), "error": str(reason),
                       "retryable": bool(retryable), "kind": kind or "config"}

    def add_pending(pkg, reason, name=None):
        p = _lower(pkg)
        if any(_lower(x.get("pkg")) == p and x.get("reason") == reason for x in pending):
            return
        pending.append({"pkg": p, "name": name or (_name(p) if p else "—"),
                        "reason": str(reason)})

    # 先处理上次异常退出的遗留任务
    try:
        rec = recover_interrupted_config(paths, runtime_root, log=logf)
        res["recovered"] = rec
        if rec.get("recovered"):
            res["notes"].append("检测到上次未完成的配置任务，已从备份恢复 ModsConfig.xml")
    except Exception as e:
        res["notes"].append("检查未完成配置任务失败：{}".format(e))

    _check_cancel(cancel)
    _emit("apply_enable", "正在检查依赖并生成启用列表…")

    # 读取原配置（配置不存在/损坏 → 不修改任何文件）
    cfg_info = parse_config_strict(config_path)
    if not cfg_info.get("ok"):
        res["config_error"] = cfg_info.get("error") or "ModsConfig.xml 无法读取"
        add_fail("", "ModsConfig.xml：{}".format(res["config_error"]),
                 retryable=True, kind="config", name="ModsConfig.xml")
        for p in target_base:
            add_pending(p, "未执行：ModsConfig.xml 不可用")
        res.update(old_order=list(cfg_info.get("active") or []))
        return _finalize_auto(res, failed, pending, target_base, plan,
                              config_ok=False, logf=logf)

    res["old_order"] = list(cfg_info.get("active") or [])
    res["backup_dir"] = os.path.join(backup_root, backup_ts) if backup_root else ""

    # 全局兼容性：游戏版本 / 官方 DLC（DLC 差异仅作为信息提示，不判异常、不阻断）
    ga = (target_man.get("game") if target_man else None) or (local_man.get("game") or {})
    gb = local_man.get("game") or {}
    global_abort = False
    tv, lv = (ga.get("version") or ""), (gb.get("version") or "")
    if tv and lv and tv != lv:
        add_fail("", "游戏版本不匹配（目标 {} / 本机 {}），无法自动配置 Mod 环境".format(tv, lv),
                 retryable=False, kind="game", name="游戏版本")
        global_abort = True
    dl_t = set(_lower(d.get("pkg")) for d in (ga.get("dlcs") or []) if d.get("pkg"))
    dl_l = set(_lower(d.get("pkg")) for d in (gb.get("dlcs") or []) if d.get("pkg"))
    kn_t = set(_lower(x) for x in
               ((target_man or {}).get("knownExpansions") or []) if x)
    kn_l = set(_lower(x) for x in (local_man.get("knownExpansions") or []) if x)
    for _g in (ga, gb):
        for _d in (_g.get("dlcs") or []):
            _p = _lower(_d.get("pkg"))
            if _p:
                dlc_names[_p] = MA.clean_display_name(_d.get("name")) or _d.get("name") or _p
    # 官方 DLC 由各侧自行购买/安装，不进入 Mod 传输、安装、删除或覆盖；
    # 目标启用列表里本机未安装的 DLC 直接跳过（仅记录信息），
    # 本机已启用的 DLC 即使不在目标列表里也保留启用状态。
    old_active_for_dlc = list(cfg_info.get("active") or [])
    kept_target_base = [p for p in target_base]
    dlc_info = {
        "target_dlcs": sorted(dl_t), "local_dlcs": sorted(dl_l),
        "target_only": sorted(dl_t - dl_l), "local_only": sorted(dl_l - dl_t),
        "missing_on_local": list(_pre_dropped_dlcs), "kept_local_only": [],
        "enabled_diff": bool(kn_t != kn_l),
        "note": MA.DLC_INFO_NOTE if (dl_t != dl_l or kn_t != kn_l) else "",
    }
    for p in old_active_for_dlc:
        pk = _lower(p)
        if MA.is_official_dlc(pk) and pk in dl_l and pk not in kept_target_base:
            kept_target_base.append(pk)
            dlc_info["kept_local_only"].append(pk)
    target_base = kept_target_base
    res["target_order"] = list(target_base)
    res["dlc_info"] = dlc_info
    dlc_mismatch = bool(dlc_info["note"])
    if dlc_mismatch:
        res["notes"].append(
            "官方 DLC 不一致（仅信息提示，不影响 Mod 对齐，不参与传输/安装）：目标缺少 {}；本机缺少 {}".format(
                "、".join(dlc_names.get(p, p) for p in dlc_info["target_only"]) or "无",
                "、".join(dlc_names.get(p, p) for p in dlc_info["local_only"]) or "无"))
        logf("[mod-config] 官方 DLC 提示（不阻断、不计失败）：{}".format(dlc_info["note"]))
    if not tv or not lv:
        res["notes"].append("未检测到游戏版本信息，已跳过 Mod 支持版本兼容性检查")
    # 目标启用列表中的重复 PackageId
    target_dup = set()
    for p in cfg_info.get("duplicates") or []:
        target_dup.add(p)
    for d in plan.get("duplicates") or []:
        if d.get("pkg"):
            target_dup.add(_lower(d["pkg"]))
    if target_side and target_man is not None:
        for g in ((target_man.get("scanReport") or {}).get("duplicates") or []):
            if g.get("pkg"):
                target_dup.add(_lower(g["pkg"]))

    # 本机扫描/安装层面的重复
    local_dup = set()
    for g in ((local_man.get("scanReport") or {}).get("duplicates") or []):
        if g.get("pkg"):
            local_dup.add(_lower(g["pkg"]))
    by_installed = {}
    for x in local_man.get("installedMods") or []:
        if x.get("valid", True) and x.get("pkg"):
            by_installed.setdefault(_lower(x["pkg"]), []).append(x)
    for p, xs in by_installed.items():
        if len(xs) > 1:
            local_dup.add(p)
    mods_by_pkg = {}
    for m in (local_man.get("mods") or {}).values():
        if m.get("pkg"):
            mods_by_pkg.setdefault(_lower(m["pkg"]), []).append(m)
    for p, xs in mods_by_pkg.items():
        if len(xs) > 1:
            local_dup.add(p)
    dup_targets = [p for p in target_base if p in target_dup or p in local_dup]
    if dup_targets:
        logf("[mod-config] 检测到 {} 个目标 Mod 存在同 PackageId 多副本，将在校验与同步阶段自动选择正确副本并整理多余副本：{}".format(
            len(dup_targets), "、".join(dup_targets)))
    if global_abort:
        for p in target_base:
            add_pending(p, "未执行：双方实际游戏版本不一致（与 Mod 标注的支持版本无关）")
        return _finalize_auto(res, failed, pending, target_base, plan,
                              config_ok=False, logf=logf)

    def _pkg_failed(pkg):
        p = _lower(pkg)
        return bool(p) and any(k[0] == p for k in failed)

    # 计划中已明确的未解决冲突 / 循环 / 官方内容问题：不写入可能破坏原配置的变更；
    # 重复 PackageId 改为自动整理副本并给出中性提示，不再阻断或计为失败；
    # 官方 DLC 差异已转为信息项，不在这里阻断或计为失败。
    abort_kinds = ("conflict", "cycle", "official")
    abort_block = [u for u in (plan.get("unresolved") or [])
                   if (u.get("kind") in abort_kinds) and not _pkg_failed(u.get("pkg"))
                   and not MA.is_official_dlc(u.get("pkg"))
                   and not (u.get("kind") == "dlc")]
    if plan.get("conflicts") and not any(u.get("kind") == "conflict" for u in abort_block):
        for c in plan["conflicts"]:
            if not _pkg_failed(c.get("pkg")):
                abort_block.append(c)
                break
    if abort_block:
        for u in abort_block:
            kind = u.get("kind") or "conflict"
            add_fail(_lower(u.get("pkg")), u.get("reason") or "存在未处理的冲突/循环问题，已暂停自动配置",
                     retryable=(kind == "conflict"), kind=kind, name=u.get("name"))
        for p in target_base:
            if not _pkg_failed(p):
                add_pending(p, "未执行：存在未处理的冲突或循环问题")
        return _finalize_auto(res, failed, pending, target_base, plan,
                              config_ok=False, logf=logf)

    # 文件传输结果 / 接收后复核 / 已安装未启用校验
    op_ok_present = set()
    op_fail = set()
    op_dest_by_pkg = {}
    for op, ores in zip(plan.get("ops") or [], ops_results or []):
        if op.get("to") != side:
            continue
        pkg = _lower(op.get("pkg"))
        if not pkg:
            continue
        if ores.get("ok"):
            rv = (received_verify or {}).get(pkg)
            if rv is not None and not rv.get("ok", True):
                add_fail(pkg, rv.get("reason") or "接收后 SHA-256 文件校验失败",
                         retryable=True, kind="sha")
                op_fail.add(pkg)
            else:
                op_ok_present.add(pkg)
                if ores.get("dest"):
                    op_dest_by_pkg[pkg] = ores.get("dest")
        else:
            add_fail(pkg, "文件传输失败：{}".format(ores.get("error") or "未知错误"),
                     retryable=True, kind="transfer")
            op_fail.add(pkg)
    if preinstalled_results is None:
        try:
            preinstalled_results = verify_preinstalled(plan, side, local_man, cancel=cancel)
        except MA.TaskCancelled:
            raise
        except Exception:
            preinstalled_results = {}
    pre_ok = set()
    for pkg, pr in (preinstalled_results or {}).items():
        p = _lower(pkg)
        if pr.get("ok"):
            pre_ok.add(p)
        else:
            add_fail(p, pr.get("reason") or "已安装但未启用的 Mod 校验失败",
                     retryable=True, kind="preinstalled")

    # 对齐模式：自动处理同 PackageId 多副本（如工坊 + 游戏目录各一份、旧版本残留等）。
    # 保留与目标环境内容一致的副本，其余完整备份后移出扫描目录，避免 RimWorld 加载到错误副本；
    # 该处理只调整重复副本，不删除任何未备份的 Mod 文件，也不影响额外 Mod。
    _dedup_skip = set(op_fail) | {k[0] for k in failed if k[0]}
    _dedup_backup = os.path.join(backup_root, backup_ts or time.strftime("%Y%m%d_%H%M%S"),
                                  "mods_dedup")
    resolved_dups, dup_errors = _auto_resolve_duplicate_copies(
        local_man, target_meta, target_base, _dedup_skip, op_dest_by_pkg,
        _dedup_backup, cancel=cancel)
    for e in dup_errors:
        add_fail(e.get("pkg"), e.get("reason") or "重复 PackageId 自动处理失败",
                 retryable=False, kind="duplicate")
    for item in resolved_dups:
        res["auto_resolved"].append(item)
        res["notes"].append(
            "已自动处理重复 PackageId：{}（{}；多余副本 {} 个已备份到 {}）".format(
                item.get("name") or item.get("pkg"), item.get("reason") or "",
                len(item.get("removed") or []),
                os.path.dirname((item.get("backup") or [""])[0]) if item.get("backup") else ""))
        logf("[mod-config] 自动处理重复 PackageId：{} 保留 {}，已备份并移出多余副本 {} 个".format(
            item.get("name") or item.get("pkg"), item.get("kept") or "",
            len(item.get("removed") or [])))

    # 本机同步后可用的 Mod 集合（活动有效记录 + 已安装未启用有效记录 + 成功接收）
    present = set()
    for p, meta in local_meta.items():
        if _rec_ok(meta) and p not in op_fail:
            present.add(p)
    present |= op_ok_present
    present |= pre_ok
    present -= op_fail
    # 本机已安装的官方 DLC 不属于 Mod 文件传输/校验范围，直接视为可用
    present |= set(dl_l)
    if lv and any(_lower(x) == OFFICIAL_PREFIX for x in (cfg_info.get("active") or [])):
        present.add(OFFICIAL_PREFIX)

    # 目标启用列表中的每一项做基础校验
    target_base = _unique(target_base)
    _tb_total = max(1, len(target_base))
    for _bi, pkg in enumerate(target_base, 1):
        _progress("apply_enable", _bi - 1, _tb_total,
                  "正在检查目标 Mod（{} / {}）：{}".format(
                      _bi, _tb_total, _name(pkg)))
        if MA.is_official_dlc(pkg):
            # 官方 DLC 已按本机实际安装情况保留/过滤，不参与 Mod 完整性校验
            continue
        if not valid_package_id(pkg):
            add_fail(pkg, "PackageId 无效（{}）".format(pkg), retryable=False, kind="pkgid")
            continue
        rec_t = target_meta.get(pkg)
        if not _rec_ok(rec_t):
            add_fail(pkg, "目标环境中的 Mod 缺失或目录损坏，无法生成启用配置",
                     retryable=False, kind="missing")
            continue
        if pkg in op_fail:
            continue
        if pkg not in present:
            add_fail(pkg, "Mod 未成功安装或未通过 SHA-256 完整性校验，不允许启用",
                     retryable=True, kind="not_present")
            continue
        # 游戏版本支持：About.xml 的 supportedVersions 只是作者标注，不阻断同步，
        # Mod 标注版本不等于实际兼容性（例如 1.7 环境使用标注 1.6 的 Mod）。
        sup = rec_t.get("supported") or []
        gver = tv or lv
        if gver and sup and not version_supported(gver, sup):
            warn = "{} 标注支持 {} / 当前游戏 {}（仅兼容性提示，不阻断同步）".format(
                _name(pkg), ", ".join(sup) or "未知", gver)
            if warn not in res["compat_warnings"]:
                res["compat_warnings"].append(warn)
            logf("[mod-config] 兼容性提示（不阻断）：{}".format(warn))
        # 不兼容声明
        inc = set(_lower(x) for x in (rec_t.get("incompatibleWith") or []) if x)
        conflict_with = [x for x in target_base
                         if x != pkg and x in inc and x not in failed]
        if conflict_with:
            add_fail(pkg, "与已启用 Mod 不兼容：{}".format("、".join(conflict_with)),
                     retryable=False, kind="incompatible")
            continue
    _progress("apply_enable", _tb_total, _tb_total,
              "目标 Mod 基础校验完成，正在检查依赖与启用条件…", force=True)
    # 计划中已明确无法自动处理的冲突/缺失项
    for u in plan.get("unresolved") or []:
        kind = u.get("kind") or ""
        pkg = _lower(u.get("pkg"))
        if kind in ("game", "dlc", "cycle", "duplicate", "conflict", "official"):
            continue
        if kind == "dependency" and not pkg:
            for d in plan.get("deps_missing") or []:
                add_fail(_lower(d.get("pkg")),
                         d.get("reason") or "依赖缺失，无法自动处理",
                         retryable=False, kind="dependency", name=d.get("name"))
            continue
        if kind == "dependency":
            reason = u.get("reason") or "依赖缺失，无法自动处理"
            # 如果依赖已由本次同步成功补齐则不再阻断
            dm = None
            for d in plan.get("deps_missing") or []:
                if _lower(d.get("pkg")) == pkg:
                    dm = d
            dp = _lower((dm or {}).get("dep"))
            if dp and (dp in present) and (dp in target_base):
                # 依赖存在且可用；交给后续逐项依赖校验核实
                continue
            add_fail(pkg, reason, retryable=False, kind="dependency",
                     name=u.get("name") or (dm or {}).get("name"))
        elif kind == "conflict":
            add_fail(pkg, "冲突未自动解决：{}".format(u.get("reason") or ""),
                     retryable=True, kind="conflict", name=u.get("name"))
        elif kind == "missing_both":
            add_fail(pkg, u.get("reason") or "双方都缺少有效 Mod 目录",
                     retryable=False, kind="missing", name=u.get("name"))
        elif kind == "official":
            if MA.is_official_dlc(pkg):
                continue
            if not pkg or pkg in target_base:
                add_fail(pkg, u.get("reason") or "官方内容缺失或不一致",
                         retryable=False, kind="official", name=u.get("name"))

    # 依赖 / 循环 / 加载顺序迭代校验
    order_res = {"order": [], "cycles": [], "cycle_paths": [], "repaired": False,
                 "changes": [], "base": target_base}
    changed = True
    while changed:
        _check_cancel(cancel)
        changed = False
        cand = [p for p in target_base if not any(k[0] == p for k in failed)]
        # 1) 依赖检查
        cand_set = set(cand)
        _cand_list = list(cand)
        _cand_total = max(1, len(_cand_list))
        for _ci, pkg in enumerate(_cand_list, 1):
            _progress("deps", _ci - 1, _cand_total,
                      "正在检查依赖关系（{} / {}）：{}".format(
                          _ci, _cand_total, _name(pkg)))
            rec = target_meta.get(pkg) or {}
            for d in _deps_of(rec):
                dp = d["pkg"]
                if not valid_package_id(dp):
                    add_fail(pkg, "依赖 PackageId 无效：{}".format(dp),
                             retryable=False, kind="dependency")
                    changed = True
                    break
                if dp == pkg:
                    add_fail(pkg, "依赖循环：{} 依赖自身".format(pkg),
                             retryable=False, kind="cycle")
                    changed = True
                    break
                if MA.is_official_dlc(dp):
                    # 官方 DLC 本身不判失败；但 Mod 依赖的官方 DLC 本机未安装/未启用时，
                    # 必须点名这个 Mod 与依赖关系。
                    if dp not in cand_set or dp not in present:
                        add_fail(pkg, "依赖的官方 DLC 缺失：{} 需要 {}，但本机未安装或未启用该 DLC（DLC 本身不计为同步失败）".format(
                            _name(pkg), _name(dp)), retryable=False, kind="dependency")
                        changed = True
                        break
                    continue
                if target_side and dp not in cand_set:
                    # 目标启用列表里没有或被判定失败
                    if any(k[0] == dp for k in failed):
                        dep_reason = next((v.get("reason") for k, v in failed.items()
                                           if k[0] == dp), "")
                        add_fail(pkg, "依赖 Mod {} 未满足：{}".format(dp, dep_reason),
                                 retryable=False, kind="dependency")
                    else:
                        add_fail(pkg, "依赖 Mod {} 不在目标启用列表或未成功安装，无法自动补齐".format(dp),
                                 retryable=False, kind="dependency")
                    changed = True
                    break
                if dp not in cand_set:
                    add_fail(pkg, "依赖 Mod {} 未满足（未安装或被判定失败）".format(dp),
                             retryable=False, kind="dependency")
                    changed = True
                    break
                if dp not in present:
                    add_fail(pkg, "依赖 Mod {} 未成功安装或未通过校验，依赖不完整".format(dp),
                             retryable=False, kind="dependency")
                    changed = True
                    break
                dep_meta = target_meta.get(dp) or local_meta.get(dp) or {}
                if not _rec_ok(dep_meta):
                    add_fail(pkg, "依赖 Mod {} 目录缺失或损坏".format(dp),
                             retryable=False, kind="dependency")
                    changed = True
                    break
                req = d.get("minVer") or d.get("ver") or ""
                if req:
                    actual = dep_meta.get("ver") or ""
                    cv = cmp_version(actual, req)
                    if cv is None or cv < 0:
                        add_fail(pkg, "依赖版本不满足：{} 需要 >= {}，实际 {}".format(
                            dp, req, actual or "无版本号"), retryable=False, kind="dependency")
                        changed = True
                        break
        if changed:
            continue
        # 2) 循环依赖 / 加载顺序冲突检测
        r = resolve_order(cand, target_meta)
        if r.get("cycles"):
            for grp in r["cycles"]:
                cycle_txt = " → ".join(grp + [grp[0]])
                for p in grp:
                    add_fail(p, "依赖/加载顺序循环：{}".format(cycle_txt),
                             retryable=False, kind="cycle")
            changed = True
            continue
        order_res = r
        # 3) 确认最终列表都存在于同步后环境
        for pkg in cand:
            if pkg not in present:
                add_fail(pkg, "Mod 未成功安装或未通过 SHA-256 完整性校验，不允许启用",
                         retryable=True, kind="not_present")
                changed = True
        if changed:
            continue
    # 最终启用列表
    final_cand = [p for p in target_base if not any(k[0] == p for k in failed)]
    _progress("apply_order", 0, 2,
              "正在计算最终加载顺序（依赖 / loadAfter / loadBefore / 官方内容约束，共 {} 个 Mod）…".format(
                  len(final_cand)), force=True)
    final_order_res = resolve_order(final_cand, target_meta)
    _progress("apply_order", 1, 2, "加载顺序计算完成，正在准备写入 ModsConfig.xml…", force=True)
    final_order = list(final_order_res.get("order") or [])
    if final_order_res.get("cycles"):
        for grp in final_order_res["cycles"]:
            for p in grp:
                add_fail(p, "依赖/加载顺序无法确定：存在循环", retryable=False, kind="cycle")
        final_cand = [p for p in target_base if not any(k[0] == p for k in failed)]
        final_order_res = resolve_order(final_cand, target_meta)
        final_order = list(final_order_res.get("order") or [])
    res["resolved_target_order"] = list(final_order)
    res["order_repaired"] = bool(final_order_res.get("repaired"))
    res["order_changes"] = list(final_order_res.get("changes") or [])
    if final_order_res.get("repaired"):
        res["notes"].append("已按依赖 / 官方内容 / loadAfter 约束修正目标加载顺序")

    # 失败依赖已由循环迭代传播；补充未处理项
    for p in target_base:
        if p not in final_order and not any(k[0] == p for k in failed):
            add_fail(p, "未处理：无法确定该 Mod 的正确启用或加载顺序", retryable=True,
                     kind="unresolved")

    # 额外 Mod / 旧启用项移除统计
    old_order = list(cfg_info.get("active") or [])
    old_set = set(old_order)
    final_set = set(final_order)
    removed = [p for p in old_order if p not in final_set]
    res["removed_from_active"] = removed
    res["extra_disabled"] = removed
    res["auto_enabled_count"] = len(final_order)
    res["newly_enabled_count"] = len([p for p in final_order if p not in old_set])
    old_pos = {p: i for i, p in enumerate(old_order)}
    res["order_adjusted_count"] = sum(
        1 for i, p in enumerate(final_order) if p in old_pos and old_pos[p] != i)
    res["installed_count"] = len(op_ok_present)

    _check_cancel(cancel)
    _emit("apply_order", "正在同步加载顺序并校验 ModsConfig.xml…")
    # 执行配置写入（无变化时不覆盖、不制造重复备份）
    # 注意：原配置存在重复 PackageId 时，去重后的 old_order 可能与 final_order 相同，
    # 但原始 activeMods 仍有重复项，必须写入修复，否则最终校验会失败且配置未修正。
    need_write = (final_order != old_order
                  or bool(cfg_info.get("duplicates"))
                  or list(cfg_info.get("active_raw") or []) != list(final_order))
    if need_write:
        _progress("apply_order", 1, 2,
                  "正在备份并写入 ModsConfig.xml（{} 个启用项）…".format(len(final_order)),
                  force=True)
        _check_cancel(cancel)
        cfg_write = apply_modsconfig(
            config_path, final_order, runtime_root, backup_root, backup_ts,
            cancel=cancel, original_info=cfg_info, game_running=game_running,
            log=logf, paths=paths)
        if not cfg_write.get("ok"):
            add_fail("", "ModsConfig.xml：{}".format(cfg_write.get("error") or "配置写入失败"),
                     retryable=True, kind="config", name="ModsConfig.xml")
            res["config_error"] = cfg_write.get("error") or "配置写入失败"
            res["config_written"] = False
            res["config_changed"] = False
            res["config_backup"] = cfg_write.get("backup") or ""
            config_ok = False
        else:
            res["config_written"] = bool(cfg_write.get("changed"))
            res["config_changed"] = bool(cfg_write.get("changed"))
            res["config_backup"] = cfg_write.get("backup") or ""
            res["config_error"] = ""
            config_ok = True
    else:
        res["config_written"] = False
        res["config_changed"] = False
        res["config_backup"] = ""
        res["config_error"] = ""
        config_ok = True

    res["order"] = list(final_order)
    _progress("apply_order", 2, 2,
              "ModsConfig.xml 配置处理完成（启用 {} 项，加载顺序已校验）".format(len(final_order)),
              force=True)
    return _finalize_auto(res, failed, pending, target_base, plan,
                          config_ok=config_ok, logf=logf,
                          final_order=final_order)


def _finalize_auto(res, failed, pending, target_base, plan, config_ok=False,
                   logf=None, final_order=None):
    final_order = list(final_order if final_order is not None else (res.get("order") or []))
    failed_items = sorted(failed.values(), key=lambda x: (x.get("pkg") or "~", x.get("kind") or ""))
    res["failed_items"] = failed_items
    res["pending_items"] = list(pending)
    res["failed_count"] = len(failed_items)
    res["pending_count"] = len(pending)
    res["unprocessed_count"] = len(pending)
    res["config_ok"] = bool(config_ok)
    # 是否全部目标 Mod 都成功进入配置
    all_target_enabled = bool(target_base) and set(target_base) == set(final_order) \
        and len(final_order) == len(target_base)
    if not target_base:
        all_target_enabled = True
    ok = (bool(config_ok) and not failed_items and not pending
          and all_target_enabled and not res.get("config_error"))
    res["ok"] = bool(ok)
    res["all_target_enabled"] = all_target_enabled
    if ok:
        res["status"] = "ok"
    elif config_ok and (final_order or res.get("installed_count") or res.get("newly_enabled_count")):
        res["status"] = "partial"
    elif config_ok and not failed_items and not pending:
        res["status"] = "ok"
    else:
        res["status"] = "partial" if (res.get("config_ok") and final_order) else "failed"
    res["validation"] = {
        "target_count": len(target_base),
        "enabled_count": len(final_order),
        "all_target_enabled": all_target_enabled,
        "failed_count": len(failed_items),
        "unprocessed_count": len(pending),
        "config_ok": bool(config_ok),
    }
    if logf:
        logf("[mod-config] 自动配置结果：{}（成功启用 {} / 失败 {} / 未处理 {}）".format(
            res.get("status"), len(final_order), len(failed_items), len(pending)))
    return res


# ================================================================== 最终双方验证

def validate_final_environment(local_man, peer_man, expected_order, auto_res,
                               compare_res=None, plan=None):
    """自动配置后的最终验证：重新读取配置/重扫后的真实状态。"""
    expected = _unique(expected_order)
    l_act = _unique((local_man or {}).get("activeOrder") or [])
    p_act = _unique((peer_man or {}).get("activeOrder") or [])
    # 官方 DLC 由双方各自拥有/启用：不参与跨端目标存在性、顺序与一致性判定
    expected_mods = [p for p in expected if not MA.is_official_dlc(p)]
    l_act_mods = [p for p in l_act if not MA.is_official_dlc(p)]
    p_act_mods = [p for p in p_act if not MA.is_official_dlc(p)]
    l_meta = collect_meta(local_man or {})
    p_meta = collect_meta(peer_man or {})
    auto_res = auto_res or {}
    checks = []

    def add(key, label, ok, detail):
        checks.append({"key": key, "label": label, "ok": bool(ok), "detail": detail})

    # 1) ModsConfig.xml 已实际更新并在本机清单中生效
    mc_path = ((local_man or {}).get("paths") or {}).get("modsconfig") or \
              ((auto_res.get("config_path")) or "")
    cfg = parse_config_strict(mc_path) if mc_path else {"ok": False, "error": "未设置路径"}
    cfg_ok = bool(cfg.get("ok") and _unique(cfg.get("active")) == expected
                  and not cfg.get("duplicates"))
    add("config", "ModsConfig.xml 配置", cfg_ok,
        "实际配置 {} 项{}".format(len(cfg.get("active") or []),
                              "" if cfg_ok else "（与目标不一致：{}）".format(
                                  cfg.get("error") or "启用列表/顺序不符")))

    # 2) 目标 Mod 是否存在且有效（双方真实重扫结果；官方 DLC 不参与）
    missing = [p for p in expected_mods if not _rec_ok(l_meta.get(p))]
    add("target_present", "目标 Mod 全部存在", not missing,
        "目标 {} 项{}".format(len(expected_mods),
                            "" if not missing else "，缺失/损坏 {}".format("、".join(missing[:5]))))
    peer_missing = [p for p in expected_mods if not _rec_ok(p_meta.get(p))]
    add("peer_present", "对方目标 Mod 全部存在", not peer_missing,
        "对方目标 {} 项{}".format(len(expected_mods),
                              "" if not peer_missing else "，缺失/损坏 {}".format("、".join(peer_missing[:5]))))

    # 2.5) 游戏版本与官方 DLC 信息（DLC 差异仅为信息提示，不再是异常/失败）
    l_game = (local_man or {}).get("game") or {}
    p_game = (peer_man or {}).get("game") or {}
    l_ver, p_ver = l_game.get("version") or "", p_game.get("version") or ""
    l_dlc = set(_lower(d.get("pkg")) for d in (l_game.get("dlcs") or []) if d.get("pkg"))
    p_dlc = set(_lower(d.get("pkg")) for d in (p_game.get("dlcs") or []) if d.get("pkg"))
    l_known = set(_lower(x) for x in ((local_man or {}).get("knownExpansions") or []) if x)
    p_known = set(_lower(x) for x in ((peer_man or {}).get("knownExpansions") or []) if x)
    game_issues = []
    if l_ver != p_ver:
        game_issues.append("游戏版本不一致（本机 {} / 对方 {}）".format(l_ver or "未知", p_ver or "未知"))
    add("gameenv", "游戏版本一致", not game_issues,
        "游戏 {}".format(l_ver or "未知") if not game_issues else "；".join(game_issues[:4]))

    def _dlc_name_rows(man, pkgs):
        mp = {(d.get("pkg") or "").strip().lower(): d
              for d in (((man or {}).get("game") or {}).get("dlcs") or []) if d.get("pkg")}
        return [{"pkg": p, "name": (mp.get(p) or {}).get("name") or p} for p in sorted(pkgs)]

    l_ver_map = {(d.get("pkg") or "").strip().lower(): (d.get("ver") or "")
                 for d in (l_game.get("dlcs") or []) if d.get("pkg")}
    p_ver_map = {(d.get("pkg") or "").strip().lower(): (d.get("ver") or "")
                 for d in (p_game.get("dlcs") or []) if d.get("pkg")}
    dlc_ver_diff = []
    _dlc_name_map = {}
    for _man in (local_man or {}, peer_man or {}):
        for _d in (((_man.get("game") or {}).get("dlcs") or [])):
            _pk = (_d.get("pkg") or "").strip().lower()
            if _pk:
                _dlc_name_map[_pk] = _d.get("name") or _pk
    for _pk in sorted(l_dlc & p_dlc):
        if l_ver_map.get(_pk, "") != p_ver_map.get(_pk, ""):
            dlc_ver_diff.append({"pkg": _pk,
                                 "name": _dlc_name_map.get(_pk) or _pk,
                                 "local": l_ver_map.get(_pk, ""),
                                 "peer": p_ver_map.get(_pk, "")})
    dlc_only_local = sorted(l_dlc - p_dlc)
    dlc_only_peer = sorted(p_dlc - l_dlc)
    dlc_mismatch = bool(dlc_only_local or dlc_only_peer or dlc_ver_diff
                        or (l_known != p_known))
    dlc_info = {
        "mismatch": dlc_mismatch,
        "only_local": _dlc_name_rows(local_man, dlc_only_local),
        "only_peer": _dlc_name_rows(peer_man, dlc_only_peer),
        "local_dlcs": _dlc_name_rows(local_man, l_dlc),
        "peer_dlcs": _dlc_name_rows(peer_man, p_dlc),
        "version_diff": dlc_ver_diff,
        "enabled_only_local": sorted(l_known - p_known),
        "enabled_only_peer": sorted(p_known - l_known),
        "note": MA.DLC_INFO_NOTE if dlc_mismatch else "",
    }

    # 3) 启用列表与加载顺序双方一致（官方 DLC 不参与一致性判定）
    order_ok = (l_act_mods == expected_mods and p_act_mods == expected_mods)
    add("order", "启用列表与加载顺序一致", order_ok,
        "本机 {} 项 / 对方 {} 项 / 目标 {} 项（官方 DLC 由双方各自管理，不参与此判定）".format(
            len(l_act_mods), len(p_act_mods), len(expected_mods)))

    # 4) 依赖 / 循环 / 重复 / 支持版本（基于最终真实扫描结果）
    dep_issues = []
    cycle_issues = []
    dup_issues = []
    compat_warnings = []
    records = {}
    for p in expected:
        rec = dict(l_meta.get(p) or {})
        _merge_meta(rec, p_meta.get(p) or {})
        records[p] = rec
    # 重复 PackageId：扫描报告 + 安装清单
    l_dup = set(_lower(g.get("pkg")) for g in
                ((local_man.get("scanReport") or {}).get("duplicates") or [])
                if g.get("pkg"))
    p_dup = set(_lower(g.get("pkg")) for g in
                ((peer_man.get("scanReport") or {}).get("duplicates") or [])
                if g.get("pkg"))
    for p in expected:
        if p in l_dup or p in p_dup:
            dup_issues.append(p)
    ro = resolve_order(expected, records)
    if ro.get("cycles"):
        for grp in ro["cycles"]:
            cycle_issues.append(" → ".join(grp + [grp[0]]))
    if ro.get("order") and ro.get("order") != expected:
        cycle_issues.append("加载顺序不满足依赖/loadAfter/官方内容约束")
    def _add_dep_issue(msg):
        if msg and msg not in dep_issues:
            dep_issues.append(msg)
    # 官方 DLC 依赖：单独点名具体 Mod 与缺失 DLC（DLC 本身不算同步失败）
    _checked_dlc_dep_mods = set()
    for _plist in (expected_mods, l_act_mods, p_act_mods):
        for p in _plist:
            if p in _checked_dlc_dep_mods:
                continue
            _checked_dlc_dep_mods.add(p)
            rec = records.get(p) or l_meta.get(p) or p_meta.get(p) or {}
            for d in _deps_of(rec):
                dp = d["pkg"]
                if not MA.is_official_dlc(dp):
                    continue
                if dp not in l_act:
                    _add_dep_issue("{} 依赖官方 DLC {}，但本机未安装或未启用（该 Mod 可能无法正常运行；DLC 差异本身不计为 Mod 异常）".format(p, dp))
                if dp not in p_act:
                    _add_dep_issue("{} 依赖官方 DLC {}，但对方未安装或未启用（该 Mod 可能无法正常运行；DLC 差异本身不计为 Mod 异常）".format(p, dp))
    for p in expected_mods:
        rec = records.get(p) or {}
        for d in _deps_of(rec):
            dp = d["pkg"]
            if MA.is_official_dlc(dp):
                continue
            if dp not in expected or not _rec_ok(records.get(dp)):
                _add_dep_issue("{} 缺少依赖 {}".format(p, dp))
                continue
            req = d.get("minVer") or d.get("ver") or ""
            if req:
                actual = (records.get(dp) or {}).get("ver") or ""
                cv = cmp_version(actual, req)
                if cv is None or cv < 0:
                    _add_dep_issue("{} 需要 {} >= {}（实际 {}）".format(p, dp, req, actual))
        gver = ((local_man or {}).get("game") or {}).get("version") or ""
        sup = rec.get("supported") or []
        if gver and sup and not version_supported(gver, sup):
            compat_warnings.append("{} 标注支持 {} / 当前游戏 {}（仅提示）".format(
                p, ", ".join(sup) or "未知", gver))
    for w in (auto_res.get("compat_warnings") or []):
        if w not in compat_warnings:
            compat_warnings.append(str(w))
    add("deps", "依赖关系满足", not dep_issues,
        "依赖检查通过" if not dep_issues else "；".join(dep_issues[:5]))
    add("cycles", "无依赖/加载循环", not cycle_issues,
        "依赖与加载顺序无循环" if not cycle_issues else "；".join(cycle_issues[:5]))
    add("duplicates", "无重复 PackageId", not dup_issues,
        "无重复 PackageId" if not dup_issues else "重复：{}".format("、".join(sorted(dup_issues)[:5])))
    add("gamever", "Mod 版本标注兼容性（仅提示）", True,
        "版本标注与当前游戏版本一致" if not compat_warnings
        else "；".join(compat_warnings[:5]) +
        "（仅兼容性提示，不阻断同步；Mod 标注版本不等于实际兼容性）")

    # 5) 文件完整性 / 对比检查
    if compare_res is not None:
        cmp_ok = bool(compare_res.get("ok"))
        bad = [c for c in (compare_res.get("checks") or []) if not c.get("ok")]
        add("integrity", "文件完整性与最终清单一致", cmp_ok,
            "双方清单一致" if cmp_ok else "；".join(
                "{}：{}".format(c.get("label"), c.get("detail")) for c in bad[:4]))
        m_or_c = [x for x in (compare_res.get("missingOrCorrupt") or [])
                  if _lower(x.get("pkg")) in set(expected_mods)]
        add("files_present", "最终文件存在且未损坏", not m_or_c,
            "文件检查通过" if not m_or_c else "{} 项缺失/损坏".format(len(m_or_c)))
    else:
        cmp_ok = True
    # 逐项内容哈希一致性（不依赖 compare_res 是否传入）
    hash_mismatch = []
    for p in expected_mods:
        lh = (l_meta.get(p) or {}).get("contentHash") or ""
        ph = (p_meta.get(p) or {}).get("contentHash") or ""
        if not lh or not ph or lh != ph:
            hash_mismatch.append(p)
    add("content_hashes", "双方最终内容哈希一致", not hash_mismatch,
        "全部内容哈希一致" if not hash_mismatch else
        "不一致 {} 项：{}".format(len(hash_mismatch), "、".join(hash_mismatch[:5])))

    # 6) 自动配置结果（失败/未处理）
    auto_ok = bool(auto_res.get("ok"))
    auto_bad = list(auto_res.get("failed_items") or []) + list(auto_res.get("pending_items") or [])
    add("autoconfig", "自动配置结果", auto_ok,
        "全部目标 Mod 已自动启用并同步加载顺序" if auto_ok
        else "失败 {} 项 / 未处理 {} 项".format(
            int(auto_res.get("failed_count") or 0), int(auto_res.get("unprocessed_count") or 0)))
    # 7) 规划阶段遗留冲突（已作为失败 Mod 列出的同一 PackageId 不再重复计入未处理）
    failed_pkgs = set(_lower(f.get("pkg")) for f in (auto_res.get("failed_items") or [])
                      if f.get("pkg"))
    unr = [u for u in ((plan or {}).get("unresolved") or [])
           if u.get("kind") not in ("conflict", "dlc")
           and not MA.is_official_dlc(u.get("pkg"))
           and not (_lower(u.get("pkg")) and _lower(u.get("pkg")) in failed_pkgs)]
    conflicts = (plan or {}).get("conflicts") or []
    add("unresolved", "未处理项与冲突", not unr and not conflicts,
        "无未处理冲突" if not unr and not conflicts else
        "未处理 {} 项 / 冲突 {} 项".format(len(unr), len(conflicts)))
    all_ok = all(c["ok"] for c in checks)
    return {"ok": all_ok, "checks": checks, "auto_failed": auto_bad,
            "compat_warnings": compat_warnings, "dlc_info": dlc_info,
            "auto_resolved": list(auto_res.get("auto_resolved") or [])}
