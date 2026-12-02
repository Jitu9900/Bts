from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import threading
import time
import base64
import urllib.error
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".")

BASE_URL = (
    "https://bridgetosuccess.learncentre.tech/public/study_api_sprint13_security_promo/"
)
USER_ID_DEFAULT = "12644"
DOWNLOAD_API = "https://r-gengpt-api.vercel.app/api/video/download?url="
ALLOWED_PDF_HOST = "bridgetosuccess.learncentre.tech"

PRIMARY_PROXY = "http://20.235.56.94:8080"
PROXY_LIST_FILE = "allproxy.txt"
PROXY_REPORT_FILE = "proxy_report.json"
CHECK_INTERVAL_SEC = 300  # Har 5 minute mein background check

_state_lock = threading.Lock()
_active_proxy = PRIMARY_PROXY
_proxy_stats = {}
_ranked_proxies = [PRIMARY_PROXY]
_bg_started = False


def normalize_proxy(raw_line):
    s = (raw_line or "").strip()
    if not s or s.startswith("#"):
        return None
    token = s.split()[0].strip()
    if "://" not in token:
        return f"http://{token}"
    return token


def load_raw_proxies():
    proxies = []
    seen = set()

    def add_p(p):
        if p and p not in seen:
            seen.add(p)
            proxies.append(p)

    add_p(PRIMARY_PROXY)
    if os.path.exists(PROXY_LIST_FILE):
        try:
            with open(PROXY_LIST_FILE, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    add_p(normalize_proxy(line))
        except Exception:
            pass
    return proxies


def build_opener_for_proxy(proxy_url):
    if not proxy_url:
        return urllib.request.build_opener()
    handlers = [
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    ]
    return urllib.request.build_opener(*handlers)


def check_single_proxy(proxy_url, timeout=6):
    start = time.perf_counter()
    opener = build_opener_for_proxy(proxy_url)
    req = urllib.request.Request(
        "http://ip-api.com/json/?fields=status,countryCode,query,message",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("status") == "success":
                cc = (data.get("countryCode") or "").upper()
                is_in = cc == "IN"
                remark = (
                    f"Indian proxy ({elapsed_ms} ms)"
                    if is_in
                    else f"Non-Indian [{cc or 'UNK'}] ({elapsed_ms} ms)"
                )
                return {
                    "proxy": proxy_url,
                    "ok": True,
                    "is_indian": is_in,
                    "country": cc or "UNK",
                    "latency_ms": elapsed_ms,
                    "remark": remark,
                    "checked_at": int(time.time()),
                }
            elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
            return {
                "proxy": proxy_url,
                "ok": False,
                "is_indian": False,
                "country": "ERR",
                "latency_ms": elapsed_ms,
                "remark": f"Invalid geo response ({elapsed_ms} ms)",
                "checked_at": int(time.time()),
            }
    except Exception as e:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
        err_txt = str(e).strip().replace("\n", " ")[:90]
        return {
            "proxy": proxy_url,
            "ok": False,
            "is_indian": False,
            "country": "ERR",
            "latency_ms": None,
            "remark": f"Failed: {err_txt or 'timeout/error'} ({elapsed_ms} ms)",
            "checked_at": int(time.time()),
        }


def rank_and_persist_proxies(results_map):
    all_known = list(dict.fromkeys(load_raw_proxies() + list(results_map.keys())))

    def sort_key(p):
        st = results_map.get(p) or {}
        ok = bool(st.get("ok"))
        is_in = bool(st.get("is_indian"))
        lat = st.get("latency_ms")
        lat_val = lat if isinstance(lat, (int, float)) else 999999.0
        tier = 0 if (ok and is_in) else (1 if ok else 2)
        return (tier, lat_val, 0 if p == PRIMARY_PROXY else 1, p)

    ranked = sorted(all_known, key=sort_key)

    try:
        lines_out = []
        for p in ranked:
            clean = p.replace("http://", "").replace("https://", "")
            lines_out.append(clean)
        with open(PROXY_LIST_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines_out) + ("\n" if lines_out else ""))
    except Exception:
        pass

    try:
        report = {
            "updated_at": int(time.time()),
            "primary_proxy": PRIMARY_PROXY,
            "ranked": [
                results_map.get(p, {"proxy": p, "remark": "Pending check"})
                for p in ranked
            ],
        }
        with open(PROXY_REPORT_FILE, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

    with _state_lock:
        global _proxy_stats, _ranked_proxies
        _proxy_stats = dict(results_map)
        _ranked_proxies = ranked


def run_proxy_audit_cycle():
    proxies = load_raw_proxies()
    if not proxies:
        return
    with _state_lock:
        current_map = dict(_proxy_stats)

    primary_res = check_single_proxy(PRIMARY_PROXY, timeout=5)
    current_map[PRIMARY_PROXY] = primary_res

    others = [p for p in proxies if p != PRIMARY_PROXY]
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(check_single_proxy, p, 5): p for p in others}
        for fut in as_completed(futures):
            p = futures[fut]
            try:
                current_map[p] = fut.result()
            except Exception:
                pass

    rank_and_persist_proxies(current_map)


def _background_loop():
    while True:
        try:
            run_proxy_audit_cycle()
        except Exception:
            pass
        time.sleep(CHECK_INTERVAL_SEC)


def ensure_background_checker():
    global _bg_started
    with _state_lock:
        if _bg_started:
            return
        _bg_started = True
    t = threading.Thread(target=_background_loop, daemon=True)
    t.start()


def dec_query():
    raw = request.args.get("q", "")
    if not raw:
        return {}
    raw = raw.replace("-", "+").replace("_", "/")
    while len(raw) % 4 != 0:
        raw += "="
    try:
        decoded = base64.b64decode(raw).decode("utf-8")
        arr = json.loads(decoded)
        return arr if isinstance(arr, dict) else {}
    except Exception:
        return {}


def b64url(s):
    return (
        base64.b64encode(s.encode("utf-8"))
        .decode("utf-8")
        .replace("+", "-")
        .replace("/", "_")
        .rstrip("=")
    )


def respond(data):
    json_str = json.dumps(data, ensure_ascii=False)
    resp = jsonify({"d": b64url(json_str)})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def is_valid_api_response(parsed, action=None):
    if not isinstance(parsed, dict):
        return False
    if parsed.get("error"):
        return False
    if action == "courses":
        return parsed.get("success") == 1 and isinstance(parsed.get("courses"), list)
    if action == "content":
        return parsed.get("success") == 1 and isinstance(parsed.get("data"), dict)
    return parsed.get("success") == 1 or ("data" in parsed) or ("courses" in parsed)


def _fetch_via_proxy(proxy_url, post_data_bytes):
    opener = build_opener_for_proxy(proxy_url)
    req = urllib.request.Request(
        BASE_URL,
        data=post_data_bytes,
        headers={
            "User-Agent": "okhttp/5.3.2",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with opener.open(req, timeout=20) as response:
        raw_body = response.read().decode("utf-8")
        return json.loads(raw_body)


def get_candidate_proxies(exclude_failed=None):
    excluded = set(exclude_failed or [])
    with _state_lock:
        active = _active_proxy
        ranked = list(_ranked_proxies)
        stats = dict(_proxy_stats)

    ordered = []
    if PRIMARY_PROXY not in excluded:
        p_stat = stats.get(PRIMARY_PROXY)
        if not p_stat or p_stat.get("ok"):
            ordered.append(PRIMARY_PROXY)

    if active and active not in excluded and active not in ordered:
        ordered.append(active)

    indian_ranked = [
        p
        for p in ranked
        if p not in excluded
        and p not in ordered
        and (stats.get(p) or {}).get("ok")
        and (stats.get(p) or {}).get("is_indian")
    ]
    ordered.extend(indian_ranked)

    for p in ranked:
        if p not in excluded and p not in ordered:
            ordered.append(p)

    for p in load_raw_proxies():
        if p not in excluded and p not in ordered:
            ordered.append(p)

    return ordered


def api_call(data, action=None):
    ensure_background_checker()
    post_data = urllib.parse.urlencode(data).encode("utf-8")
    failed = set()
    last_err = "All proxies failed"

    with _state_lock:
        current_active = _active_proxy

    if current_active:
        try:
            parsed = _fetch_via_proxy(current_active, post_data)
            if is_valid_api_response(parsed, action=action):
                return parsed
            last_err = f"Invalid/problematic response via {current_active}"
            failed.add(current_active)
        except Exception as e:
            last_err = f"{current_active}: {e}"
            failed.add(current_active)

    candidates = get_candidate_proxies(exclude_failed=failed)
    for proxy_url in candidates:
        try:
            parsed = _fetch_via_proxy(proxy_url, post_data)
            if is_valid_api_response(parsed, action=action):
                with _state_lock:
                    global _active_proxy
                    if proxy_url == PRIMARY_PROXY:
                        _active_proxy = PRIMARY_PROXY
                    elif _active_proxy in failed:
                        _active_proxy = proxy_url
                return parsed
            last_err = f"Invalid/problematic response via {proxy_url}"
        except Exception as e:
            last_err = f"{proxy_url}: {e}"

    return {"success": 0, "error": last_err}


@app.route("/")
def index():
    ensure_background_checker()
    return send_from_directory(".", "index.html")


@app.route("/api", methods=["GET", "POST", "OPTIONS"])
def api_router():
    ensure_background_checker()
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return resp

    q = dec_query()
    action = q.get("a", "")

    if action == "courses":
        res = api_call(
            {"tag": "allCourses", "isEBook": "0", "userId": USER_ID_DEFAULT},
            action="courses",
        )
        return respond(res)

    if action == "content":
        res = api_call(
            {
                "tag": "getCategoryMixed",
                "courseId": str(q.get("c", "")),
                "userId": USER_ID_DEFAULT,
                "categoryId": str(q.get("k", "")),
            },
            action="content",
        )
        return respond(res)

    return respond({"success": 0, "error": "unknown"})


ensure_background_checker()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
