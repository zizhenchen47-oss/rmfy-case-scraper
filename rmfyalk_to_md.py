#!/usr/bin/env python3
"""
人民法院案例库抓取脚本

优先流程:
1) 通过 search + content 接口直接生成 Markdown

兜底流程:
2) content 与列表字段都不足时，下载 contentDownload 原文(PDF/Word 等)

仅依赖 Python 标准库。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import pathlib
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from typing import Dict, Iterable, List, Optional, Tuple

BASE_URL = "https://rmfyalk.court.gov.cn"
LOGIN_URL_API = f"{BASE_URL}/cpws_al_api/api/user/getGdLoginUrl"
LOGIN_GD_API = f"{BASE_URL}/cpws_al_api/api/user/loginGd"
USER_INFO_API = f"{BASE_URL}/cpws_al_api/api/user/getUserInfo"
SEARCH_API = f"{BASE_URL}/cpws_al_api/api/cpwsAl/search"
CONTENT_API = f"{BASE_URL}/cpws_al_api/api/cpwsAl/content"
CONTENT_DOWNLOAD_API = f"{BASE_URL}/cpws_al_api/api/cpwsAl/contentDownload"

DEFAULT_SCRIPT_DIR = "/Users/zhizhen/AI Coding Tools/scripts/人民法院案例库抓取"
DEFAULT_OUTPUT_DIR = "/Users/zhizhen/lawyerchan/法律知识库/案例库资源/人民法院案例库"
DEFAULT_TOKEN_FILE = os.path.join(DEFAULT_SCRIPT_DIR, ".rmfyalk_token.json")

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def build_ssl_context(verify_ssl: bool) -> ssl.SSLContext:
    if verify_ssl:
        return ssl.create_default_context()
    return ssl._create_unverified_context()  # noqa: SLF001


def post_json(
    url: str,
    payload: Dict,
    ssl_context: ssl.SSLContext,
    token: Optional[str] = None,
    timeout: int = 30,
) -> Dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": UA,
        "Origin": BASE_URL,
        "Referer": f"{BASE_URL}/",
    }
    if token:
        headers["faxin-cpws-al-token"] = token

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"接口未返回 JSON: {url}\n返回片段: {text[:300]}") from exc


def get_login_url(ssl_context: ssl.SSLContext) -> str:
    resp = post_json(LOGIN_URL_API, {}, ssl_context=ssl_context)
    if resp.get("code") == 0 and resp.get("data"):
        return str(resp["data"]).replace("http://", "https://")
    raise RuntimeError(f"获取登录链接失败: {resp}")


def parse_callback_url(callback_url: str) -> Tuple[str, str, List[str]]:
    parsed = urllib.parse.urlsplit(callback_url)
    raw_query = parsed.query

    code = ""
    state_decoded = ""
    for k, v in urllib.parse.parse_qsl(raw_query, keep_blank_values=True):
        if k == "code" and not code:
            code = v
        elif k == "state" and not state_decoded:
            state_decoded = v

    raw_state = ""
    m = re.search(r"(?:^|&)state=([^&]+)", raw_query)
    if m:
        raw_state = m.group(1)

    if not code:
        raise ValueError("回调 URL 缺少 code 参数")

    candidates = []
    for s in [raw_state, state_decoded, urllib.parse.unquote(state_decoded), urllib.parse.unquote(raw_state)]:
        if s and s not in candidates:
            candidates.append(s)

    if not candidates:
        raise ValueError("回调 URL 缺少 state 参数")

    return code, candidates[0], candidates


def try_login_with_code_state(
    code: str,
    state_candidates: Iterable[str],
    ssl_context: ssl.SSLContext,
) -> Tuple[str, str]:
    errors: List[str] = []

    for state in state_candidates:
        payload = {
            "code": code,
            "state": state,
            "mClient": state.split("_")[1] if "_" in state else "",
        }
        resp = post_json(LOGIN_GD_API, payload, ssl_context=ssl_context)
        if resp.get("code") == 0:
            data = resp.get("data") or {}
            al_user = data.get("alUser") or {}
            token = al_user.get("userToken") or data.get("userToken") or ""
            if token:
                return token, state

            info = post_json(USER_INFO_API, {"state": state}, ssl_context=ssl_context)
            if info.get("code") == 0:
                al_user2 = ((info.get("data") or {}).get("alUser") or {})
                token2 = al_user2.get("userToken")
                if token2:
                    return token2, state

            errors.append(f"state={state[:24]}... 登录成功但未取到 token")
            continue

        errors.append(f"state={state[:24]}... -> code={resp.get('code')} msg={resp.get('msg')}")

    raise RuntimeError("登录失败:\n" + "\n".join(errors))


def load_token(token_file: str) -> Optional[str]:
    if not os.path.exists(token_file):
        return None
    try:
        with open(token_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("token")
        if isinstance(token, str) and token.strip():
            return token.strip()
        return None
    except Exception:
        return None


def save_token(token_file: str, token: str) -> None:
    os.makedirs(os.path.dirname(token_file), exist_ok=True)
    with open(token_file, "w", encoding="utf-8") as f:
        json.dump({"token": token, "saved_at": int(time.time())}, f, ensure_ascii=False, indent=2)


def search_cases(
    page: int,
    size: int,
    token: str,
    ssl_context: ssl.SSLContext,
    search_field: str = "qw",
    keyword: str = "",
    lib: str = "cpwsAl_qb",
) -> Dict:
    search_params: Dict = {
        "userSearchType": 1,
        "isAdvSearch": "0",
        "selectValue": search_field,
        "lib": lib,
        "sort_field": "",
    }
    if keyword:
        search_params["keyTitle"] = [keyword]

    payload = {
        "page": page,
        "size": size,
        "lib": "qb",
        "searchParams": search_params,
    }
    return post_json(SEARCH_API, payload, token=token, ssl_context=ssl_context)


def build_case_id_variants(case_id: str) -> List[str]:
    raw = (case_id or "").strip()
    if not raw:
        return []

    variants: List[str] = []
    for c in [raw, urllib.parse.unquote(raw), urllib.parse.unquote(urllib.parse.unquote(raw))]:
        if c and c not in variants:
            variants.append(c)

    # 再补充不同编码层级（接口偶发会要求不同层级的 gid/id）
    for c in list(variants):
        e1 = urllib.parse.quote(c, safe="")
        e2 = urllib.parse.quote(e1, safe="")
        for e in [e1, e2]:
            if e and e not in variants:
                variants.append(e)

    # 优先级：先试“对原始值再编码一次”，再试原值，其余按补充顺序
    ordered: List[str] = []
    first_try = urllib.parse.quote(raw, safe="")
    for c in [first_try, raw] + variants:
        if c and c not in ordered:
            ordered.append(c)
    return ordered


def fetch_content(case_id: str, token: str, ssl_context: ssl.SSLContext) -> Tuple[Dict, str]:
    last_resp: Dict = {}
    last_gid = ""
    gid_candidates = build_case_id_variants(case_id)
    if not gid_candidates:
        return {"code": 500, "msg": "空 case_id"}, ""

    for gid in gid_candidates:
        last_gid = gid
        payload = {"gid": gid}
        resp = post_json(CONTENT_API, payload, token=token, ssl_context=ssl_context)
        last_resp = resp

        code = resp.get("code")
        if code in (0, 401):
            return resp, gid

        msg = str(resp.get("msg") or "")
        # 仅当明确是 gid 参数问题时继续换编码重试，其他错误直接返回
        if "gid" not in msg:
            return resp, gid

    return last_resp, last_gid


def html_to_text(value: Optional[str]) -> str:
    if not value:
        return ""
    text = str(value)
    text = text.replace("\r", "")
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.I)
    text = re.sub(r"</\s*p\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<\s*p[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<\s*/?\s*div[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def normalize_filename(name: str, fallback: str) -> str:
    base = name.strip() or fallback
    base = re.sub(r"[\\/:*?\"<>|\t\r\n]+", "_", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    if not base:
        base = fallback
    if len(base) > 120:
        base = base[:120].rstrip(" .")
    return base


def get_case_type_text(case: Dict) -> str:
    t = case.get("cpws_al_type")
    if t == "01":
        return "指导性案例"
    if t == "02":
        return "参考案例"
    if t == "04":
        return "特色案事例"
    return "其他"


def get_sections(case: Dict, lib_hint: str) -> List[Tuple[str, str]]:
    case_sort = "".join(case.get("cpws_al_case_sort_id") or [])

    if lib_hint == "zdx":
        if "A0501" in case_sort:
            return [
                ("执行实施要点", "cpws_al_cpyz"),
                ("基本案情", "cpws_al_jbaq"),
                ("执行结果", "cpws_al_cpjg"),
                ("执行理由", "cpws_al_cply"),
                ("相关法条", "cpws_al_glsy"),
            ]
        if str(case.get("cpws_al_new_zdxal")) == "1":
            return [
                ("裁判要点", "cpws_al_cpyz"),
                ("基本案情", "cpws_al_jbaq"),
                ("裁判结果", "cpws_al_cpjg"),
                ("裁判理由", "cpws_al_cply"),
                ("相关法条", "cpws_al_glsy"),
            ]
        return [
            ("裁判要点", "cpws_al_cpyz"),
            ("相关法条", "cpws_al_glsy"),
            ("基本案情", "cpws_al_jbaq"),
            ("裁判结果", "cpws_al_cpjg"),
            ("裁判理由", "cpws_al_cply"),
        ]

    if lib_hint == "ck":
        if "A0501" in case_sort:
            return [
                ("基本案情", "cpws_al_jbaq"),
                ("执行理由", "cpws_al_cply"),
                ("执行要旨", "cpws_al_cpyz"),
                ("关联索引", "cpws_al_glsy"),
            ]
        if "A06" in case_sort:
            return [
                ("基本案情", "cpws_al_jbaq"),
                ("调解结果", "cpws_al_cply"),
                ("调解指引", "cpws_al_cpyz"),
                ("案例价值", "cpws_al_aljz"),
                ("关联索引", "cpws_al_glsy"),
            ]
        return [
            ("基本案情", "cpws_al_jbaq"),
            ("裁判理由", "cpws_al_cply"),
            ("裁判要旨", "cpws_al_cpyz"),
            ("关联索引", "cpws_al_glsy"),
        ]

    return [
        ("基本案情", "cpws_al_jbaq"),
        ("裁判理由", "cpws_al_cply"),
        ("裁判要旨", "cpws_al_cpyz"),
        ("关联索引", "cpws_al_glsy"),
        ("案例价值", "cpws_al_aljz"),
        ("裁判结果", "cpws_al_cpjg"),
    ]


def infer_lib_hint(item: Dict) -> str:
    t = item.get("cpws_al_type")
    if t == "01":
        return "zdx"
    if t == "02":
        return "ck"
    if t == "04":
        return "tssp"
    return "ck"


def build_case_data_from_search_item(item: Dict, case_id: str) -> Dict:
    data = dict(item or {})
    if not data.get("id"):
        data["id"] = case_id
    if not data.get("cpws_al_id"):
        data["cpws_al_id"] = case_id

    # 搜索结果里部分条目没有关键词数组，尽量从案由字段补一个可读关键词列表
    if not data.get("cpws_al_keyword"):
        src = (
            html_to_text(data.get("cpws_al_case_sort_name"))
            or html_to_text(data.get("cpws_al_sort_name"))
            or ""
        )
        if src:
            kws = [s.strip() for s in re.split(r"[、,，;；/\\s]+", src) if s.strip()]
            if kws:
                data["cpws_al_keyword"] = kws[:10]
    return data


def render_markdown(case: Dict, case_id: str, lib_hint: str) -> str:
    title = html_to_text(case.get("cpws_al_title")) or case_id
    case_no = html_to_text(case.get("cpws_al_no"))
    case_type = get_case_type_text(case)
    sub_title = html_to_text(case.get("cpws_al_sub_title"))
    infos = html_to_text(case.get("cpws_al_infos"))
    keywords = case.get("cpws_al_keyword") or []

    lines: List[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"- 案例ID: {case_id}")
    if case_no:
        lines.append(f"- 入库编号: {case_no}")
    lines.append(f"- 案例类型: {case_type}")
    if sub_title:
        lines.append(f"- 副标题: {sub_title}")
    if infos:
        lines.append(f"- 基础信息: {infos}")
    if keywords:
        lines.append(f"- 关键词: {' / '.join([html_to_text(k) for k in keywords if html_to_text(k)])}")

    lines.append("")
    sections = get_sections(case, lib_hint)

    seen_keys = set()
    for sec_title, key in sections:
        if key in seen_keys:
            continue
        seen_keys.add(key)
        content = html_to_text(case.get(key))
        if not content:
            continue
        lines.append(f"## {sec_title}")
        lines.append("")
        lines.append(content)
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(f"来源: {BASE_URL}/view/content.html?id={urllib.parse.quote(case_id)}&lib={lib_hint}")
    return "\n".join(lines).rstrip() + "\n"


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def choose_output_subdir(root: str, case: Dict) -> str:
    t = case.get("cpws_al_type")
    if t == "01":
        d = "指导性案例"
    elif t == "02":
        d = "参考案例"
    elif t == "04":
        d = "特色案事例"
    else:
        d = "其他"
    out = os.path.join(root, d)
    ensure_dir(out)
    return out


def collect_existing_index(output_dir: str) -> Dict[str, set[str]]:
    ids: set[str] = set()
    case_nos: set[str] = set()
    titles: set[str] = set()
    root = pathlib.Path(output_dir)
    if not root.exists():
        return {"ids": ids, "case_nos": case_nos, "titles": titles}

    pattern = re.compile(r"_([^/\\]+)\.md$")
    case_no_name_pattern = re.compile(r"^\d{4}(?:-\d+){3,}$")
    for p in root.rglob("*.md"):
        stem = p.stem
        if "_" in stem:
            maybe_no = stem.rsplit("_", 1)[0].strip()
            if case_no_name_pattern.match(maybe_no):
                case_nos.add(maybe_no)

        m = pattern.search(str(p))
        if m:
            cid = m.group(1).strip()
            if cid:
                ids.add(cid)

        # 读取头部元信息，提取稳定键（入库编号/标题）
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(4096)
        except Exception:
            continue

        for line in head.splitlines():
            s = line.strip()
            if s.startswith("# "):
                title = s[2:].strip()
                if title:
                    titles.add(title)
                continue
            if s.startswith("- 案例ID:"):
                v = s.split(":", 1)[1].strip()
                if v:
                    ids.add(v)
                continue
            if s.startswith("- 入库编号:"):
                v = s.split(":", 1)[1].strip()
                if v:
                    case_nos.add(v)
                continue

    return {"ids": ids, "case_nos": case_nos, "titles": titles}


def extract_filename_from_cd(content_disposition: str) -> Optional[str]:
    if not content_disposition:
        return None
    m = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition, flags=re.I)
    if m:
        return urllib.parse.unquote(m.group(1)).strip('"')
    m = re.search(r'filename="?([^";]+)"?', content_disposition, flags=re.I)
    if m:
        return m.group(1)
    return None


def download_content_file(
    case_id: str,
    token: str,
    ssl_context: ssl.SSLContext,
    save_dir: str,
    name_hint: str,
) -> Tuple[bool, str, str]:
    ensure_dir(save_dir)
    headers = {
        "Accept": "*/*",
        "User-Agent": UA,
        "Referer": f"{BASE_URL}/view/content.html?id={urllib.parse.quote(case_id)}&lib=ck",
        "faxin-cpws-al-token": token,
    }
    body = b""
    ct = ""
    cd = ""
    last_err = ""
    id_candidates = build_case_id_variants(case_id)
    if not id_candidates:
        return False, "", "空 case_id"

    for cid in id_candidates:
        # 保留已有 %xx，同时对原始字符做 URL 编码
        cid_q = urllib.parse.quote(cid, safe="%")
        url = f"{CONTENT_DOWNLOAD_API}?id={cid_q}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=60, context=ssl_context) as resp:
                body = resp.read()
                ct = resp.headers.get("Content-Type", "")
                cd = resp.headers.get("Content-Disposition", "")
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            continue

        # 某些失败场景会返回 JSON，继续换 id 编码尝试
        if "application/json" in ct.lower() or (body.startswith(b"{") and b"\"code\"" in body[:200]):
            try:
                j = json.loads(body.decode("utf-8", errors="replace"))
                last_err = f"下载接口返回 JSON: {j}"
            except Exception:
                last_err = f"下载接口返回 JSON 文本: {body[:200].decode('utf-8', errors='replace')}"
            continue
        break

    if not body:
        return False, "", f"下载失败: {last_err or '未知错误'}"

    server_name = extract_filename_from_cd(cd) or "raw.doc"
    _, ext = os.path.splitext(server_name)
    if not ext:
        if "pdf" in ct.lower():
            ext = ".pdf"
        elif "word" in ct.lower() or "officedocument" in ct.lower():
            ext = ".docx"
        elif "html" in ct.lower():
            ext = ".html"
        else:
            ext = ".bin"

    base = normalize_filename(f"{name_hint}_{case_id}", case_id)
    local_path = os.path.join(save_dir, f"{base}{ext}")
    with open(local_path, "wb") as f:
        f.write(body)
    return True, local_path, ""


def choose_raw_output_subdir(root: str, item: Dict) -> str:
    t = item.get("cpws_al_type")
    if t == "01":
        d = "指导性案例"
    elif t == "02":
        d = "参考案例"
    elif t == "04":
        d = "特色案事例"
    else:
        d = "其他"
    out = os.path.join(root, "原文附件", d)
    ensure_dir(out)
    return out


def collect_cases(
    token: str,
    ssl_context: ssl.SSLContext,
    output_dir: str,
    page_size: int,
    max_pages: int,
    sleep_sec: float,
    keyword: str,
    search_field: str,
    start_page: int,
    download_raw_fallback: bool,
    skip_existing: bool,
) -> Tuple[int, int, int, int]:
    ensure_dir(output_dir)

    total_written = 0
    total_seen = 0
    total_raw_downloaded = 0
    total_skipped_existing = 0
    total_detail_fallback = 0
    page = start_page
    hit_total = None
    existing_case_ids: set[str] = set()
    existing_case_nos: set[str] = set()
    existing_titles: set[str] = set()

    if skip_existing:
        existing_index = collect_existing_index(output_dir)
        existing_case_ids = existing_index["ids"]
        existing_case_nos = existing_index["case_nos"]
        existing_titles = existing_index["titles"]
        print(
            f"[INFO] 已有案例索引: ID={len(existing_case_ids)}, 入库编号={len(existing_case_nos)}, 标题={len(existing_titles)}"
            "（更新模式将自动跳过已抓取）"
        )

    while True:
        if max_pages > 0 and (page - start_page + 1) > max_pages:
            break

        resp = search_cases(
            page=page,
            size=page_size,
            token=token,
            ssl_context=ssl_context,
            keyword=keyword,
            search_field=search_field,
        )

        code = resp.get("code")
        if code == 401:
            raise RuntimeError("token 已失效或未登录（接口返回 401）")
        if code != 0:
            raise RuntimeError(f"检索接口失败: {resp}")

        data = resp.get("data") or {}
        datas = data.get("datas") or []
        total_count = data.get("totalCount")
        if hit_total is None:
            hit_total = int(total_count or 0)
            print(f"[INFO] 检索命中总数: {hit_total}")

        if not datas:
            print(f"[INFO] 第 {page} 页无数据，结束。")
            break

        print(f"[INFO] 抓取第 {page} 页，条数: {len(datas)}")

        for idx, item in enumerate(datas, start=1):
            total_seen += 1
            case_id = str(item.get("id") or "").strip()
            if not case_id:
                print(f"[WARN] 第 {page} 页第 {idx} 条缺少 id，跳过")
                continue
            case_no = html_to_text(item.get("cpws_al_no"))
            case_title = html_to_text(item.get("cpws_al_title"))
            if skip_existing:
                skip_reason = ""
                if case_no and case_no in existing_case_nos:
                    skip_reason = f"入库编号={case_no}"
                elif case_title and case_title in existing_titles:
                    skip_reason = f"标题={case_title}"
                elif case_id in existing_case_ids:
                    skip_reason = f"id={case_id}"
                if skip_reason:
                    total_skipped_existing += 1
                    if total_skipped_existing <= 20 or total_skipped_existing % 200 == 0:
                        print(f"[SKIP] 已存在，跳过（{skip_reason}，累计 {total_skipped_existing}）")
                    continue

            lib_hint = infer_lib_hint(item)
            detail, used_gid = fetch_content(case_id, token=token, ssl_context=ssl_context)
            detail_code = detail.get("code")
            if detail_code == 401:
                raise RuntimeError("详情接口返回 401，token 已失效")

            case_data = ((detail.get("data") or {}).get("data") or {}) if detail_code == 0 else {}
            if not case_data:
                # content 接口失败时，回退使用 search 返回字段，避免整批失败
                case_data = build_case_data_from_search_item(item, case_id)
                has_text = any(
                    html_to_text(case_data.get(k))
                    for k in ["cpws_al_cpyz", "cpws_al_jbaq", "cpws_al_cply", "cpws_al_cpjg", "cpws_al_glsy"]
                )
                if has_text:
                    total_detail_fallback += 1
                    print(
                        f"[INFO] 详情接口失败，改用列表字段生成: id={case_id}, gid={used_gid}, "
                        f"code={detail.get('code')} msg={detail.get('msg')}"
                    )
                else:
                    print(
                        f"[INFO] 详情与列表字段均不足: id={case_id}, gid={used_gid}, "
                        f"code={detail.get('code')} msg={detail.get('msg')}"
                    )
                    if download_raw_fallback:
                        raw_dir = choose_raw_output_subdir(output_dir, item)
                        raw_name = normalize_filename(
                            html_to_text(item.get("cpws_al_no") or item.get("cpws_al_title") or case_id),
                            case_id,
                        )
                        ok, raw_path, err = download_content_file(
                            case_id=case_id,
                            token=token,
                            ssl_context=ssl_context,
                            save_dir=raw_dir,
                            name_hint=raw_name,
                        )
                        if ok:
                            total_raw_downloaded += 1
                            print(f"[RAW] 已下载原文({total_raw_downloaded}): {raw_path}")
                        else:
                            print(f"[RAW-WARN] 原文下载失败: id={case_id}, err={err}")
                    continue

            md = render_markdown(case_data, case_id=case_id, lib_hint=lib_hint)

            file_base = normalize_filename(
                case_data.get("cpws_al_no") or case_data.get("cpws_al_title") or "",
                fallback=case_id,
            )
            subdir = choose_output_subdir(output_dir, case_data)
            filepath = os.path.join(subdir, f"{file_base}_{case_id}.md")

            with open(filepath, "w", encoding="utf-8") as f:
                f.write(md)
            total_written += 1
            existing_case_ids.add(case_id)
            if case_no:
                existing_case_nos.add(case_no)
            if case_title:
                existing_titles.add(case_title)

            print(f"[OK] {total_written:05d} -> {filepath}")
            if sleep_sec > 0:
                time.sleep(sleep_sec)

        print(
            f"[PAGE] 第 {page} 页完成：累计写入={total_written}，"
            f"详情回退写md={total_detail_fallback}，原文下载={total_raw_downloaded}，跳过={total_skipped_existing}"
        )
        page += 1

    return total_seen, total_written, total_raw_downloaded, total_skipped_existing


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="抓取人民法院案例库并转为 Markdown",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--callback-url", default="", help="登录回调 URL（包含 code 和 state）")
    parser.add_argument("--token", default="", help="已登录 token（faxin-cpws-al-token）")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help="token 缓存文件")
    parser.add_argument("--force-login", action="store_true", help="忽略缓存 token，强制重新走登录回跳")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Markdown 输出目录")
    parser.add_argument("--page-size", type=int, default=50, help="每页抓取数量（建议 <= 50）")
    parser.add_argument("--max-pages", type=int, default=0, help="最多抓取页数；0 表示不限制")
    parser.add_argument("--start-page", type=int, default=1, help="起始页")
    parser.add_argument("--sleep", type=float, default=0.15, help="每条详情抓取间隔秒数")
    parser.add_argument("--keyword", default="", help="关键词（为空表示全库抓取）")
    parser.add_argument(
        "--search-field",
        default="qw",
        choices=["qw", "title", "albh", "cprq", "keyword", "jbaq", "cply"],
        help="检索字段",
    )
    parser.add_argument(
        "--verify-ssl",
        action="store_true",
        help="启用 SSL 证书校验（若报证书链错误，不要开启此项）",
    )
    parser.add_argument(
        "--no-download-fallback",
        action="store_true",
        help="当 content 与列表字段都不足时，不下载原文附件（默认会下载）",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="按入库编号/标题/ID 跳过输出目录中已存在内容（用于更新模式）",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    ssl_context = build_ssl_context(verify_ssl=args.verify_ssl)

    token = args.token.strip()
    if not token and not args.force_login:
        token = load_token(args.token_file) or ""
        if token:
            print(f"[INFO] 使用缓存 token: {args.token_file}")
    elif args.force_login:
        print("[INFO] 已开启强制登录：将忽略缓存 token")

    if not token:
        callback_url = args.callback_url.strip()
        if not callback_url:
            login_url = get_login_url(ssl_context)
            print("[LOGIN] 请先完成登录，然后把浏览器回跳后的完整 URL 粘贴给脚本")
            print(f"[LOGIN_URL] {login_url}")
            callback_url = input("\n请输入登录回跳 URL: ").strip()

        if not callback_url:
            raise RuntimeError("未提供回调 URL，无法继续")

        code, _state, state_candidates = parse_callback_url(callback_url)
        token, used_state = try_login_with_code_state(
            code=code,
            state_candidates=state_candidates,
            ssl_context=ssl_context,
        )
        save_token(args.token_file, token)
        print(f"[INFO] 登录成功，token 已缓存到: {args.token_file}")
        print(f"[INFO] 使用 state: {used_state[:30]}...")

    print(f"[INFO] 输出目录: {args.output_dir}")
    print("[INFO] 开始抓取...")

    seen, written, raw_downloaded, skipped_existing = collect_cases(
        token=token,
        ssl_context=ssl_context,
        output_dir=args.output_dir,
        page_size=max(1, min(args.page_size, 200)),
        max_pages=max(0, args.max_pages),
        sleep_sec=max(0.0, args.sleep),
        keyword=args.keyword.strip(),
        search_field=args.search_field,
        start_page=max(1, args.start_page),
        download_raw_fallback=not args.no_download_fallback,
        skip_existing=args.skip_existing,
    )

    print(
        f"[DONE] 列表遍历: {seen} 条，直接写入: {written}，"
        f"原文下载: {raw_downloaded}，已存在跳过: {skipped_existing}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[STOP] 用户中断")
        raise SystemExit(130)
    except Exception as exc:
        print(f"[ERROR] {exc}")
        raise SystemExit(1)
