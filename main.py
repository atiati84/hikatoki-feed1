import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from atproto import Client
from flask import Flask, jsonify, request

app = Flask(__name__)

# --- 基本設定 ---
SERVICE_URL = "hikatoki-feed1.onrender.com"
FEED_DID = f"did:web:{SERVICE_URL}"

# 除外ワード（共通）
#博富関連→"#dottolings","#furry","#webttore","#birdttore",～
BAD_WORDS = [
    "母畜", "野裸", "天体", "鸡巴", "射精", "打飞机",
    "黄推", "傻逼", "裸聊", "暗河传", "bandcamp",
    "#dottolings","#furry","#webttore","#birdttore","#piettore","bridettore","dottolings","kittyttore","panttore",
]

# --- フィード設定 ---
# match: フィードURLの最後の部分（rkey）に含まれる文字列
# key: キャッシュを分ける名前。同じ投稿集合を使うフィードは同じ key でよい
# sort: "new"（新着順）か "popular"（人気順・日本語優先）
# search_pages: キーワード1つにつき検索結果を何ページまで読むか（1ページ最大100件）
#
# 新しいフィードを足すときは、最後の match=None の行より前に、
# 次のような行を1つ追加します（先頭の # を外して言葉を替える）。
# {"match": "new-feed", "key": "new-feed", "keywords": ["言葉1", "#タグ"],
#  "sort": "new", "novel": False, "search_pages": 3},
FEEDS = [
    {
        "match": "hikatoki-novel",
        "key": "novel",
        "keywords": ["創作BL", "#創作BL", "#創作bl小説"],
        "sort": "new",
        "novel": True,
        "search_pages": 3,
    },
    {
        "match": "hikatoki-new",
        "key": "hikatoki",
        "keywords": ["ヒカトキ", "hktk", "유진시우", "光时"],
        "sort": "new",
        "novel": False,
        "search_pages": 3,
    },
    {
        "match": "hakafu-new-feed",
        "key": "hakafu-new",
        #↓抽出語群。画像+文字ALL
        "keywords": ["博富", "dottolone", "🧪🪙", "ザンフェオ", "博潘"],
        # ↓画像付き投稿だけを拾う言葉。片方のハッシュタグだけでも拾うようにしたけどエグイ画像が拾われまくるので一時停止
        # "image_keywords": ["#Dottore", "#Pantalone"], 
        # コンビ・バディ表記（🧪+🪙 / 🪙+🧪）は画像付きだけ拾う。
        # 離れた場所に絵文字が2つあるだけの投稿は拾わない。
        "image_patterns": [r"🧪\s*[+＋]\s*🪙", r"🪙\s*[+＋]\s*🧪"],#記号が化けるのかも？
        "image_pattern_search_terms": ["🧪+🪙", "🪙+🧪"],
        # 画像だけ拾う経路で除外する表記（夢絵・オリキャラなど）。
        # 通常キーワード（博富など）で拾った投稿には適用しません。
        # OCは単語として独立している場合だけ除外し、rock等には反応しません。
        "image_exclude_patterns": [
            r"(?<![A-Za-z])#?OC(?![A-Za-z])",
            r"夢絵|夢主|夢女子|オリキャラ|yumeship|yumesona",
        ],
        "sort": "new",
        "novel": False,
        "search_pages": 3,
    },
    {
        # 上のどれにも当てはまらないフィードは、今まで通りこちらになります。
        "match": None,
        "key": "hikatoki",
        "keywords": ["ヒカトキ", "hktk", "유진시우", "光时"],
        "sort": "popular",
        "novel": False,
        "search_pages": 3,
    },
]

CACHE_DURATION = 300  # 秒。検索ページ数が増えた分、少し長めにしています
cache = {}
cache_lock = threading.Lock()

_client = None
_client_lock = threading.Lock()


def get_client(force_login=False):
    """Blueskyへログイン済みのクライアントを返す。失敗時は次回また試す。"""
    global _client
    with _client_lock:
        if _client is None or force_login:
            client = Client()
            client.login(
                os.environ.get("BSKY_HANDLE"),
                os.environ.get("BSKY_APP_PASSWORD"),
            )
            _client = client
        return _client


def score_post(post):
    likes = post.like_count or 0
    reposts = post.repost_count or 0
    try:
        created_at = datetime.fromisoformat(
            post.indexed_at.replace("Z", "+00:00")
        )
    except (AttributeError, ValueError):
        created_at = datetime.now(timezone.utc)
    hours_age = max(
        0.0,
        (datetime.now(timezone.utc) - created_at).total_seconds() / 3600,
    )
    gravity = 2.2
    return (likes + reposts + 1) / pow((hours_age + 2), gravity)


