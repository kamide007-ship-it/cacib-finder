"""
crawler.py
FCI の CACIB 結果を集めて、検索用のデータベース（cacib.db）を作ります。

FCI のサイトには「犬名で探す」機能がありません。
年 → 国 → 都市 → 会期 → グループ と順にたどる形だけです。
そこで、この順路を機械でたどって、全部の行を手元に貯めます。

使い方の例：

  # イタリアと日本の 2026 年、第9グループだけ集める
  python crawler.py --years 2026 --countries ITALY JAPAN --groups 9

  # 2025年と2026年、全部の国、全部のグループ（時間がかかります）
  python crawler.py --years 2025 2026

  # 途中で止めても、もう一度同じコマンドで続きから進みます
"""

import argparse
import sqlite3
import sys
import time

from fci_client import FciSession, FciError

DB_PATH = "cacib.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cacib (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  name      TEXT NOT NULL,
  name_uc   TEXT NOT NULL,
  breed     TEXT,
  sex       TEXT,
  show_date TEXT,
  country   TEXT,
  city      TEXT,
  period    TEXT,
  grp       TEXT,
  year      TEXT,
  UNIQUE(name_uc, show_date, country, city)
);
CREATE INDEX IF NOT EXISTS idx_name_uc ON cacib(name_uc);

CREATE TABLE IF NOT EXISTS done (
  key TEXT PRIMARY KEY,
  rows INTEGER,
  at   TEXT
);
"""


def db_open(path=DB_PATH):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.commit()
    return con


def already_done(con, key):
    cur = con.execute("SELECT 1 FROM done WHERE key = ?", (key,))
    return cur.fetchone() is not None


def mark_done(con, key, n):
    con.execute(
        "INSERT OR REPLACE INTO done(key, rows, at) VALUES(?,?,datetime('now'))",
        (key, n),
    )
    con.commit()


def save_rows(con, rows, country, city, period, grp, year):
    saved = 0
    for r in rows:
        try:
            con.execute(
                """INSERT OR IGNORE INTO cacib
                   (name, name_uc, breed, sex, show_date, country, city, period, grp, year)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (r["name"], r["name"].upper(), r["breed"], r["sex"], r["date"],
                 country, city, period, grp, year),
            )
            saved += 1
        except sqlite3.Error as e:
            print("    保存に失敗:", e, file=sys.stderr)
    con.commit()
    return saved


def crawl(years=None, countries=None, groups=None, pause=1.2, db_path=DB_PATH):
    con = db_open(db_path)
    total = 0

    probe = FciSession().open()
    all_years = [t for t, _ in probe.years() if t.isdigit()]
    target_years = [y for y in all_years if (not years or y in years)]
    if not target_years:
        print("対象の年がありません。--years を確認してください。")
        return 0

    print("対象の年:", ", ".join(target_years))

    for year in target_years:
        s = FciSession().open()
        s.select_year(year)
        year_countries = [t for t, _ in s.countries()]
        targets = [c for c in year_countries if (not countries or c.upper() in
                                                 [x.upper() for x in countries])]
        print("\n== %s年 / 対象国 %d か国 ==" % (year, len(targets)))

        for country in targets:
            try:
                s = FciSession().open()
                s.select_year(year)
                s.select_country(country)
                cities = [t for t, _ in s.cities()]
            except (FciError, Exception) as e:
                print("  %s: 国の読み込みに失敗 (%s)" % (country, e))
                continue

            print("  %s … %d 都市" % (country, len(cities)))

            for city in cities:
                try:
                    s = FciSession().open()
                    s.select_year(year)
                    s.select_country(country)
                    s.select_city(city)
                    periods = [t for t, _ in s.dates()]
                except Exception as e:
                    print("    %s: 会期の読み込みに失敗 (%s)" % (city, e))
                    continue

                for period in periods:
                    try:
                        s = FciSession().open()
                        s.select_year(year)
                        s.select_country(country)
                        s.select_city(city)
                        s.select_date(period)
                        grp_list = [t for t, _ in s.groups()
                                    if t.strip().isdigit()]
                    except Exception as e:
                        print("    %s %s: 読み込みに失敗 (%s)" % (city, period, e))
                        continue

                    use_groups = [g for g in grp_list
                                  if (not groups or g in [str(x) for x in groups])]

                    for grp in use_groups:
                        key = "|".join([year, country, city, period, grp])
                        if already_done(con, key):
                            continue
                        try:
                            s.select_group(grp)
                            rows = s.rows()
                        except Exception as e:
                            print("      G%s: 失敗 (%s)" % (grp, e))
                            continue

                        n = save_rows(con, rows, country, city, period, grp, year)
                        total += n
                        mark_done(con, key, n)
                        print("      %s %s G%s → %d 件" % (city, period, grp, n))
                        time.sleep(pause)

    print("\n合計 %d 件を保存しました（%s）" % (total, db_path))
    return total


def main():
    p = argparse.ArgumentParser(description="FCI の CACIB 結果を集めます")
    p.add_argument("--years", nargs="*", help="例: 2025 2026")
    p.add_argument("--countries", nargs="*", help="例: ITALY JAPAN")
    p.add_argument("--groups", nargs="*", help="例: 9")
    p.add_argument("--pause", type=float, default=1.2,
                   help="1回ごとの待ち時間（秒）。相手のサーバーに負担をかけないため")
    p.add_argument("--db", default=DB_PATH)
    a = p.parse_args()
    crawl(years=a.years, countries=a.countries, groups=a.groups,
          pause=a.pause, db_path=a.db)


if __name__ == "__main__":
    main()
