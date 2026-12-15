#!/usr/bin/env python3
"""把 cases/**/*.yaml 校验后渲染成单文件 dist/index.html（无外部依赖，可离线打开/发给客户）。

用法:
  python build.py            # 校验 + 构建；有错误则失败，超长只警告
  python build.py --strict   # 警告也算失败（提交前建议跑一次）
  python build.py --check    # 只校验不输出
依赖: pip install pyyaml
"""
import base64, datetime, json, mimetypes, os, pathlib, re, shutil, sys
from urllib.parse import quote

try:
    import yaml
except ImportError:
    sys.exit("缺少 PyYAML：pip install pyyaml")

ROOT = pathlib.Path(__file__).resolve().parent
OUT = ROOT / "dist"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}
HTML_EXT = {".html", ".htm"}       # 结果看板等 HTML Demo，点击直接打开
LIMITS = {  # 字段: 最大长度（中文按字数，英文按字符数；超出=警告）
    "zh": {"title": 18, "summary": 40, "description": 140, "pain.title": 12, "pain.detail": 40,
           "flow.step": 9, "flow.note": 18, "flow.edge": 6, "ext.title": 12, "ext.detail": 40},    # 7–8 步时的上限
    "en": {"title": 34, "summary": 95, "description": 380, "pain.title": 26, "pain.detail": 80,
           "flow.step": 18, "flow.note": 40, "flow.edge": 14, "ext.title": 26, "ext.detail": 80},
}
WIDE = {"zh": {"flow.step": 10, "flow.note": 26}, "en": {"flow.step": 24, "flow.note": 80}}   # ≤6 步时节点更宽
LANES = ("user", "ai", "erp")        # 泳道：使用者 / YonWork / 系统
TYPES = ("decision", "exception", "future")
REQUIRED = ["id", "title", "domain", "status", "owner", "updated", "summary", "description", "pain_points", "flow"]
EN_REQUIRED = ["title", "summary", "description", "pain_points", "flow"]
# 卡片示意图，与 template/index.html 的 VIS 一一对应
# 适用系统（场景页「行业」下面一行），写简称
SYSTEMS = ("YonBIP", "YonSuite", "NCC")
VISUALS = ("bars", "forecast", "hbars", "dash", "stock", "trend", "heat", "gauge", "radar", "compare", "doc", "batch",
           "order", "pay", "send", "folder", "ask", "chat", "graph", "rank", "team", "profile", "split", "match")


def load_yaml(p):
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


CJK_GAP = re.compile(r"(?<=[\u3000-\u9fff\uff00-\uffef])\s+(?=[\u3000-\u9fff\uff00-\uffef])")


def s(v):
    """去首尾空白，并去掉中文之间因YAML折行产生的空格"""
    return "" if v is None else CJK_GAP.sub("", str(v).strip())


