"""確定判定(z/y/x/e)を、過去シーズンの実データで答え合わせするスクリプト。

各シーズンの各週の時点で判定し、シーズン終了時の実際の結果と比べる。
  - 誤判定: 「確定」と出たのに、実際にはそうならなかった(0件であるべき)
  - 何週目に確定が出たか(早いほど良い)
最後に、今季(--current)の現時点の判定を表示する。
誤判定が1件でもあるか、検証できた試合データが無ければ、終了コード1で終わる(CIで失敗として扱うため)。

使い方(どのフォルダからでも実行できる。batch/aggregate.py を読み込む):
  python3 tests/validate_clinch.py                      # nflverse から games.csv を取得して 2012〜2025 を検証
  python3 tests/validate_clinch.py --file games.csv     # 手元の games.csv を使う
  python3 tests/validate_clinch.py --seasons 2023 2025 --from-week 12
"""
import argparse
import csv
import io
import time
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "batch"))
import aggregate as A  # noqa: E402


def load_rows(path):
    if path:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    with urllib.request.urlopen(A.DATA_URL, timeout=60) as r:
        return list(csv.DictReader(io.StringIO(r.read().decode("utf-8"))))


def season_rows(rows, season):
    return [r for r in rows if A.parse_int(r.get("season")) == season and r.get("game_type") == "REG"]


def cut_at_week(rows, week):
    """week より後の試合を「未実施」にした行を返す。"""
    out = []
    for r in rows:
        if (A.parse_int(r.get("week")) or 0) > week:
            r = dict(r, away_score="", home_score="")
        out.append(r)
    return out


def truth(rows, season, wildcards):
    games, st = A.compute_standings(rows, season)
    rk = A.official_ranking(st, games)
    made, winners, first = set(), set(), set()
    for conf in ("AFC", "NFC"):
        w = rk[conf]["winners"]                      # 地区優勝(シード順)
        winners |= set(w)
        made |= set(w) | set(rk[conf]["rest"][:wildcards])
        seeds = A.build_picture(st, rk)[conf]["seeds"]
        first |= {x["team"] for x in seeds if x["seed"] == 1}
    return made, winners, first


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", help="games.csv のパス(省略時は nflverse から取得)")
    ap.add_argument("--seasons", nargs=2, type=int, default=[2012, 2025], metavar=("FROM", "TO"))
    ap.add_argument("--from-week", type=int, default=10, help="この週以降の各週で判定する")
    ap.add_argument("--current", type=int, default=A.SEASON, help="最後に現時点の判定を表示するシーズン")
    args = ap.parse_args()

    rows = load_rows(args.file)
    total_bad, checked, total = 0, 0, {"z": 0, "y": 0, "x": 0, "e": 0}
    t0 = time.time()
    print("season | 誤判定 | 確定が出たチーム数(z/y/x/e) | 最初に出た週の平均 x以上 / e")
    for season in range(args.seasons[0], args.seasons[1] + 1):
        srows = season_rows(rows, season)
        if not srows:
            continue
        wildcards = 3 if season >= 2020 else 2
        last = max(A.parse_int(r.get("week")) or 0 for r in srows)
        made, winners, first = truth(srows, season, wildcards)
        bad = []
        first_week = {}
        for week in range(args.from_week, last):
            cut = cut_at_week(srows, week)
            games, st = A.compute_standings(cut, season)
            rem = A.compute_remaining(cut, season)
            cl = A.compute_clinch(st, games, rem, probs=None, wildcards=wildcards)
            for t, v in cl.items():
                c = v["clinch"]
                if not c:
                    continue
                ok = {"z": t in first, "y": t in winners, "x": t in made, "e": t not in made}[c]
                if c in ("y", "z"):
                    ok = ok and t in made
                if not ok:
                    bad.append(f"W{week} {t}={c}")
                first_week.setdefault((t, "po" if c in "zyx" else "e"), week)
                first_week.setdefault((t, c), week)
        cnt = {k: len({t for (t, kk) in first_week if kk == k}) for k in "zyxe"}
        for k in cnt:
            total[k] += cnt[k]
        po_weeks = [w for (t, k), w in first_week.items() if k == "po"]
        e_weeks = [w for (t, k), w in first_week.items() if k == "e"]
        avg = lambda xs: f"{sum(xs) / len(xs):.1f}" if xs else "-"
        print(f"{season} | {len(bad)} | {cnt['z']}/{cnt['y']}/{cnt['x']}/{cnt['e']} | "
              f"W{avg(po_weeks)} / W{avg(e_weeks)}  (最終週 W{last})")
        for b in bad:
            print("   誤判定:", b)
        total_bad += len(bad)
        checked += 1
    print(f"合計の誤判定: {total_bad} 件 / {checked} シーズン ({time.time() - t0:.0f}秒)")

    # 今季の現時点
    srows = season_rows(rows, args.current)
    if srows:
        games, st = A.compute_standings(srows, args.current)
        rem = A.compute_remaining(srows, args.current)
        cl = A.compute_clinch(st, games, rem, probs=None)
        print(f"\n{args.current} 現時点(残り {len(rem)} 試合)の判定:")
        by = {s["team"]: s for s in st}
        for conf in ("AFC", "NFC"):
            for t in sorted((t for t in cl if by[t]["conference"] == conf),
                            key=lambda t: (by[t]["division"], -by[t]["pct"])):
                v, s = cl[t], by[t]
                rec = f"{s['wins']}-{s['losses']}" + (f"-{s['ties']}" if s["ties"] else "")
                print(f"  {conf} {s['division']:<5} {t:<4} {rec:<7} 判定={v['clinch'] or '-':<2} "
                      f"地区優勝まで={v['magic_div']}  PO確定まで={v['magic_po']}")

    if checked == 0:
        print("検証できるシーズンがありませんでした")
        return 1
    return 1 if total_bad else 0


if __name__ == "__main__":
    sys.exit(main())