def collect_alt_text(value, found=None):
    """画像などのaltテキストを、入れ子になっていても拾う。"""
    if found is None:
        found = []
    if value is None:
        return found
    alt = getattr(value, "alt", None)
    if isinstance(alt, str) and alt:
        found.append(alt)
    for attr in ("images", "media", "embed", "record"):
        child = getattr(value, attr, None)
        if isinstance(child, (list, tuple)):
            for item in child:
                collect_alt_text(item, found)
        elif child is not None and child is not value:
            collect_alt_text(child, found)
    return found


def has_image(post):
    """投稿に画像が付いているか（引用先の画像は数えない）。"""
    embed = getattr(post.record, "embed", None)
    if embed is None:
        return False
    # 通常の画像投稿
    images = getattr(embed, "images", None)
    if isinstance(images, (list, tuple)) and images:
        return True
    # 画像＋引用（recordWithMedia）の場合は media 側を見る
    media = getattr(embed, "media", None)
    if media is not None:
        media_images = getattr(media, "images", None)
        if isinstance(media_images, (list, tuple)) and media_images:
            return True
    return False


def searchable_text(post):
    record = post.record
    parts = [getattr(record, "text", "") or ""]
    parts.extend(getattr(record, "tags", None) or [])
    parts.extend(collect_alt_text(getattr(record, "embed", None)))
    return "\n".join(parts).lower()


def looks_japanese(post):
    langs = getattr(post.record, "langs", None) or []
    if "ja" in langs:
        return True
    if langs:
        return False
    # 言語設定がない投稿は、ひらがな・カタカナがあれば日本語として扱う
    text = getattr(post.record, "text", "") or ""
    return bool(re.search(r"[ぁ-んァ-ヶ]", text))