def check_content(c, lang, E, W, ref_flow=None):
    """校验一套语言内容（中文=顶层字段，英文=en: 块）"""
    tag = "" if lang == "zh" else "en."
    L = dict(LIMITS[lang])
    if len(c.get("flow") or []) <= 6:
        L.update(WIDE[lang])

    def ln(key, val, label):
        if len(s(val)) > L[key]:
            W(f"{tag}{label} 超长 {len(s(val))}/{L[key]}：{s(val)[:24]}…")

    for k in ("title", "summary", "description"):
        ln(k, c.get(k), k)
    pains = c.get("pain_points") or []
    if pains and not (2 <= len(pains) <= 4):
        W(f"{tag}pain_points 建议 2–4 条（当前 {len(pains)}）")
    for i, p in enumerate(pains, 1):
        if not isinstance(p, dict) or not p.get("title"):
            E(f"{tag}pain_points 第{i}条需要 title（和 detail）")
            continue
        ln("pain.title", p.get("title"), f"痛点{i}.title")
        ln("pain.detail", p.get("detail"), f"痛点{i}.detail")
    flow = c.get("flow") or []
    if ref_flow is None and flow and not (3 <= len(flow) <= 8):
        (E if len(flow) > 10 else W)(f"flow 建议 3–8 步（当前 {len(flow)}）")
    for i, f in enumerate(flow, 1):
        if not isinstance(f, dict) or not f.get("step"):
            E(f"{tag}flow 第{i}步需要 step")
            continue
        if f.get("lane") not in LANES:
            E(f"{tag}流程{i} 的 lane 必须是 user / ai / erp（使用者 / YonWork / 系统）")
        if f.get("type") and f["type"] not in TYPES:
            E(f"{tag}流程{i} 的 type 只能是 decision / exception / future")
        ln("flow.step", f.get("step"), f"流程{i}.step")
        ln("flow.note", f.get("note"), f"流程{i}.note")
        ln("flow.edge", f.get("edge"), f"流程{i}.edge")
    if ref_flow is None:
        if flow and not any(isinstance(f, dict) and f.get("lane") == "ai" for f in flow):
            E("flow 至少要有一步在 YonWork 泳道（lane: ai）")
    else:
        if len(flow) != len(ref_flow):
            E(f"en.flow 步数（{len(flow)}）必须与中文 flow（{len(ref_flow)}）一致")
        elif any((a.get("lane"), a.get("type")) != (b.get("lane"), b.get("type")) for a, b in zip(flow, ref_flow)
                 if isinstance(a, dict) and isinstance(b, dict)):
            E("en.flow 每一步的 lane / type 必须与中文 flow 一一对应")


def upgrade_legacy(c):
    """旧格式（step/role/ai，无 lane）自动转换：有 ai 的步骤进 YonWork 泳道，其余进使用者泳道"""
    flows = [c.get("flow") or []] + ([c["en"].get("flow") or []] if isinstance(c.get("en"), dict) else [])
    legacy = any(isinstance(f, dict) and "lane" not in f for fl in flows for f in fl)
    if legacy:
        for fl in flows:
            for f in fl:
                if isinstance(f, dict) and "lane" not in f:
                    f["lane"] = "ai" if f.get("ai") else "user"
                    f["note"] = f.pop("ai", None) or f.get("role")
    return legacy


def status_list(v):
    """status 可写一个或多个：status: demo 或 status: [demo, replicable]"""
    if not v:
        return []
    return [s(x) for x in (v if isinstance(v, list) else [v])]


def check_extensions(case, rel, ids, errors):
    """extensions（可选，1–4 条）：每条是 title + detail（后续阶段；加 ready: true = 已就绪），或 case: 另一个场景 id。
    中英文条数和顺序一致；case: 必须是存在的场景；长度超限算错误。"""
    E = lambda m: errors.append(f"{rel}: {m}")
    zh, en = case.get("extensions"), (case.get("en") or {}).get("extensions")
    if zh is None and en is None:
        return
    if not isinstance(zh, list) or not isinstance(en, list):
        E("extensions 要同时写在中文（顶层）和 en: 里，都写成列表"); return
    if not 1 <= len(zh) <= 4:
        E(f"extensions 写 1–4 条（当前 {len(zh)}）")
    if len(zh) != len(en):
        E("en.extensions 条数必须与中文一致"); return
    for i, (a, b) in enumerate(zip(zh, en), 1):
        if not isinstance(a, dict) or not isinstance(b, dict):
            E(f"extensions 第{i}条格式不对"); continue
        if a.get("case") or b.get("case"):
            if a.get("case") != b.get("case"):
                E(f"extensions 第{i}条：中英文的 case 必须相同（顺序一致）")
            elif a["case"] not in ids:
                E(f"extensions 第{i}条：case `{a['case']}` 不存在")
            elif a["case"] == case.get("id"):
                E(f"extensions 第{i}条：不能指向场景自己")
            continue
        if bool(a.get("ready")) != bool(b.get("ready")):
            E(f"extensions 第{i}条：中英文的 ready 必须相同")
        for lang, item in (("zh", a), ("en", b)):
            tag = "" if lang == "zh" else "en."
            for k in ("title", "detail"):
                v = s(item.get(k))
                if not v:
                    E(f"{tag}extensions 第{i}条需要 {k}（或改写成 case: 场景id）")
                elif len(v) > LIMITS[lang]["ext." + k]:
                    E(f"{tag}extensions 第{i}条 {k} 超长（{len(v)} > {LIMITS[lang]['ext.' + k]}）")


