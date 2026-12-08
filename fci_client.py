"""
fci_client.py
FCI の CACIB 結果ページ（https://www.fci.be/en/Results/IB.aspx）とやり取りする部品。

このページは ASP.NET WebForms という古い仕組みで作られています。
プルダウンを変えるたびに、ページ全体をサーバーへ送り返しています（ポストバック）。
そのため、ただ URL を叩くだけでは結果が取れません。
次の 3 つの隠しデータを毎回持ち回る必要があります。

  __VIEWSTATE            ページの状態
  __VIEWSTATEGENERATOR   ページの識別子
  __EVENTVALIDATION      不正操作を防ぐ検査値

FciSession クラスが、この持ち回りを自動でやります。
"""

import re
import time
import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.fci.be/en/Results/IB.aspx"

# プルダウンの ASP.NET 上の名前
F_YEAR    = "ctl00$ContentPlaceHolder1$AnneeDropDownList"
F_COUNTRY = "ctl00$ContentPlaceHolder1$PaysDropDownList"
F_CITY    = "ctl00$ContentPlaceHolder1$VilleDropDownList"
F_DATE    = "ctl00$ContentPlaceHolder1$DateDropDownList"
F_GROUP   = "ctl00$ContentPlaceHolder1$GroupeDropDownList"

# プルダウンの HTML 上の id（name とは書き方が違う）
ID_YEAR    = "ContentPlaceHolder1_AnneeDropDownList"
ID_COUNTRY = "ContentPlaceHolder1_PaysDropDownList"
ID_CITY    = "ContentPlaceHolder1_VilleDropDownList"
ID_DATE    = "ContentPlaceHolder1_DateDropDownList"
ID_GROUP   = "ContentPlaceHolder1_GroupeDropDownList"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)


class FciError(Exception):
    """FCI 側とのやり取りで起きた問題"""
    pass


