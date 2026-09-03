"""模型配方：把已验证的模型链路固化成确定性步骤，减少 Agent 探索成本。

配方是“轻指导”而不是代码执行器：命中后 Agent 按 ``export/compile`` 字段执行，
未命中的模型才进入探索模式（可用 ``ALLOW_EXPLORE=false`` 关闭探索）。
```
recipes/
  mobilenet_v2.json    # 分类：torchvision builtin 导出
  yolov8n.json         # 检测：ultralytics 导出 + U8 校准
```
"""
from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = REPO_ROOT / "recipes"

REQUIRED_FIELDS = ("name", "title", "family", "route", "source_patterns", "export")


def list_recipe_names() -> list[str]:
    return sorted(p.stem for p in RECIPES_DIR.glob("*.json"))


def load_recipe(name: str) -> dict:
    """按文件名（recipe id）加载配方，字段缺失即报错（fail loud）。"""
    path = RECIPES_DIR / f"{name}.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"配方不存在: {name}（可用: {', '.join(list_recipe_names()) or '无'}）")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"配方 JSON 无法解析: {path}（{exc}）") from exc
    missing = [k for k in REQUIRED_FIELDS if k not in data]
    if missing:
        raise ValueError(f"配方 {name} 缺少字段: {missing}")
    return data


def list_recipes() -> list[dict]:
    return [load_recipe(name) for name in list_recipe_names()]


def _hint_text(source: str, model_name: str, origin: Path | None) -> str:
    parts = [source or "", model_name or ""]
    if origin is not None and origin.is_dir():
        for cfg_name in ("config.json", "README.md"):
            p = origin / cfg_name
            if p.is_file():
                parts.append(p.read_text(encoding="utf-8", errors="ignore")[:3000])
    return " ".join(parts).lower()


def match_recipe(*, source: str = "", model_name: str = "",
                 origin: Path | str | None = None,
                 route: str = "general") -> dict | None:
    """按 source/model_name/origin 命中最合适配方；无命中返回 None。

    返回 {"recipe": dict, "matched_pattern": str}。
    只命中与当前 route 兼容（general/llm/any）的配方。
    """
    origin_p = Path(origin) if origin else None
    text = _hint_text(source, model_name, origin_p)
    hits = []
    for name in list_recipe_names():
        rec = load_recipe(name)
        rec_route = str(rec.get("route", "general"))
        if rec_route not in ("any", route):
            continue
        patterns = rec.get("source_patterns", [])
        for pat in patterns:
            if pat.lower() in text:
                hits.append((len(pat), name, rec, pat))
                break
    if not hits:
        return None
    _, name, rec, pat = max(hits, key=lambda h: h[0])
    return {"recipe": rec, "matched_pattern": pat, "name": name}