def validate(case, path, site, errors, warnings):
    rel = path.relative_to(ROOT)
    E = lambda m: errors.append(f"{rel}: {m}")
    W = lambda m: warnings.append(f"{rel}: {m}")
    for k in REQUIRED:
        if not case.get(k):
            E(f"缺少必填字段 `{k}`")
    domains = {d["id"] for d in site["domains"]}
    statuses = {x["id"] for x in site["statuses"]}
    if case.get("domain") and case["domain"] not in domains:
        E(f"domain `{case['domain']}` 不在 site.yaml 领域列表 {sorted(domains)}")
    if case.get("domain") and path.parent.name != case.get("domain"):
        E(f"文件应放在 cases/{case.get('domain')}/ 下（当前在 {path.parent.name}/）")
    if not case.get("visual"):
        W(f"缺少 `visual`（卡片示意图），可选 {sorted(VISUALS)}")
    elif case["visual"] not in VISUALS:
        E(f"visual `{case['visual']}` 无效，可选 {sorted(VISUALS)}")
    sy = case.get("systems")
    if sy is not None and (not isinstance(sy, list) or any(x not in SYSTEMS for x in sy)):
        E(f"systems `{sy}` 无效，写成列表，可选 {list(SYSTEMS)}，如 systems: [YonBIP, NCC]")
    for st in status_list(case.get("status")):
        if st not in statuses:
            E(f"status `{st}` 无效，可选 {sorted(statuses)}")
    if case.get("id") and path.stem != case["id"]:
        E(f"文件名应与 id 一致：{case['id']}.yaml")
    for i, v in enumerate(case.get("demo_video") or [], 1):
        if not isinstance(v, dict) or not v.get("path"):
            E(f"demo_video 第{i}条需要 path")
    if upgrade_legacy(case):
        W("flow 是旧格式（step/role/ai），已自动转换为泳道；请改为 lane / note 写法")
    check_content(case, "zh", E, W)

    en = case.get("en")
    if not en:
        W("缺少英文版 `en:`（按 L 切换英文时会显示中文）")
        return
    for k in EN_REQUIRED:
        if not en.get(k):
            E(f"en 缺少字段 `{k}`")
    if len(en.get("pain_points") or []) != len(case.get("pain_points") or []):
        E("en.pain_points 条数必须与中文一致")
    check_content(en, "en", E, W, ref_flow=case.get("flow") or [])


def content(c):
    return {
        "title": s(c.get("title")), "summary": s(c.get("summary")), "description": s(c.get("description")),
        "industry": s(c.get("industry")),
        "pain_points": [{"title": s(p.get("title")), "detail": s(p.get("detail"))} for p in c.get("pain_points") or []],
        "flow": [{"step": s(f.get("step")), "lane": s(f.get("lane")), "note": s(f.get("note")), "edge": s(f.get("edge")),
                  "type": s(f.get("type"))} for f in c.get("flow") or []],
        "extensions": [{"case": s(x["case"])} if x.get("case") else {"title": s(x.get("title")), "detail": s(x.get("detail"))}
                       for x in c.get("extensions") or [] if isinstance(x, dict)],
    }


def normalize(case):
    clips = demo_videos(case)
    status = [x for x in status_list(case["status"]) if x != "ready"]
    if clips:                     # 有视频或 HTML Demo 的场景自动加「Ready」标签
        status.insert(0, "ready")
    return {
        "id": s(case["id"]), "domain": s(case["domain"]), "status": status,
        "owner": s(case.get("owner")), "updated": s(case.get("updated")), "client": s(case.get("client")),
        "products": [s(x) for x in (case.get("products") or [])], "example": bool(case.get("example")),
        "system": s(case.get("system")) or "ERP", "visual": s(case.get("visual")),
        "systems": [x for x in SYSTEMS if x in (case.get("systems") or [])],   # 固定按 SYSTEMS 的顺序显示
        "demo_video": clips,
        "zh": content(case), "en": content(case["en"]) if case.get("en") else None,
    }