def search_keyword(word, max_pages):
    """1つのキーワードについて、検索結果を複数ページ読む。"""
    posts = []
    cursor = None
    retried_login = False

    for _ in range(max_pages):
        params = {"q": word, "sort": "latest", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        try:
            res = get_client().app.bsky.feed.search_posts(params=params)
        except Exception as exc:  # ログイン切れなら1回だけ入り直して再試行
            if retried_login:
                print(f"search failed for {word!r}: {exc}")
                break
            retried_login = True
            try:
                res = get_client(force_login=True).app.bsky.feed.search_posts(
                    params=params
                )
            except Exception as exc2:
                print(f"search failed for {word!r}: {exc2}")
                break

        posts.extend(res.posts or [])
        cursor = getattr(res, "cursor", None)
        if not cursor or not res.posts:
            break

    return posts


def get_all_filtered_posts(feed_config):
    # キーワード同士は同時に検索する。Bluesky側の待ち時間（約10秒）に
    # 引っかからないよう、1つずつ順番に検索しない。
    candidates = {}
    # 通常キーワードに加え、画像だけ拾う言葉も検索対象にする
    search_terms = list(feed_config["keywords"])
    search_terms.extend(feed_config.get("image_keywords", []))
    for group in feed_config.get("image_keyword_groups", []):
        search_terms.extend(group)
    search_terms.extend(feed_config.get("image_pattern_search_terms", []))
    search_terms = list(dict.fromkeys(search_terms))  # 重複を除く
    with ThreadPoolExecutor(max_workers=min(4, len(search_terms))) as pool:
        results = pool.map(
            lambda word: search_keyword(word, feed_config["search_pages"]),
            search_terms,
        )
        for posts in results:
            for post in posts:
                # URIで重複を除くので、同じ投稿が2回出ることはない
                candidates[post.uri] = post

    keywords = [word.lower() for word in feed_config["keywords"]]
    image_keywords = [
        word.lower() for word in feed_config.get("image_keywords", [])
    ]
    image_groups = [
        [word.lower() for word in group]
        for group in feed_config.get("image_keyword_groups", [])
    ]
    image_patterns = [
        re.compile(pattern)
        for pattern in feed_config.get("image_patterns", [])
    ]
    image_exclude_patterns = [
        re.compile(pattern, re.IGNORECASE)
        for pattern in feed_config.get("image_exclude_patterns", [])
    ]
    result = []

    for post in candidates.values():
        text = searchable_text(post)

        if any(bad_word.lower() in text for bad_word in BAD_WORDS):
            continue
        normal_match = any(word in text for word in keywords)
        image_match = has_image(post) and (
            any(word in text for word in image_keywords)
            or any(
                all(word in text for word in group) for group in image_groups
            )
            or any(pattern.search(text) for pattern in image_patterns)
        )
        if not (normal_match or image_match):
            continue
        # 夢絵・OCなどの除外は、画像だけ拾う経路にだけ適用する。
        # 博富など通常キーワードで拾った投稿は、そのまま残す。
        if not normal_match and any(
            pattern.search(text) for pattern in image_exclude_patterns
        ):
            continue

        if feed_config["novel"]:
            body = getattr(post.record, "text", "") or ""
            if len(body) < 100:
                continue
            if not looks_japanese(post):
                continue

        result.append(post)

    return result


refreshing = set()


def refresh_cache(feed_config):
    """キャッシュを裏側で更新する。失敗しても古い分を残す。"""
    key = feed_config["key"]
    try:
        posts = get_all_filtered_posts(feed_config)
        if posts:
            cache[key] = {"posts": posts, "time": time.time()}
    except Exception as exc:
        print(f"cache refresh failed for {key!r}: {exc}")
    finally:
        with cache_lock:
            refreshing.discard(key)


def get_posts(feed_config):
    key = feed_config["key"]
    now = time.time()
    cached = cache.get(key)

    if cached:
        if now - cached["time"] >= CACHE_DURATION:
            # 古くなっていても、まず今ある分をすぐ返して裏で更新する。
            # 検索の完了を待つとBluesky側の待ち時間を超えることがあるため。
            with cache_lock:
                start_refresh = key not in refreshing
                if start_refresh:
                    refreshing.add(key)
            if start_refresh:
                threading.Thread(
                    target=refresh_cache, args=(feed_config,), daemon=True
                ).start()
        return cached["posts"]

    # キャッシュがまだ無いとき（起動直後など）だけ、その場で集める
    with cache_lock:
        cached = cache.get(key)
        if cached:
            return cached["posts"]
        posts = get_all_filtered_posts(feed_config)
        cache[key] = {"posts": posts, "time": time.time()}
        return posts


def warm_cache():
    """起動直後に先回りして集めておく。最初の表示を速くするため。"""
    seen = set()
    for feed_config in FEEDS:
        if feed_config["key"] in seen:
            continue
        seen.add(feed_config["key"])
        refresh_cache(feed_config)


if os.environ.get("BSKY_HANDLE") and os.environ.get("BSKY_APP_PASSWORD"):
    threading.Thread(target=warm_cache, daemon=True).start()


def find_feed_config(feed_uri):
    for feed_config in FEEDS:
        match = feed_config["match"]
        if match is None or match in feed_uri:
            return feed_config
    return FEEDS[-1]


@app.route("/xrpc/app.bsky.feed.getFeedSkeleton")
def get_feed_skeleton():
    feed_uri = request.args.get("feed", "")
    feed_config = find_feed_config(feed_uri)

    # Blueskyが希望する件数と、続きの位置を受け取る
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    limit = max(1, min(limit, 100))

    try:
        offset = int(request.args.get("cursor", 0))
    except ValueError:
        offset = 0
    offset = max(0, offset)

    posts = list(get_posts(feed_config))  # キャッシュ自体は並び替えない

    if feed_config["sort"] == "new":
        posts.sort(key=lambda p: p.indexed_at or "", reverse=True)
    else:
        japanese = sorted(
            [p for p in posts if looks_japanese(p)],
            key=score_post,
            reverse=True,
        )
        others = sorted(
            [p for p in posts if not looks_japanese(p)],
            key=score_post,
            reverse=True,
        )
        # 以前は japanese[:30] で31件目以降の日本語投稿が消えていました
        posts = japanese + others

    page = posts[offset:offset + limit]
    response = {"feed": [{"post": post.uri} for post in page]}

    next_offset = offset + limit
    if next_offset < len(posts):
        response["cursor"] = str(next_offset)

    return jsonify(response)


@app.route("/.well-known/did.json")
def did_json():
    return jsonify({
        "@context": ["https://www.w3.org/ns/did/v1"],
        "id": FEED_DID,
        "service": [{
            "id": "#bsky_fg",
            "type": "BskyFeedGenerator",
            "serviceEndpoint": f"https://{SERVICE_URL}",
        }],
    })


@app.route("/")
def index():
    return "Multi-Feed Server is running!"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
