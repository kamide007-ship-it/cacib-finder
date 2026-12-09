"""
app.py
CACIB 検索ツールのサーバー本体（Flask）。

やること は 3 つです。

  1. 検索ページを表示する            →  /
  2. 犬名で CACIB 記録を返す          →  /api/search?name=...
  3. 証明書 PDF を取ってきて返す      →  /api/certificate?...

3 番が、このサーバーを置く理由です。
FCI の証明書 PDF は、ブラウザから直接は取れません。
別のサイトの中身をブラウザが読むことは、安全のため禁じられているからです（CORS）。
サーバーが代わりに取りに行き、利用者へ渡します。
"""

import gzip
import io
import json
import os
import shutil
import re
import sqlite3
import time

from flask import Flask, jsonify, render_template, request, send_file, abort

from fci_client import fetch_certificate, FciError

DB_PATH = os.environ.get("CACIB_DB", "cacib.db")

# データは圧縮して GitHub に置いています（無料プランはディスクを持てないため）。
# 起動時に一度だけ展開します。
def _unpack_db():
    gz = DB_PATH + ".gz"
    if os.path.exists(DB_PATH):
        return
    if not os.path.exists(gz):
        return
    try:
        with gzip.open(gz, "rb") as src, open(DB_PATH, "wb") as dst:
            shutil.copyfileobj(src, dst)
        print("cacib.db.gz を展開しました")
    except Exception as e:
        print("展開に失敗:", e)


_unpack_db()

# FCI の結果一覧は犬種名を原語（CANICHE など）で返します。
# 英語名（POODLE）に直すための対訳表を読み込みます。
BREEDS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "breeds.json")
try:
    with open(BREEDS_PATH, encoding="utf-8") as f:
        BREEDS = json.load(f)
except Exception:
    BREEDS = {}


def breed_info(name):
    """原語の犬種名から (英語名, ワーキング・トライアル対象か, 表に在るか) を返す。

    wt は JKC「FCI ワーキング・トライアル対象犬種」リストに基づく。
    対象犬種は C.I.B. の条件が CACIB 2枚・2か国・2名＋テスト合格になる。
    """
    if not name:
        return name, False, False
    hit = BREEDS.get(name.strip().upper())
    if not hit:
        return name, False, False
    return hit["en"], bool(hit.get("wt")), True

app = Flask(__name__)

# 証明書取得の連打を防ぐ（1 つの接続元につき 20 秒に 1 回まで）
_last_hit = {}
RATE_SECONDS = 20


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def db_ready():
    if not os.path.exists(DB_PATH):
        return False
    try:
        with db() as con:
            con.execute("SELECT 1 FROM cacib LIMIT 1").fetchone()
        return True
    except sqlite3.Error:
        return False


@app.route("/")
def index():
    return render_template("index.html")


@app.after_request
def no_cache_html(resp):
    """検索ページは毎回取り直してもらう。

    ページの中身（HTML と JavaScript）はここで配っています。
    ブラウザが古いページを覚えていると、こちらを直しても
    利用者の画面は古いままになります。それを防ぎます。
    証明書の PDF は対象外です。
    """
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


@app.route("/healthz")
def healthz():
    """起こしておくための軽い入口。DB には触らない。"""
    return {"ok": True}, 200


@app.route("/api/status")
def status():
    if not db_ready():
        return jsonify({"ready": False, "rows": 0, "dogs": 0})
    with db() as con:
        rows = con.execute("SELECT COUNT(*) c FROM cacib").fetchone()["c"]
        dogs = con.execute("SELECT COUNT(DISTINCT name_uc) c FROM cacib").fetchone()["c"]
        years = con.execute(
            "SELECT MIN(year) a, MAX(year) b FROM cacib").fetchone()
        countries = con.execute(
            "SELECT COUNT(DISTINCT country) c FROM cacib").fetchone()["c"]
    return jsonify({
        "ready": True, "rows": rows, "dogs": dogs,
        "countries": countries,
        "year_from": years["a"], "year_to": years["b"],
    })


def _like_escape(word):
    """LIKE のワイルドカード（% _ \\）を、ただの文字として扱わせる。"""
    return word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@app.route("/api/search")
def api_search():
    name = (request.args.get("name") or "").strip()
    if len(name) < 2:
        return jsonify({"rows": [], "message": "2文字以上で検索してください"})
    if not db_ready():
        return jsonify({"rows": [], "message": "データがまだ入っていません"})

    # 空白で区切った語を「すべて含む」で探します。
    # 「SIRIUS BLACK GENE」で SIRIUS BLACK JP APPLAUSE GENE に当たるようにするためです。
    # 語の順番は問いません。語が 1 つなら、これまでと同じ部分一致です。
    words = [w for w in re.split(r"\s+", name.upper()) if w]
    where = " AND ".join(["name_uc LIKE ? ESCAPE '\\'"] * len(words))
    params = ["%" + _like_escape(w) + "%" for w in words]

    with db() as con:
        cur = con.execute(
            """SELECT name, breed, sex, show_date, country, city, period, grp, year
               FROM cacib
               WHERE """ + where + """
               ORDER BY substr(year,1,4), show_date
               LIMIT 500""",
            params,
        )
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            d["breed_src"] = d.get("breed")      # FCI が返した原語名
            en, wt, known = breed_info(d.get("breed"))
            d["breed"] = en                        # 画面に出す英語名
            d["wt"] = wt                           # ワーキング・トライアル対象か
            d["breed_known"] = known               # 犬種表に在るか
            rows.append(d)

    return jsonify({"rows": rows, "message": ""})


@app.route("/api/certificate")
def api_certificate():
    """FCI から証明書 PDF を取ってきて、そのまま返す"""
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0]
    now = time.time()
    if now - _last_hit.get(ip, 0) < RATE_SECONDS:
        wait = int(RATE_SECONDS - (now - _last_hit.get(ip, 0)))
        return jsonify({"error": "混み合っています。%d 秒ほどお待ちください。" % wait}), 429
    _last_hit[ip] = now

    need = ["year", "country", "city", "date", "group", "name"]
    args = {k: (request.args.get(k) or "").strip() for k in need}
    missing = [k for k in need if not args[k]]
    if missing:
        return jsonify({"error": "情報が足りません: " + ", ".join(missing)}), 400

    try:
        pdf, reason = fetch_certificate(
            args["year"], args["country"], args["city"],
            args["date"], args["group"], args["name"],
        )
    except FciError as e:
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        return jsonify({"error": "FCI のページに接続できませんでした（%s）" % e}), 502

    if pdf is None:
        return jsonify({"error": reason}), 404

    safe = re.sub(r"[^A-Za-z0-9]+", "_", args["name"]).strip("_") or "CACIB"
    fname = "CACIB_%s_%s.pdf" % (safe, args["date"].replace("/", "-"))
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True, download_name=fname)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