def demo_videos(case):
    """Demo：yaml 里 demo_video 列出的文件 + videos/<场景id>/ 下的所有视频 / HTML（按文件名排序）。
    只收本地存在的文件；构建时复制到 dist/videos/<场景id>/，页面用相对路径链接。"""
    cid, found, seen = s(case.get("id")), [], set()
    for v in case.get("demo_video") or []:
        f = ROOT / s(v.get("path"))
        if f.is_file():
            found.append((f, s(v.get("label")), s(v.get("label_en"))))
            seen.add(f.resolve())
    folder = ROOT / "videos" / cid
    if folder.is_dir():
        for f in sorted(folder.iterdir()):
            if f.suffix.lower() in VIDEO_EXT | HTML_EXT and f.resolve() not in seen:
                found.append((f, f.stem, f.stem))
    return [{"src": f, "path": f"videos/{quote(cid)}/{quote(f.name)}", "label": a, "label_en": b,
             "kind": "html" if f.suffix.lower() in HTML_EXT else "video"} for f, a, b in found]


def publish_demos(cases):
    """把 Demo 文件放进 dist/videos/（同盘时用硬链接，不占额外空间）"""
    shutil.rmtree(OUT / "videos", ignore_errors=True)
    for c in cases:
        for v in c["demo_video"]:
            dst = OUT / "videos" / c["id"] / v["src"].name
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(v["src"], dst)
            except OSError:
                shutil.copy2(v["src"], dst)
            del v["src"]


def logo_data_uri(site):
    p = ROOT / site.get("logo", "assets/logo.png")
    if not p.exists():
        return ""
    mime = mimetypes.guess_type(p.name)[0] or "image/svg+xml"
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


def main():
    strict, check = "--strict" in sys.argv, "--check" in sys.argv
    site = load_yaml(ROOT / "site.yaml")
    errors, warnings, cases, seen = [], [], [], {}
    paths = sorted((ROOT / "cases").glob("*/*.y*ml"))
    ids = set()
    for path in paths:
        try:
            ids.add((load_yaml(path) or {}).get("id"))
        except yaml.YAMLError:
            pass
    for path in paths:
        try:
            case = load_yaml(path)
        except yaml.YAMLError as e:
            errors.append(f"{path.relative_to(ROOT)}: YAML 格式错误 {e}")
            continue
        n = len(errors)
        validate(case, path, site, errors, warnings)
        check_extensions(case, path.relative_to(ROOT), ids, errors)
        if case.get("id") in seen:
            errors.append(f"{path.relative_to(ROOT)}: id 与 {seen[case['id']]} 重复")
        seen[case.get("id")] = path.relative_to(ROOT)
        if len(errors) == n:
            cases.append(normalize(case))

    for w in warnings:
        print("⚠️ ", w)
    for e in errors:
        print("❌", e)
    print(f"—— {len(cases)} 个场景通过，{len(errors)} 个错误，{len(warnings)} 个警告")
    if errors or (strict and warnings):
        sys.exit(1)
    if check:
        return

    OUT.mkdir(exist_ok=True)
    publish_demos(cases)
    data = {"site": {k: site[k] for k in ("title", "title_en", "subtitle", "subtitle_en", "brand_color", "default_lang", "bold_owner", "domains", "statuses") if k in site},
            "logo": logo_data_uri(site), "cases": cases,
            "built": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
    html = (ROOT / "template" / "index.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = html.replace("/*__DATA__*/null", payload)
    OUT.mkdir(exist_ok=True)
    (OUT / "index.html").write_text(html, encoding="utf-8")
    print(f"✅ 已输出 {OUT / 'index.html'}（Demo 文件 {sum(len(c['demo_video']) for c in cases)} 个）")


if __name__ == "__main__":
    main()
