"""Pulsar2 执行后端（独立安装包专用，不使用 Docker）。

设计目标：
- 唯一支持的 Pulsar2 后端是官方独立安装包 ``ax_pulsar2_*_package.tar.gz``
  （lite/full 变体）解压出的目录，包含 bin/pulsar2、python3、lib 与
  pulsar2/axnn/yamain/main.py 等完整运行环境，无需 docker daemon/mount/chown；
- 未配置 ``PULSAR2_HOME`` 时，默认从 ModelScope（优先）或 HuggingFace/hf-mirror
  的 ``AXERA-TECH/Pulsar2`` 仓库拉取 **8.0** 的 ``*_package.tar.gz``，
  解压到 ``~/.cache/magnetar/pulsar2/<版本>/`` 后直接执行；
- 任何 ``img:`` / docker 相关输入都会被明确拒绝，绝不回退 Docker。

句柄约定：``pkg:<绝对路径>``；裸字符串按独立包目录路径兼容（兼容旧调用）。

Token 效率约定：编译/仿真大输出默认只返回尾部，完整日志通过 log_file 落盘。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from magnetar.config import DEFAULT_PULSAR2_VERSION, MIRROR_DEFAULTS
from magnetar.errors import MagnetarError
from magnetar.net_util import MODELSCOPE_API, modelscope_url
from magnetar.proc_util import run as _run

REPO_ROOT = Path(__file__).resolve().parents[1]
PROTO_CACHE_ROOT = Path(
    os.environ.get("MAGNETAR_PROTO_CACHE", REPO_ROOT / "cache" / "pulsar2")
)
DEFAULT_TAIL_LINES = 400

PULSAR2_REPO = "AXERA-TECH/Pulsar2"
PACKAGE_CACHE_ROOT = Path.home() / ".cache" / "magnetar" / "pulsar2"
ARCHIVE_CACHE_DIR = Path.home() / ".cache" / "magnetar"

_VERSION_RE = re.compile(
    r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-patch(\d+))?$"
)


def _cfg_value(cfg: dict | None, key: str) -> str:
    v = os.environ.get(key)
    if not v and cfg:
        v = str(cfg.get(key) or "")
    return (v or "").strip()


def _tail(text: str, lines: int | None, chars: int | None = None) -> str:
    if lines:
        text = "\n".join(text.splitlines()[-lines:])
    elif not text:
        return text
    if chars and len(text) > chars:
        return "…[截断] " + text[-chars:]
    return text


def run(cmd, cwd=None, timeout=600, max_tail=None, log_file=None):
    """通用命令执行（兼容旧调用位置，见 proc_util）。"""
    return _run(cmd, cwd=cwd, timeout=timeout, max_tail=max_tail,
                log_file=log_file)


# ─── 版本 / 远端发现 ───

def _version_key(label: str):
    """解析发布目录版本：8.0 > 7.0-patch1 > 7.0 > 6.0。temp 目录返回 None。"""
    if "temp" in label:
        return None
    m = _VERSION_RE.match(label.strip())
    if not m:
        return None
    return (
        int(m.group(1)),
        int(m.group(2) or 0),
        int(m.group(3) or 0),
        int(m.group(4) or 0),
    )


def _variant_matches(filename: str, variant: str) -> bool:
    """lite: ax_pulsar2_*_lite_package.tar.gz；full: ax_pulsar2_*_package.tar.gz。"""
    if not filename.endswith("_package.tar.gz"):
        return False
    if variant == "lite":
        return filename.endswith("_lite_package.tar.gz")
    return not filename.endswith("_lite_package.tar.gz")


def _fetch_json(url: str, timeout: int = 60) -> dict | None:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (Magnetar)"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # HTTPError / URLError / JSON 解析失败等
            last_err = e
    print(f"[pulsar2_util] 获取远端清单失败: {url}（{last_err}）", file=sys.stderr)
    return None


def _modelscope_all_files(repo: str) -> list[str] | None:
    """ModelScope 递归文件清单（可能被平台分页截断，返回 None 表示请求失败）。"""
    url = (f"{MODELSCOPE_API}/api/v1/models/{repo}/repo/files"
           "?Revision=master&Recursive=true&PageSize=1000")
    data = _fetch_json(url)
    if data is None:
        return None
    files = (data.get("Data") or {}).get("Files") or []
    return [
        str(f.get("Path") or f.get("Name") or "")
        for f in files
        if str(f.get("Type")) in ("blob", "file")
    ]


def _modelscope_dirs(repo: str) -> list[str]:
    url = (f"{MODELSCOPE_API}/api/v1/models/{repo}/repo/files"
           "?Revision=master&Recursive=false")
    data = _fetch_json(url)
    if not data:
        return []
    files = (data.get("Data") or {}).get("Files") or []
    return [
        str(f.get("Name") or "")
        for f in files
        if str(f.get("Type")) == "tree"
    ]


def _hf_files(repo: str, cfg: dict | None) -> list[str]:
    endpoint = _cfg_value(cfg, "HF_ENDPOINT") or MIRROR_DEFAULTS["HF_ENDPOINT"]
    url = f"{endpoint}/api/models/{repo}"
    data = _fetch_json(url)
    if not data:
        return []
    return [
        str(s.get("rfilename") or "")
        for s in data.get("siblings") or []
        if s.get("rfilename")
    ]


def _expected_modelscope_filename(dirname: str, variant: str) -> str:
    """官方发布目录 → 包文件名（7.0-patch1 → ax_pulsar2_7.0_patch1_lite_package.tar.gz）。"""
    ver = dirname.replace("-", "_")
    suffix = "_lite_package.tar.gz" if variant == "lite" else "_package.tar.gz"
    return f"ax_pulsar2_{ver}{suffix}"


def _probe_modelscope_file(repo: str, dirname: str, filename: str) -> bool:
    """HEAD/Range 探测 ModelScope resolve 文件是否存在（避免依赖被截断的文件清单）。"""
    url = modelscope_url(repo, path=f"{dirname}/{filename}")
    req = urllib.request.Request(url, method="GET", headers={"Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status in (200, 206)
    except Exception:
        return False


def _discover_package(cfg: dict | None, version: str | None,
                      variant: str) -> dict | None:
    """在 ModelScope（优先）/ HF 仓库中定位要下载的发布包。

    Returns: {"dir": "7.0-patch1", "file": "ax_pulsar2_7.0_patch1_lite_package.tar.gz",
              "source": "modelscope"|"hf"}
    """
    repo = _cfg_value(cfg, "PULSAR2_REPO") or PULSAR2_REPO
    version = version or _cfg_value(cfg, "PULSAR2_VERSION") or None

    def _search(paths, source: str):
        if not paths:
            return None
        candidates = []
        for p in paths:
            p = p.strip("/")
            parts = p.split("/")
            if len(parts) < 2:
                continue
            d, fname = parts[0], parts[-1]
            if not _variant_matches(fname, variant):
                continue
            if version is not None:
                if d == version:
                    return {"dir": d, "file": fname, "source": source}
                continue
            key = _version_key(d)
            if key is not None:
                candidates.append((key, d, fname))
        if version is None and candidates:
            _, d, fname = max(candidates, key=lambda c: c[0])
            return {"dir": d, "file": fname, "source": source}
        return None

    source = _cfg_value(cfg, "PULSAR2_SOURCE") or "auto"
    use_hf = source in ("auto", "hf")
    use_ms = source in ("auto", "modelscope")

    # HF 全量清单稳定（hf-mirror API 无分页截断），用于确定“最新发布版”；
    # 实际下载仍按 _package_urls 的 ModelScope → HF 顺序。
    hf_hit = _search(_hf_files(repo, cfg), "hf") if use_hf else None
    if hf_hit is not None:
        return hf_hit

    if use_ms:
        ms_files = _modelscope_all_files(repo)
        hit = _search(ms_files, "modelscope") if ms_files else None
        if hit is not None:
            return hit
        # 清单可能被分页截断（如漏掉最新的 7.0-patch1），按顶层目录探测补齐
        dirs = _modelscope_dirs(repo)
        if version is not None:
            ordered = [v for v in dirs if v == version]
            if not ordered:
                ordered = [v for v in dirs if not v.startswith("temp")]
        else:
            ordered = sorted(
                (v for v in dirs if _version_key(v) is not None),
                key=_version_key, reverse=True,
            )
        for d in ordered:
            fname = _expected_modelscope_filename(d, variant)
            if _probe_modelscope_file(repo, d, fname):
                return {"dir": d, "file": fname, "source": "modelscope"}
        # ModelScope 全挂时回退 HF（source=auto 已试过则 None）
        if source == "modelscope":
            return None
    if source == "hf":
        return hf_hit
    return None


def _package_urls(cfg: dict | None, pkg: dict) -> list[str]:
    """候选下载 URL：显式 PULSAR2_URL > ModelScope resolve > HF resolve。"""
    repo = _cfg_value(cfg, "PULSAR2_REPO") or PULSAR2_REPO
    explicit = _cfg_value(cfg, "PULSAR2_URL")
    urls = [explicit] if explicit else []
    urls.append(modelscope_url(repo, path=f"{pkg['dir']}/{pkg['file']}"))
    endpoint = _cfg_value(cfg, "HF_ENDPOINT") or MIRROR_DEFAULTS["HF_ENDPOINT"]
    urls.append(f"{endpoint}/{repo}/resolve/main/{pkg['dir']}/{pkg['file']}")
    return [u for u in urls if u]


def _download(urls: list[str], dest: Path) -> Path:
    """按 aria2c → wget → curl 顺序下载，.part 防半包，失败清理。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    dl_log = dest.with_name(dest.name + ".dl.log")
    last_err: Exception | None = None
    for url in urls:
        part.unlink(missing_ok=True)
        print(f"[pulsar2_util] 下载 {url}")
        try:
            with dl_log.open("w", encoding="utf-8") as log:
                if shutil.which("aria2c"):
                    cmd = ["aria2c", "-x8", "-s8", "-d", str(dest.parent),
                           "-o", part.name, url]
                elif shutil.which("wget"):
                    cmd = ["wget", "-c", "-O", str(part), url]
                elif shutil.which("curl"):
                    cmd = ["curl", "-L", "-C", "-", "--retry", "3",
                           "--max-time", "21600", "-o", str(part), url]
                else:
                    raise RuntimeError("需要 aria2c / wget / curl 之一用于下载 Pulsar2 包")
                proc = subprocess.run(
                    cmd, text=True, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, timeout=21600,
                )
            if proc.returncode == 0 and part.is_file() and part.stat().st_size > 0:
                part.replace(dest)
                dl_log.unlink(missing_ok=True)
                return dest
            tail = "\n".join(
                dl_log.read_text(encoding="utf-8", errors="replace")
                .splitlines()[-20:]
            )
            raise RuntimeError(tail or f"exit {proc.returncode}")
        except Exception as e:
            last_err = e
            print(f"[pulsar2_util] URL 失败: {url}（{e}）", file=sys.stderr)
            part.unlink(missing_ok=True)
    dl_log.unlink(missing_ok=True)
    raise MagnetarError(
        "pulsar2_fetch_failed",
        f"Pulsar2 独立包下载失败（尝试了 {len(urls)} 个 URL，最后错误: {last_err}）",
    )


