"""自社サイト向けの表示・フォーム疎通テスト。Python 3.12 以上。"""

import asyncio
import hmac
import os
import random
import re
import shutil
import sys
from dataclasses import dataclass
from itertools import cycle
from urllib.parse import unquote, urlsplit

import streamlit as st
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright


WINDOWS = "Windows Chrome"
MAC = "Mac Chrome"
ANDROID = "Android Chrome"
DEVICES = (WINDOWS, MAC, ANDROID)
ROTATE = "URLごとに順番に切り替え"
NO_INPUT, LABEL_INPUT, CSS_INPUT = "入力しない", "ラベル・プレースホルダー名で指定", "CSSセレクタで指定"
NO_CLICK, TEXT_CLICK, CSS_CLICK = "クリックしない", "テキストで指定", "CSSセレクタで指定"
ACTION_MS = 10_000
NAV_MS = 30_000

# [追加1] ブラウザの自動化検知を隠す初期化スクリプト
STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = { runtime: {} };
Object.defineProperty(navigator, 'languages', { get: () => ['ja-JP', 'ja', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
"""


class TestProblem(ValueError):
    """入力値や認証情報を含めず、そのまま画面に出せる説明。"""


@dataclass(frozen=True)
class Proxy:
    label: str
    settings: dict


@dataclass(frozen=True)
class Scenario:
    origins: frozenset[str]
    device: str
    input_mode: str
    fields: tuple[tuple[str, str], ...]
    enter: bool
    click_mode: str
    click_target: str
    settle: float
    interval: float
    screenshot: bool
    stealth: bool


def split_url(raw):
    if not raw or "\\" in raw or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw):
        raise TestProblem("URLに空白、制御文字、またはバックスラッシュがあります。")
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
        if not host or port == 0 or parts.netloc.endswith(":"):
            raise ValueError
        if ":" in host:
            host = f"[{host}]"
        else:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                raise ValueError
        return parts, host.lower(), port
    except (ValueError, UnicodeError):
        raise TestProblem("URLのホスト名またはポートが不正です。") from None


def origin(raw):
    parts, host, port = split_url(raw)
    if parts.scheme not in ("http", "https") or parts.username is not None:
        raise TestProblem("対象は認証情報を含まない http / https のURLにしてください。")
    default_port = 443 if parts.scheme == "https" else 80
    authority = host if port in (None, default_port) else f"{host}:{port}"
    return f"{parts.scheme}://{authority}"


def normalize_origin_input(raw):
    """画面入力されたURLまたはオリジン文字列を正規化して返す。"""
    cleaned = raw.strip()
    if not cleaned:
        raise TestProblem("追加する対象サイトURLを入力してください。")
    site = origin(cleaned)
    parts = urlsplit(cleaned)
    if parts.query or parts.fragment:
        raise TestProblem("対象サイトにはクエリ（?〜）やフラグメント（#〜）を含めないでください。")
    return site


def checked_url(url, origins):
    site = origin(url)
    if site not in origins:
        raise TestProblem("対象または遷移先が許可された対象サイトの範囲外です。画面または設定から追加してください。")
    return site


def read_origins(values, allow_empty=False):
    if not isinstance(values, (list, tuple)):
        raise TestProblem("ALLOWED_ORIGINS の形式が不正です。")
    if not values:
        if allow_empty:
            return ()
        raise TestProblem("Secrets の ALLOWED_ORIGINS に自社サイトのオリジンを登録してください。")
    sites = []
    for value in values:
        if not isinstance(value, str):
            raise TestProblem("ALLOWED_ORIGINS の各項目にはURLを指定してください。")
        site = origin(value)
        parts = urlsplit(value)
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise TestProblem("ALLOWED_ORIGINS にはパス・クエリ・フラグメントを含められません。")
        sites.append(site)
    return tuple(dict.fromkeys(sites))


def parse_single_proxy(raw, line_no=1):
    """1件分のプロキシ文字列を検証して Proxy オブジェクトを返す。"""
    cleaned = raw.strip()
    if not cleaned:
        raise TestProblem("プロキシのURLを入力してください。")
    try:
        p, host, port = split_url(cleaned)
        if p.scheme != "http" or not port or p.path not in ("", "/") or p.query or p.fragment:
            raise ValueError
        label = f"{host}:{port}"
        config = {"server": f"http://{label}"}
        if p.username is not None:
            if not p.username or p.password is None:
                raise ValueError
            config.update(
                username=unquote(p.username, errors="strict"),
                password=unquote(p.password, errors="strict"),
            )
        return Proxy(label, config)
    except (ValueError, UnicodeError):
        raise TestProblem(
            f"プロキシの{line_no}行目を確認してください。http://ホスト:ポート または http://user:pass@ホスト:ポート が必要です。"
        ) from None


def read_proxies(values):
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, (list, tuple)):
        raise TestProblem("プロキシは1行1件、または Secrets の文字列配列で指定してください。")
    proxies = []
    for line, value in enumerate(values, 1):
        if not isinstance(value, str):
            raise TestProblem(f"プロキシの{line}行目を確認してください。文字列を指定してください。")
        if not value.strip():
            continue
        proxies.append(parse_single_proxy(value, line))
    return proxies


def read_fields(raw):
    fields = []
    for number, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        depth, quote, escaped = 0, "", False
        for index, char in enumerate(line):
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif quote:
                if char == quote:
                    quote = ""
            elif depth and char in "\"'":
                quote = char
            elif char in "[(":
                depth += 1
            elif char in "])":
                depth = max(0, depth - 1)
            elif char == "=" and depth == 0:
                key = line[:index].strip()
                if key:
                    fields.append((key, line[index + 1:].strip()))
                    break
        else:
            raise TestProblem(f"入力指定の{number}行目を「要素指定 = 入力値」の形にしてください。")
    if not fields:
        raise TestProblem("テキスト入力の要素と入力値を1件以上指定してください。")
    return tuple(fields)


def device_settings(name, browser_version):
    size, platform, density = {
        WINDOWS: ((1440, 900), "Windows NT 10.0; Win64; x64", 1),
        MAC: ((1440, 900), "Macintosh; Intel Mac OS X 10_15_7", 2),
        ANDROID: ((412, 915), "Linux; Android 10; K", 2.625),
    }[name]
    mobile = name == ANDROID
    chrome = browser_version.split(".")[0]
    return {
        "viewport": {"width": size[0], "height": size[1]},
        "user_agent": (f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) "
                       f"Chrome/{chrome}.0.0.0{' Mobile' if mobile else ''} Safari/537.36"),
        "device_scale_factor": density, "is_mobile": mobile, "has_touch": mobile,
        "locale": "ja-JP", "timezone_id": "Asia/Tokyo",
    }


async def start_browser(browser_type, proxies, stealth=True):
    options = {"headless": True}
    # [追加2] Linux環境での起動引数に自動化検知フラグ無効化を追加
    if sys.platform.startswith("linux"):
        args = ["--disable-dev-shm-usage"]
        if stealth:
            args.append("--disable-blink-features=AutomationControlled")
        options["args"] = args
    if proxies:
        options["proxy"] = proxies[0].settings
    if sys.platform.startswith("linux"):
        candidates = ("/usr/bin/chromium", "/usr/bin/chromium-browser",
                      shutil.which("chromium"), shutil.which("google-chrome"))
        for path in dict.fromkeys(candidates):
            if path and os.access(path, os.X_OK):
                try:
                    return await browser_type.launch(executable_path=path, **options)
                except PlaywrightError:
                    continue
    try:
        return await browser_type.launch(**options)
    except PlaywrightError:
        raise TestProblem("Chromiumを起動できません。Cloudは packages.txt のビルドログ、"
                          "ローカルは playwright install chromium の実行を確認してください。") from None


def css_locator(page, selector):
    return page.locator("css=" + selector).filter(visible=True)


async def input_locator(page, mode, key):
    if mode == CSS_INPUT:
        return css_locator(page, key)
    literal = "".join(f"\\{ord(c):x} " for c in key)
    candidates = (
        page.get_by_placeholder(key, exact=True).filter(visible=True),
        page.get_by_label(key, exact=True).filter(visible=True),
        css_locator(page, f':is(input, textarea, [contenteditable])[name*="{literal}"]'),
    )
    combined = candidates[0].or_(candidates[1]).or_(candidates[2])
    await combined.first.wait_for(state="visible")
    for candidate in candidates:
        if await candidate.count():
            return candidate
    raise TestProblem("入力対象が画面から消えました。")


def error_detail(exc):
    if isinstance(exc, TestProblem):
        return str(exc)
    if isinstance(exc, (PlaywrightTimeout, TimeoutError)):
        return "タイムアウト。対象の表示、操作可能状態、またはページの応答を確認してください。"
    description = str(exc)
    code = re.search(r"\bnet::ERR_[A-Z0-9_]+", description)
    if code:
        return code.group()
    if "strict mode violation" in description:
        return "要素が複数一致しました。1件に絞れる指定にしてください。"
    if "selector" in description.lower() and ("Unexpected" in description or "parsing" in description):
        return "CSSセレクタの構文が不正です。"
    if "closed" in description.lower():
        return "ページまたはブラウザが閉じられました。"
    return f"処理に失敗しました（{type(exc).__name__}）。"


async def guard_action(route, origins):
    req = route.request
    main_navigation = False
    if req.is_navigation_request():
        try:
            main_navigation = req.frame.parent_frame is None
        except PlaywrightError:
            main_navigation = True
    if main_navigation or req.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        try:
            checked_url(req.url, origins)
        except TestProblem:
            await route.abort("blockedbyclient")
            return
    await route.continue_()


async def run_case(browser, number, url, device, proxy, scenario):
    row = {"順番": number, "対象URL": "（形式エラー）", "検証デバイス": device,
           "使用プロキシ": proxy.label if proxy else "直接接続", "判定": "失敗",
           "実行ステップ結果": "", "ページタイトル": ""}
    steps = []
    context = page = shot = None
    stage = "URL確認"
    latest_status = None

    def track_document(response):
        nonlocal latest_status
        req = response.request
        if req.is_navigation_request() and req.frame == page.main_frame:
            latest_status = response.status

    def verify_page():
        checked_url(page.url, scenario.origins)
        if latest_status is not None and latest_status >= 400:
            raise TestProblem(f"メイン文書のHTTP応答が {latest_status} です。")

    try:
        site = origin(url)
        row["対象URL"] = site + (urlsplit(url).path or "/")
        checked_url(url, scenario.origins)
        stage = "コンテキスト作成"
        options = device_settings(device, browser.version)
        if proxy:
            options["proxy"] = proxy.settings
        context = await browser.new_context(**options, accept_downloads=False, service_workers="block")
        # [追加3] コンテキストごとにステルス用スクリプトを注入
        if scenario.stealth:
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        context.set_default_timeout(ACTION_MS)
        context.set_default_navigation_timeout(NAV_MS)

        async def handle_route(route):
            await guard_action(route, scenario.origins)

        await context.route("**/*", handle_route)
        page = await context.new_page()
        page.on("response", track_document)
        stage = "ページ読込"
        response = await page.goto(url, wait_until="domcontentloaded")
        if response is None:
            raise TestProblem("メイン文書のHTTP応答がありません。")
        verify_page()
        steps.append(f"読込 HTTP {response.status}")

        # [追加4] ステルスON時は軽いスクロールと待機ゆらぎを入れる
        if scenario.stealth:
            await page.mouse.wheel(0, random.randint(60, 180))
            await asyncio.sleep(random.uniform(0.2, 0.7))

        for index, (key, value) in enumerate(scenario.fields, 1):
            stage = f"入力 {index}"
            verify_page()
            target = await input_locator(page, scenario.input_mode, key)
            await target.fill("")
            delay_ms = random.randint(40, 120) if scenario.stealth else 0
            await target.press_sequentially(value, delay=delay_ms)
            steps.append(f"入力 {index} 完了")
            if scenario.enter and index == len(scenario.fields):
                stage = "Enter"
                verify_page()
                await target.press("Enter")
                steps.append("Enter 完了")

        if scenario.click_mode != NO_CLICK:
            stage = "クリック"
            verify_page()
            if scenario.click_mode == TEXT_CLICK:
                button = page.get_by_text(scenario.click_target, exact=True).filter(visible=True)
            else:
                button = css_locator(page, scenario.click_target)
            await button.click()
            steps.append("クリック完了")

        stage = "操作後の画面確認"
        jitter = random.uniform(0.2, 0.9) if scenario.stealth else 0.0
        await asyncio.sleep(scenario.settle + jitter)
        await page.wait_for_load_state("domcontentloaded")
        verify_page()
        row["ページタイトル"] = await asyncio.wait_for(page.title(), timeout=ACTION_MS / 1000)
        if scenario.screenshot:
            stage = "スクリーンショット"
            shot = await page.screenshot(full_page=False, type="jpeg", quality=85, scale="css")
            steps.append("撮影完了")
        row["判定"] = "成功"
    except Exception as exc:
        steps.append(f"{stage}で失敗：{error_detail(exc)}")
        if page and not page.is_closed():
            try:
                checked_url(page.url, scenario.origins)
                row["ページタイトル"] = await asyncio.wait_for(page.title(), timeout=3)
                if scenario.screenshot and stage != "スクリーンショット":
                    shot = await page.screenshot(full_page=False, type="jpeg", quality=85,
                                                 scale="css", timeout=3000)
                    steps.append("失敗時の画面を撮影")
            except Exception:
                pass
    finally:
        if context:
            try:
                await context.close()
            except Exception as exc:
                steps.append("コンテキスト終了：" + error_detail(exc))
                row["判定"] = "失敗"
    row["実行ステップ結果"] = " ／ ".join(steps)
    return row, shot


async def run_suite(urls, proxies, scenario, report, progress):
    devices = cycle(DEVICES if scenario.device == ROTATE else (scenario.device,))
    connections = cycle(proxies or (None,))
    async with async_playwright() as pw:
        browser = await start_browser(pw.chromium, proxies, stealth=scenario.stealth)
        try:
            for index, url in enumerate(urls, 1):
                device, proxy = next(devices), next(connections)
                progress(index - 1, f"{index}/{len(urls)} 件目を実行中 · {device}")
                if not browser.is_connected():
                    browser = await start_browser(pw.chromium, proxies, stealth=scenario.stealth)
                result = await run_case(browser, index, url, device, proxy, scenario)
                report.append(result)
                progress(index, f"{index}/{len(urls)} 件完了")
                if index < len(urls):
                    extra_wait = random.uniform(0.3, 1.5) if scenario.stealth else 0.0
                    await asyncio.sleep(scenario.interval + extra_wait)
        finally:
            await browser.close()


def require_login():
    try:
        password = st.secrets["APP_PASSWORD"]
    except (KeyError, FileNotFoundError):
        st.error("Cloud の Secrets または .streamlit/secrets.toml に APP_PASSWORD を設定してください。")
        st.stop()
    if not isinstance(password, str) or not password.strip():
        st.error("APP_PASSWORD に空でない文字列を設定してください。")
        st.stop()
    if st.session_state.get("authenticated"):
        return
    st.title("テストツールにログイン")
    with st.form("login", clear_on_submit=True):
        entered = st.text_input("パスワード", type="password")
        submit = st.form_submit_button("ログイン", type="primary")
    if submit:
        if hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
            st.session_state.authenticated = True
            st.rerun()
        st.error("パスワードを確認してください。")
    st.stop()


def show_report(report):
    if not report:
        return
    rows = [row for row, _ in report]
    passed = sum(row["判定"] == "成功" for row in rows)
    st.subheader("テスト結果")
    st.write(f"{len(rows)} 件中、成功 {passed} 件・失敗 {len(rows) - passed} 件")
    st.dataframe(rows, hide_index=True, width="stretch")
    for row, image in report:
        if image:
            with st.expander(f"{row['順番']} · {row['検証デバイス']} · {row['判定']}"):
                st.text(row["対象URL"])
                st.image(image, caption=row["ページタイトル"] or "タイトルなし", width="stretch")


def render_origin_manager(base_sites):
    """画面上からテスト対象サイト（許可オリジン）を追加・削除できるようにする。"""
    if "custom_origins" not in st.session_state:
        st.session_state.custom_origins = []

    with st.expander("対象サイトの追加・管理（画面から設定）", expanded=not base_sites):
        st.caption("テストしたいサイトのURL（例: https://example.com）を追加すると、このセッションで許可されます。")
        with st.form("add_origin_form", clear_on_submit=True):
            new_url = st.text_input("追加する対象サイトURL", placeholder="https://example.com")
            add_clicked = st.form_submit_button("対象サイトを追加")
        if add_clicked:
            try:
                site = normalize_origin_input(new_url)
                if site in base_sites:
                    st.info(f"{site} はすでに基本設定に登録されています。")
                elif site in st.session_state.custom_origins:
                    st.info(f"{site} はすでに画面追加リストに入っています。")
                else:
                    st.session_state.custom_origins.append(site)
                    st.success(f"{site} を対象サイトに追加しました。")
                    st.rerun()
            except TestProblem as exc:
                st.error(str(exc))

        if st.session_state.custom_origins:
            st.write("画面から追加したサイト：")
            for idx, item in enumerate(list(st.session_state.custom_origins)):
                col1, col2 = st.columns([4, 1])
                col1.text(item)
                if col2.button("削除", key=f"del_origin_{idx}"):
                    st.session_state.custom_origins.pop(idx)
                    st.rerun()

    merged = list(dict.fromkeys([*base_sites, *st.session_state.custom_origins]))
    return tuple(merged)


def render_proxy_manager():
    """画面上からプロキシ（複数またはローテーション1件）を追加・削除できるようにする。"""
    if "custom_proxy_raws" not in st.session_state:
        st.session_state.custom_proxy_raws = []

    with st.expander("プロキシの追加・管理（画面から登録・自動切替）"):
        st.caption(
            "複数並べるとテスト行ごとに順番に切り替え、ローテーション対応プロキシを1件入れるとアクセスごとに自動変更されます。"
        )
        with st.form("add_proxy_form", clear_on_submit=True):
            new_proxy = st.text_input(
                "追加するプロキシURL",
                placeholder="http://user:pass@proxy.example.com:8080",
            )
            add_proxy_clicked = st.form_submit_button("プロキシを追加")
        if add_proxy_clicked:
            try:
                parsed = parse_single_proxy(new_proxy)
                cleaned = new_proxy.strip()
                if cleaned in st.session_state.custom_proxy_raws:
                    st.info(f"{parsed.label} はすでに画面登録リストに入っています。")
                else:
                    st.session_state.custom_proxy_raws.append(cleaned)
                    st.success(f"プロキシ（{parsed.label}）を追加しました。")
                    st.rerun()
            except TestProblem as exc:
                st.error(str(exc))

        if st.session_state.custom_proxy_raws:
            st.write(f"画面から登録中のプロキシ（{len(st.session_state.custom_proxy_raws)}件・順番に自動切替）：")
            for idx, raw_item in enumerate(list(st.session_state.custom_proxy_raws)):
                parsed = parse_single_proxy(raw_item, idx + 1)
                col1, col2 = st.columns([4, 1])
                col1.text(f"{idx + 1}. {parsed.label}")
                if col2.button("削除", key=f"del_proxy_{idx}"):
                    st.session_state.custom_proxy_raws.pop(idx)
                    st.rerun()
            if st.button("画面登録プロキシをすべてクリア", key="clear_proxies"):
                st.session_state.custom_proxy_raws.clear()
                st.rerun()

    return list(st.session_state.custom_proxy_raws)


def main():
    st.set_page_config(page_title="Web表示・フォームテスト", page_icon="🧪")
    require_login()
    st.sidebar.button("ログアウト", on_click=st.session_state.clear)
    st.title("Web表示・フォームテスト")
    try:
        base_sites = read_origins(st.secrets.get("ALLOWED_ORIGINS", []), allow_empty=True)
        sites = render_origin_manager(base_sites)
        registered_proxy_raws = render_proxy_manager()
    except TestProblem as exc:
        st.error(str(exc))
        st.stop()

    if not sites:
        st.warning("テスト対象サイトがまだ登録されていません。上の「対象サイトの追加・管理」からURLを追加してください。")
        st.stop()

    st.caption("許可中の対象サイト：" + "、".join(sites))
    url_text = st.text_area("テスト対象URL（1行に1件）", value=sites[0] + "/", height=96)
    device = st.selectbox("検証デバイス", [*DEVICES, ROTATE])
    with st.expander("フォーム入力・クリック"):
        input_mode = st.radio("テキスト入力", (NO_INPUT, LABEL_INPUT, CSS_INPUT))
        field_text = ""
        enter = False
        if input_mode != NO_INPUT:
            field_text = st.text_area("要素指定 = 入力値（1行に1件）", key="fields",
                                      help="例：お名前 = 疎通テスト ／ CSSの例：input[name=email] = qa@example.com")
            enter = st.checkbox("最後に入力した項目でEnterを送信")
        click_mode = st.radio("ボタンクリック", (NO_CLICK, TEXT_CLICK, CSS_CLICK))
        target = ""
        if click_mode != NO_CLICK:
            target = st.text_input("クリック対象のテキスト" if click_mode == TEXT_CLICK
                                   else "クリック対象のCSSセレクタ")
    with st.expander("接続・待機設定"):
        proxy_text = st.text_area("検証用HTTPプロキシ（1行に1件・一時入力）",
                                  help="上で追加したプロキシが優先されます。両方空なら Secrets の DEFAULT_PROXIES を使います。")
        settle = st.number_input("操作完了から画面確認まで（秒）", 0.0, 60.0, 1.0, 0.5)
        interval = st.number_input("次のURLまでの間隔（秒）", 0.0, 120.0, 2.0, 0.5)
        # [追加5] 画面からステルス動作を切り替えられるチェックボックス
        stealth = st.checkbox("ステルス動作（webdriver隠蔽・操作/待機ゆらぎ）を有効にする", value=True)
    capture = st.checkbox("スクリーンショットを取得", value=True)
    if st.button("テストを実行", type="primary", width="stretch"):
        try:
            urls = [line.strip() for line in url_text.splitlines() if line.strip()]
            if not 1 <= len(urls) <= 30:
                raise TestProblem("対象URLを1〜30行で指定してください。同じURLも個別に実行します。")
            fields = read_fields(field_text) if input_mode != NO_INPUT else ()
            if click_mode != NO_CLICK and not target.strip():
                raise TestProblem("クリック対象を指定してください。")
            defaults = st.secrets.get("DEFAULT_PROXIES", [])
            if registered_proxy_raws:
                proxy_source = registered_proxy_raws
            elif proxy_text.strip():
                proxy_source = proxy_text
            else:
                proxy_source = defaults
            proxies = read_proxies(proxy_source)
            scenario = Scenario(frozenset(sites), device, input_mode, fields, enter,
                                click_mode, target.strip(), settle, interval, capture, stealth)
            report = []
            st.session_state.report = report
            bar = st.progress(0, text="Chromiumを起動中")

            def progress(done, message):
                bar.progress(done / len(urls), text=message)

            loop_factory = asyncio.ProactorEventLoop if sys.platform == "win32" else None
            with asyncio.Runner(loop_factory=loop_factory) as runner:
                runner.run(run_suite(urls, proxies, scenario, report, progress))
        except Exception as exc:
            st.error(error_detail(exc))
    show_report(st.session_state.get("report", []))


if __name__ == "__main__":
    main()