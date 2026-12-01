import random
import string
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, urlparse
import streamlit as st

st.set_page_config(page_title="Web Form Checker", layout="wide")


def make_random_url(raw_url: str, param_name: str = "r", length: int = 8) -> str:
  cleaned = raw_url.strip()
  if not cleaned:
    return ""
  rand_str = "".join(
      random.choices(string.ascii_lowercase + string.digits, k=length)
  )
  parts = urlsplit(cleaned)
  query_items = [
      (k, v) for (k, v) in parse_qsl(parts.query) if k != param_name
  ]
  query_items.append((param_name, rand_str))
  new_query = urlencode(query_items)
  return urlunsplit(
      (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
  )


def is_url_allowed(url: str, allowed_domains: list[str]) -> bool:
  if not allowed_domains:
    return True
  parsed = urlparse(url.strip())
  host = (parsed.hostname or "").lower()
  if not host:
    return False
  for dom in allowed_domains:
    d = dom.strip().lower()
    if d.startswith("http://") or d.startswith("https://"):
      d = (urlparse(d).hostname or "").lower()
    if not d:
      continue
    if host == d or host.endswith("." + d):
      return True
  return False


def check_password() -> bool:
  expected = st.secrets.get("APP_PASSWORD", "")
  if not expected:
    st.warning(
        "Secrets に APP_PASSWORD が設定されていません。安全のため認証を設定してください。"
    )
    return True

  if "authenticated" not in st.session_state:
    st.session_state["authenticated"] = False

  if st.session_state["authenticated"]:
    return True

  st.title("ログイン")
  pw = st.text_input("パスワードを入力してください", type="password")
  if st.button("ログイン"):
    if pw == expected:
      st.session_state["authenticated"] = True
      st.rerun()
    else:
      st.error("パスワードが違います。")
  return False


def main() -> None:
  if not check_password():
    return

  st.title("Web Form Checker")

  if "proxies" not in st.session_state:
    st.session_state["proxies"] = []

  default_base_url = "https://x.com/yorubunko_1/status/2127343118341279909"
  if "target_urls_text" not in st.session_state:
    st.session_state["target_urls_text"] = default_base_url

  st.subheader("1. ランダムURLの自動発行")
  col1, col2 = st.columns([3, 1])
  with col1:
    base_url = st.text_input("元になるURL", value=default_base_url)
  with col2:
    gen_count = st.number_input(
        "発行本数", min_value=1, max_value=100, value=1, step=1
    )

  if st.button("毎回違うURLを自動発行"):
    generated = [make_random_url(base_url) for _ in range(int(gen_count))]
    st.session_state["target_urls_text"] = "\n".join(generated)

  st.subheader("2. 許可中の対象サイト・テスト対象URL")
  allowed_raw = st.text_area(
      "許可中の対象サイト（1行に1ドメインまたはURL・空欄なら制限なし）",
      value="x.com\ntwitter.com",
      height=80,
  )
  allowed_domains = [
      line.strip() for line in allowed_raw.splitlines() if line.strip()
  ]

  target_urls_text = st.text_area(
      "テスト対象URL（1行に1件）", key="target_urls_text", height=120
  )

  st.subheader("3. プロキシの追加・管理")
  new_proxy = st.text_input(
      "追加するプロキシURL",
      placeholder="http://user:pass@proxy.example.com:8080",
  )
  p_col1, p_col2 = st.columns([1, 1])
  with p_col1:
    if st.button("プロキシを追加"):
      p = new_proxy.strip()
      if p and p not in st.session_state["proxies"]:
        st.session_state["proxies"].append(p)
  with p_col2:
    if st.button("プロキシを全削除"):
      st.session_state["proxies"] = []

  if st.session_state["proxies"]:
    st.write("登録済みプロキシ（実行時に順番またはローテーションで利用）:")
    for idx, p in enumerate(st.session_state["proxies"], start=1):
      st.write(f"{idx}. `{p}`")
  else:
    st.caption("プロキシ未登録（直接接続または環境設定で実行）")

  st.subheader("4. テスト実行")
  if st.button("テストを実行", type="primary"):
    urls = [
        line.strip() for line in target_urls_text.splitlines() if line.strip()
    ]
    if not urls:
      st.warning("テスト対象URLを入力してください。")
      return

    proxies = st.session_state["proxies"]
    results = []
    for i, u in enumerate(urls):
      allowed = is_url_allowed(u, allowed_domains)
      assigned_proxy = proxies[i % len(proxies)] if proxies else "なし（直接）"
      results.append({
          "No": i + 1,
          "URL": u,
          "許可状態": "OK" if allowed else "許可外",
          "使用プロキシ": assigned_proxy,
      })

    st.success(f"{len(results)} 件のテスト対象を処理しました。")
    st.dataframe(results, use_container_width=True)


if __name__ == "__main__":
  main()