def _extract_package(archive: Path, home: Path) -> Path:
    if home.exists():
        # 只清理我们自己生成的残缺目录，绝不删除用户手动放置的有效包
        if not (home / "bin" / "pulsar2").is_file():
            shutil.rmtree(home)
    home.mkdir(parents=True, exist_ok=True)
    print(f"[pulsar2_util] 解压 {archive.name} → {home}（大包需要一点时间）...")
    proc = subprocess.run(
        ["tar", "-xzf", str(archive), "-C", str(home), "--strip-components=1"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0 or not (home / "bin" / "pulsar2").is_file():
        detail = _tail(proc.stdout, 20, chars=2000)
        raise MagnetarError(
            "pulsar2_fetch_failed",
            f"解压后未找到 {home}/bin/pulsar2（包不完整？）: {detail}",
        )
    return home


# ─── 本地包定位 / 自动安装 ───

def find_pulsar2_home(cfg: dict | None = None) -> Path | None:
    """定位已解压的官方独立安装包目录（含 bin/pulsar2）。

    优先级：PULSAR2_HOME > ~/.cache/magnetar/pulsar2/8.0/（可显式覆盖版本）
    > /opt/pulsar2。只做本地查找，不触发网络下载。
    """
    explicit = _cfg_value(cfg, "PULSAR2_HOME")
    if explicit:
        p = Path(explicit).expanduser()
        if not (p / "bin" / "pulsar2").is_file():
            raise MagnetarError(
                "blocked_pulsar2",
                f"PULSAR2_HOME={p} 下找不到 bin/pulsar2；"
                "请指向 ax_pulsar2_*_package.tar.gz 解压目录或运行 ./scripts/install_pulsar2.sh",
            )
        return p
    if PACKAGE_CACHE_ROOT.is_dir():
        valid = [
            d for d in PACKAGE_CACHE_ROOT.iterdir()
            if d.is_dir() and (d / "bin" / "pulsar2").is_file()
        ]
        if valid:
            pinned = _cfg_value(cfg, "PULSAR2_VERSION") or DEFAULT_PULSAR2_VERSION
            for d in valid:
                if d.name == pinned:
                    return d
    for p in (Path("/opt/pulsar2"),):
        if (p / "bin" / "pulsar2").is_file():
            return p
    return None


def ensure_pulsar2_package(cfg: dict | None = None, *,
                           version: str | None = None,
                           force: bool = False) -> Path:
    """确保本机有可用 Pulsar2 独立包并返回目录。

    - 显式 PULSAR2_HOME 命中直接使用；
    - 本地缓存已有指定版本（默认 8.0）直接复用；
    - 否则自动发现 ModelScope/HF 对应版本 ``*_package.tar.gz`` 下载解压。
    本函数是 Pulsar2 唯一入口：任何情况下都不会回退 Docker。
    """
    explicit = _cfg_value(cfg, "PULSAR2_HOME")
    if explicit:
        home = find_pulsar2_home(cfg)
        if home is not None:
            return home
    if not force:
        local = find_pulsar2_home(cfg)
        if local is not None:
            return local

    pinned = (version or _cfg_value(cfg, "PULSAR2_VERSION")
              or DEFAULT_PULSAR2_VERSION)
    variant = _cfg_value(cfg, "PULSAR2_PACKAGE") or "lite"
    if variant not in ("lite", "full"):
        raise ValueError(f"PULSAR2_PACKAGE 仅支持 lite/full，当前: {variant}")

    direct = _cfg_value(cfg, "PULSAR2_URL")
    if direct:
        label = pinned or "custom"
        home = PACKAGE_CACHE_ROOT / label
        if force or not (home / "bin" / "pulsar2").is_file():
            archive = ARCHIVE_CACHE_DIR / Path(
                urllib.parse.urlparse(direct).path.rsplit("/", 1)[-1]
                or f"ax_pulsar2_{label}_package.tar.gz"
            )
            _download([direct], archive)
            _extract_package(archive, home)
            _ensure_package_license(home, force=True)
        return home

    pkg = _discover_package(cfg, pinned, variant)
    if pkg is None:
        raise MagnetarError(
            "blocked_pulsar2",
            f"ModelScope/HF（{PULSAR2_REPO}）均未找到"
            f"{'版本 ' + pinned + ' 的' if pinned else '最新发布的'}"
            f"{'lite' if variant == 'lite' else 'full'} *_package.tar.gz；"
            "可用 PULSAR2_HOME 指向本机已解压包，或稍后重试",
        )
    home = PACKAGE_CACHE_ROOT / pkg["dir"]
    if not force and (home / "bin" / "pulsar2").is_file():
        return home
    archive = ARCHIVE_CACHE_DIR / pkg["file"]
    if not archive.is_file():
        _download(_package_urls(cfg, pkg), archive)
    _extract_package(archive, home)
    _ensure_package_license(home, force=True)
    print(f"[pulsar2_util] 已就绪: {home}（{pkg['source']}: {pkg['dir']}）")
    return home


def resolve_backend(cfg: dict | None = None) -> str:
    """返回后端句柄 ``pkg:<home>``；缺包自动下载默认 8.0 ``*_package.tar.gz``。"""
    home = ensure_pulsar2_package(cfg)
    return f"pkg:{home}"


def parse_backend(handle: str):
    """解析后端句柄 → ("package", 目录)。Docker 句柄一律明确拒绝。"""
    if isinstance(handle, str) and handle.startswith("pkg:"):
        return ("package", handle[4:])
    if isinstance(handle, str) and handle.startswith("img:"):
        raise MagnetarError(
            "blocked_pulsar2",
            "Pulsar2 Docker 后端已移除（img: 句柄不再支持）；"
            "请改用 ModelScope/HF 的 *_package.tar.gz 独立包",
        )
    if isinstance(handle, str):
        return ("package", handle)
    raise TypeError(f"无效的 Pulsar2 后端句柄: {handle!r}")


def package_label(handle: str) -> str:
    """返回包的展示标签（版本目录名，如 8.0）。"""
    _, name = parse_backend(handle)
    return Path(name).name


def require_pulsar2_version(handle: str, minimum: str, *, capability: str) -> None:
    """识别到包版本低于要求时明确阻断；自定义目录名无法识别时保持兼容。"""
    current = _version_key(package_label(handle))
    required = _version_key(minimum)
    if current is not None and required is not None and current < required:
        raise MagnetarError(
            "blocked_pulsar2",
            f"{capability} 要求 Pulsar2 >= {minimum}，当前独立包为 "
            f"{package_label(handle)} ({handle})；请运行 ./scripts/install_pulsar2.sh "
            f"或设置 PULSAR2_VERSION={minimum}",
        )


# ─── 独立包执行 ───

def package_env(home: Path) -> dict:
    """独立包运行环境（与官方 bin/pulsar2 启动器保持一致）。"""
    ws = Path(home)
    lib = os.environ.get("PULSAR2_LIB_PATH") or str(ws / "lib")
    pyhome = os.environ.get("PULSAR2_PYTHON_PATH") or str(ws / "python3")
    env = os.environ.copy()
    env.update({
        "PULSAR2_LIB_PATH": lib,
        "PULSAR2_PYTHON_PATH": pyhome,
        "PATH": str(ws / "bin") + os.pathsep + os.environ.get("PATH", ""),
        # driverless Sentinel：显式声明 license 根目录，避免 HOME 异常/服务化场景找不到
        "HASP_HOME": str(_license_root()),
    })
    if (ws / "lib").is_dir():
        env["LD_LIBRARY_PATH"] = lib
    if (ws / "python3" / "bin" / "python3").is_file():
        env["PYTHONHOME"] = pyhome
    if (ws / "pulsar2").is_dir():
        env["PYTHONPATH"] = os.pathsep.join([
            str(ws / "pulsar2" / "axnn"),
            str(ws / "pulsar2" / "axnn" / "axnn" / "tools"),
            str(ws / "pulsar2"),
        ])
    return env


def _package_python_cmd(home: Path) -> list[str]:
    """返回独立包内置 python 的执行命令（带 loader，与启动器一致）。"""
    py = Path(home) / "python3" / "bin" / "python3"
    loader = Path(home) / "lib" / "ld-linux-x86-64.so.2"
    if not py.is_file():
        return ["python3"]  # 精简模式：用系统 python
    if loader.is_file():
        return [str(loader), str(py)]
    return [str(py)]


def _package_main_py(home: Path) -> Path | None:
    """定位独立包内的 pulsar2 入口 main.py（兼容 7.0 lite 与旧布局）。"""
    for rel in (
        "pulsar2/axnn/yamain/main.py",
        "pulsar2/axnn/axnn/yamain/main.py",
    ):
        p = home / rel
        if p.is_file():
            return p
    return None


def _license_root() -> Path:
    """license 根目录：HASP_HOME（用户可自定义）> $HOME/.hasplm。"""
    hasp_home = os.environ.get("HASP_HOME")
    return Path(hasp_home).expanduser() if hasp_home else Path.home() / ".hasplm"


def _ensure_package_license(home: Path, *, force: bool = False) -> Path | None:
    """安装/修复 Pulsar2 license（v2c → <HASP_HOME>/installed/32434/）。

    修复策略（针对客户“总是报 Sentinel”的常见根因）：
    - v2c 缺失、内容不同（旧包/测试残留）或 <HASP_HOME>/error_32434.log 存在时，
      清掉损坏的 fs/32434 状态并重新写入，避免 Sentinel 拒绝加载；
    - 记录 .magnetar-license.json（sha256）便于排查“装了但没生效”。
    """
    src = list((home / "install").glob("*.v2c"))
    if not src:
        return
    root = _license_root()
    dst = root / "installed" / "32434"
    fs = root / "fs" / "32434"
    err_log = root / "error_32434.log"
    for v2c in src:
        dst.mkdir(parents=True, exist_ok=True)
        target = dst / v2c.name
        changed = (not target.is_file()
                   or target.read_bytes() != v2c.read_bytes())
        if changed or force or err_log.is_file():
            # 损坏的 Sentinel 卷/错误日志必须清掉，否则即使 v2c 正确仍会 H0007
            if fs.is_dir():
                shutil.rmtree(fs)
            err_log.unlink(missing_ok=True)
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(v2c, target)
            (dst / ".magnetar-license.json").write_text(
                json.dumps({
                    "file": v2c.name,
                    "sha256": hashlib.sha256(v2c.read_bytes()).hexdigest(),
                    "installed_at": datetime.now().isoformat(timespec="seconds"),
                }, indent=2), encoding="utf-8")
    return dst


def run_pulsar2(handle: str, workspace: str, command: str, timeout=1800,
                log_file=None, max_tail=DEFAULT_TAIL_LINES) -> str:
    """在独立包运行环境中执行 Pulsar2 命令；command 形如 ``pulsar2 build ...``。"""
    kind, name = parse_backend(handle)
    if kind != "package":
        raise MagnetarError("blocked_pulsar2",
                            f"不支持的后端 {kind}；Pulsar2 仅使用独立包")
    home = Path(name)
    parts = command.split()
    env = package_env(home)
    i = 0
    # 支持命令前缀环境变量（如 FLOAT_MATMUL_USE_CONV_EU=1 pulsar2 ...）
    while i < len(parts) and "=" in parts[i] and not parts[i].startswith("--"):
        k, v = parts[i].split("=", 1)
        env[k] = v
        i += 1
    if i < len(parts) and parts[i] == "pulsar2":
        i += 1
    main = _package_main_py(home)
    if main is None:
        raise RuntimeError(f"独立包缺少 pulsar2 入口（yamain/main.py）: {home}")
    _ensure_package_license(home)

    def _run_once() -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [*_package_python_cmd(home), str(main), *parts[i:]],
            cwd=workspace, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=env, timeout=timeout,
        )
        if log_file:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            Path(log_file).write_text(proc.stdout, encoding="utf-8")
        return proc

    proc = _run_once()
    # Sentinel 授权失败（H0007/损坏卷/旧 v2c）：强制修复 license 后自动重试一次
    if proc.returncode != 0 and ("H0007" in proc.stdout or "Sentinel" in proc.stdout):
        print("[pulsar2_util] 检测到 Sentinel 授权错误，修复 license 后自动重试…",
              file=sys.stderr)
        _ensure_package_license(home, force=True)
        proc = _run_once()
    if proc.returncode != 0:
        detail = _tail(proc.stdout, max_tail or DEFAULT_TAIL_LINES, chars=4000)
        raise RuntimeError(
            f"Pulsar2 failed (exit {proc.returncode}): {command}\n{detail}"
            + (f"\n(完整日志: {log_file})" if log_file else "")
        )
    return _tail(proc.stdout, max_tail) if max_tail else proc.stdout


_CONFIG_CHECK_SCRIPT = """\
import sys
sys.path.insert(0, "/opt/pulsar2")
from google.protobuf.json_format import ParseDict
import commentjson
from axnn.yamain.config.build_config_pb2 import BuildConfig

cfg_path = sys.argv[1]
msg = BuildConfig()
with open(cfg_path, encoding="utf-8") as f:
    d = commentjson.load(f)
try:
    ParseDict(d, msg)
except Exception as e:
    print(f"CONFIG_ERROR: {e}")
    sys.exit(1)
print(f"config-check OK: model_type={msg.model_type} "
      f"target_hardware={msg.target_hardware} npu_mode={msg.npu_mode}")
"""


def config_check(handle: str, workspace: str,
                 config_rel: str = "compile/pulsar2_config.json",
                 timeout: int = 120) -> str:
    """用 Pulsar2 独立包自身的 build_config_pb2 解析配置（权威字段校验）。"""
    _, name = parse_backend(handle)
    home = Path(name)
    script_path = Path(workspace) / "compile" / "_config_check.py"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(_CONFIG_CHECK_SCRIPT, encoding="utf-8")
    proc = subprocess.run(
        [*_package_python_cmd(home), str(script_path),
         str(Path(workspace) / config_rel)],
        cwd=workspace, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=package_env(home), timeout=timeout,
    )
    out = _tail(proc.stdout, 80, chars=4000)
    if proc.returncode != 0:
        raise RuntimeError(f"config-check failed (exit {proc.returncode}):\n{out}")
    return out


# ─── proto 枚举缓存 ───

def parse_proto_enums(text: str) -> dict[str, dict[str, int]]:
    """解析 proto 文本中的 enum 定义，返回 {"EnumName": {"MEMBER": 0, ...}}。"""
    enums: dict[str, dict[str, int]] = {}
    current = None
    for line in text.splitlines():
        m = re.match(r'^enum\s+(\w+)\s*\{', line)
        if m:
            current = m.group(1)
            enums[current] = {}
            continue
        m = re.match(r'^\s+(\w+)\s*=\s*(\d+)\s*;', line)
        if m and current:
            enums[current][m.group(1)] = int(m.group(2))
        if line.strip() == '}' and current:
            current = None
    return enums


def extract_pulsar2_proto(handle: str, force: bool = False) -> dict[str, Path]:
    """从独立包拷贝 common.proto + build_config.proto 到本地缓存。"""
    kind, name = parse_backend(handle)
    if kind != "package":
        raise MagnetarError("blocked_pulsar2",
                            "proto 提取仅支持独立包（pkg:）后端")
    home = Path(name)
    cfg_dir = home / "pulsar2" / "axnn" / "yamain" / "config"
    out_dir = PROTO_CACHE_ROOT / f"pkg_{home.name}"
    files = {n: out_dir / n for n in ("common.proto", "build_config.proto")}
    if not force and all(p.is_file() for p in files.values()):
        return files
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, dst in files.items():
        src = cfg_dir / fname
        if src.is_file():
            dst.write_bytes(src.read_bytes())
    missing = [n for n, p in files.items() if not p.is_file()]
    if missing:
        raise RuntimeError(
            f"独立包缺少 proto 文件: {cfg_dir}（{', '.join(missing)}）"
        )
    return files


def get_pulsar2_proto_enums(handle: str) -> dict:
    """读取 Pulsar2 common.proto 枚举（优先本地缓存），返回枚举 dict。"""
    files = extract_pulsar2_proto(handle)
    raw = files["common.proto"].read_text(encoding="utf-8")
    return parse_proto_enums(raw)


_proto_cache: dict[str, dict] = {}


def get_pulsar2_proto_enums_cached(handle: str) -> dict:
    if handle not in _proto_cache:
        _proto_cache[handle] = get_pulsar2_proto_enums(handle)
    return _proto_cache[handle]


# ─── CLI：install / status ───

def _cli_install(args) -> int:
    cfg = {k: v for k, v in vars(args).items() if v is not None}
    try:
        home = ensure_pulsar2_package(cfg, force=args.force)
    except MagnetarError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"Pulsar2 独立包已就绪: {home}")
    print(f"  export PULSAR2_HOME={home}")
    return 0