class FciSession:
    """
    FCI の結果ページ 1 セッション分。

    使い方の流れ：
        s = FciSession()
        s.open()                       # 最初のページを開く
        s.select_year("2026")
        s.select_country("ITALY")
        s.select_city("BOLOGNA")
        s.select_date("6/3/2026-6/6/2026")
        s.select_group("9")
        rows = s.rows()                # 結果の一覧
        pdf  = s.certificate_pdf(rows[0]["postback"])
    """

    # 一時的な通信の失敗。やり直せば通ることが多い。
    RETRY_ON = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    )

    def __init__(self, timeout=40, retries=4, backoff=5):
        self.retries = retries
        self.backoff = backoff
        self.http = requests.Session()
        self.http.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        })
        self.timeout = timeout
        self.soup = None          # 今表示されているページ
        self.last_html = ""

    def _send(self, method, **kw):
        """FCI へ 1 回送る。つながらないときは間を置いてやり直す。

        相手が落ちている・混んでいる（接続切れ、タイムアウト、5xx）場合だけ
        やり直す。404 や 400 はやり直しても同じなので、そのまま投げる。
        """
        last = None
        for attempt in range(self.retries):
            try:
                res = self.http.request(method, BASE_URL, timeout=self.timeout, **kw)
            except self.RETRY_ON as e:
                last = e
            else:
                if res.status_code < 500:
                    res.raise_for_status()
                    return res
                last = requests.exceptions.HTTPError("HTTP %d" % res.status_code)
            if attempt < self.retries - 1:
                wait = self.backoff * (2 ** attempt)
                print("    通信に失敗 (%d/%d) %s … %d秒待ってやり直します"
                      % (attempt + 1, self.retries, type(last).__name__, wait),
                      flush=True)
                time.sleep(wait)
        raise last

    # ------------------------------------------------------------------
    # 内部処理
    # ------------------------------------------------------------------

    def _hidden_fields(self):
        """ページの中の隠しデータをすべて集める"""
        if self.soup is None:
            raise FciError("先に open() を呼んでください")
        data = {}
        for inp in self.soup.select("input[type=hidden]"):
            name = inp.get("name")
            if name:
                data[name] = inp.get("value", "")
        return data

    def _current_selections(self):
        """今プルダウンで選ばれている値を集める（そのまま送り返すため）"""
        data = {}
        for field, el_id in (
            (F_YEAR, ID_YEAR), (F_COUNTRY, ID_COUNTRY),
            (F_CITY, ID_CITY), (F_DATE, ID_DATE), (F_GROUP, ID_GROUP),
        ):
            sel = self.soup.find("select", id=el_id)
            if sel is None:
                continue
            chosen = sel.find("option", selected=True)
            if chosen is None:
                chosen = sel.find("option")
            if chosen is not None:
                data[field] = chosen.get("value", "")
        return data

    def _post(self, event_target, overrides=None, expect_pdf=False):
        """
        ポストバックを 1 回送る。
        event_target … 操作した部品の名前
        overrides    … 今回変更する値
        """
        payload = self._hidden_fields()
        payload.update(self._current_selections())
        payload["__EVENTTARGET"] = event_target
        payload["__EVENTARGUMENT"] = ""
        if overrides:
            payload.update(overrides)

        res = self._send("POST", data=payload, headers={"Referer": BASE_URL})

        ctype = res.headers.get("Content-Type", "")
        if expect_pdf:
            # PDF が返ってくるはず
            if "pdf" in ctype.lower() or res.content[:5] == b"%PDF-":
                return res.content
            raise FciError("PDF が返りませんでした（Content-Type: %s）" % ctype)

        self.last_html = res.text
        self.soup = BeautifulSoup(res.text, "html.parser")
        return None

    @staticmethod
    def _options(sel):
        """プルダウンの選択肢を [(表示文字, 送る値), ...] で返す"""
        out = []
        if sel is None:
            return out
        for op in sel.find_all("option"):
            text = op.get_text(strip=True)
            value = op.get("value", "")
            if text in ("", "-", "- "):
                continue
            out.append((text, value))
        return out

    def _value_for(self, el_id, label):
        """表示文字から、送るべき値を探す"""
        sel = self.soup.find("select", id=el_id)
        for text, value in self._options(sel):
            if text.strip().upper() == str(label).strip().upper():
                return value
        raise FciError("選択肢が見つかりません: %s（%s）" % (label, el_id))

    # ------------------------------------------------------------------
    # 外から使う処理
    # ------------------------------------------------------------------

    def open(self):
        res = self._send("GET")
        self.last_html = res.text
        self.soup = BeautifulSoup(res.text, "html.parser")
        return self

    def years(self):
        return self._options(self.soup.find("select", id=ID_YEAR))

    def countries(self):
        return self._options(self.soup.find("select", id=ID_COUNTRY))

    def cities(self):
        return self._options(self.soup.find("select", id=ID_CITY))

    def dates(self):
        return self._options(self.soup.find("select", id=ID_DATE))

    def groups(self):
        return self._options(self.soup.find("select", id=ID_GROUP))

    def select_year(self, label):
        self._post(F_YEAR, {F_YEAR: self._value_for(ID_YEAR, label)})
        return self

    def select_country(self, label):
        self._post(F_COUNTRY, {F_COUNTRY: self._value_for(ID_COUNTRY, label)})
        return self

    def select_city(self, label):
        self._post(F_CITY, {F_CITY: self._value_for(ID_CITY, label)})
        return self

    def select_date(self, label):
        self._post(F_DATE, {F_DATE: self._value_for(ID_DATE, label)})
        return self

    def select_group(self, label):
        self._post(F_GROUP, {F_GROUP: self._value_for(ID_GROUP, label)})
        return self

    def rows(self):
        """
        今表示されている結果の一覧を取り出す。
        1 行 = 1 頭の CACIB。
        postback には、証明書 PDF を取るためのボタン名が入る。
        """
        out = []
        table = self.soup.find("table", id=re.compile("CertificatsGridView"))
        if table is None:
            return out

        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            breed = tds[0].get_text(strip=True)
            name  = tds[1].get_text(strip=True)
            sex   = tds[2].get_text(strip=True)
            date  = tds[3].get_text(strip=True)
            if not name or not re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", date):
                continue

            postback = None
            link = tr.find("a", href=re.compile("PdfLinkButton"))
            if link is not None:
                m = re.search(r"__doPostBack\('([^']+)'", link.get("href", ""))
                if m:
                    postback = m.group(1)

            out.append({
                "breed": breed,
                "name": name,
                "sex": sex,
                "date": date,
                "postback": postback,
            })
        return out

    def certificate_pdf(self, postback_target):
        """証明書 PDF のバイト列を返す"""
        if not postback_target:
            raise FciError("証明書ボタンが見つかりません")
        return self._post(postback_target, expect_pdf=True)


def fetch_certificate(year, country, city, date, group, dog_name):
    """
    1 頭分の証明書 PDF をまとめて取る。
    見つからなければ (None, 理由) を返す。
    """
    s = FciSession().open()
    s.select_year(year)
    s.select_country(country)
    s.select_city(city)
    s.select_date(date)
    s.select_group(group)

    target_name = dog_name.strip().upper()
    for row in s.rows():
        if row["name"].strip().upper() == target_name:
            return s.certificate_pdf(row["postback"]), None
    return None, "この条件の一覧に %s が見つかりませんでした" % dog_name