def _cli_status(args) -> int:
    quiet = bool(getattr(args, "quiet", False))
    try:
        home = find_pulsar2_home()
    except MagnetarError as e:
        print(str(e), file=sys.stderr)
        return 1
    if home is None:
        if not quiet:
            print("Pulsar2 8.0 独立包未安装（运行 ./scripts/install_pulsar2.sh 自动获取）")
        return 1
    print(f"Pulsar2 独立包: {home}")
    try:
        dst = _ensure_package_license(home)
        manifest = dst / ".magnetar-license.json"
        if manifest.is_file():
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            print(f"License: OK ({meta.get('file', '')} "
                  f"sha256={str(meta.get('sha256', ''))[:12]}…，"
                  f"目录 {dst.parent.parent})")
        else:
            print("License: 包内无 install/*.v2c（若编译报 Sentinel 请反馈包版本）")
    except Exception as exc:
        print(f"License: 异常 {exc}（可删除 {_license_root()} 后重试）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m magnetar.pulsar2_util",
        description="Pulsar2 独立包（ModelScope/HF *_package.tar.gz）安装与管理",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="下载/解压默认 8.0 *_package.tar.gz")
    p_install.add_argument("--version", dest="PULSAR2_VERSION", default=None,
                           help="固定版本目录，默认 8.0")
    p_install.add_argument("--package", dest="PULSAR2_PACKAGE",
                           choices=("lite", "full"), default="lite",
                           help="lite=无 GPU 依赖（默认）| full=含 GPU 依赖")
    p_install.add_argument("--source", dest="PULSAR2_SOURCE",
                           choices=("auto", "modelscope", "hf"), default="auto",
                           help="下载源：auto=ModelScope 优先、HF 兜底")
    p_install.add_argument("--url", dest="PULSAR2_URL", default=None,
                           help="直接指定 *_package.tar.gz 下载 URL")
    p_install.add_argument("--force", action="store_true",
                           help="强制重新下载解压")
    p_install.set_defaults(func=_cli_install)

    p_status = sub.add_parser("status", help="查看本机独立包状态")
    p_status.add_argument("--quiet", action="store_true")
    p_status.set_defaults(func=_cli_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
