"""過去シーズンでのPO確率の答え合わせ(バックテスト)。
  使い方:  python3 tests/backtest.py                       (batch/aggregate.py を読み込む)
           python3 tests/backtest.py --weeks 6,10,13 --rating-sd 3,4,5,6 --sims 2000
           python3 tests/backtest.py --file games.csv       (ダウンロード済みのCSVを使う場合)

やること: 各シーズンの「第W週終了時点」で、その時点までの結果だけを使ってPO確率を計算し、
  実際にプレーオフへ進んだチームと比べる(Brierスコア、確率帯ごとの的中率)。
  AWSのリソースは使わない。標準ライブラリのみ。

  もう1つの使い方(シード順の答え合わせ):
           python3 tests/backtest.py --check-seeding
    各シーズンの「レギュラーシーズン終了時点」で、公式のタイブレーカー(aggregate.py の official_ranking)が
    決めたシード順から、ワイルドカードラウンドの対戦カード(2位対7位、3位対6位、4位対5位)を作り、
    実際の対戦カードと比べる。一致しなければ、順位決定のどこかが公式と違う。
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

URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
# 旧チーム略称 -> 現在の略称(CSVに旧略称が含まれる場合の保険)
ALIAS = {"OAK": "LV", "SD": "LAC", "STL": "LA", "LAR": "LA"}
POST_TYPES = {"WC", "DIV", "CON", "SB"}
BINS = [0, 0.01, 0.05, 0.2, 0.5, 0.8, 0.95, 0.99, 1.0001]


def load(path):
    if path:
        text = open(path, encoding="utf-8").read()
    else:
        req = urllib.request.Request(URL, headers={"User-Agent": "nfl-backtest/1.0"})
        text = urllib.request.urlopen(req, timeout=60).read().decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(text)))
    for r in rows:
        for k in ("away_team", "home_team"):
            r[k] = ALIAS.get(r.get(k), r.get(k))
    return rows


def prepare(rows, season, week):
    """第week週までを「終了済み」、それ以降を「未実施」にしたrowsと、実際のPO進出チームを返す。"""
    cut = []
    for r in rows:
        if r["game_type"] != "REG":
            continue
        w = A.parse_int(r["week"]) or 0
        if w > week:
            r = dict(r, away_score="NA", home_score="NA")
        cut.append(r)
    return cut


def run(rows_by_season, truth, seasons, weeks, rating_sd, home_adv, game_sd, sims):
    preds = []   # (予測確率, 実際に進出したか)
    for season in seasons:
        wc = 2 if season <= 2019 else 3          # 2019年以前はPO 6枠
        for week in weeks:
            cut = prepare(rows_by_season[season], season, week)
            games, standings = A.compute_standings(cut, season)
            remaining = A.compute_remaining(cut, season)
            if len(standings) != 32 or not games:
                continue
            pairs = [(g["away_team"], g["home_team"]) for g in remaining]
            res = A.simulate_playoffs(standings, games, pairs, n=sims, home_adv=home_adv,
                                      game_sd=game_sd, rating_sd=rating_sd, seed=season * 100 + week,
                                      wildcards=wc)
            for s in standings:
                preds.append((res[s["team"]]["po_prob"], 1 if s["team"] in truth[season] else 0))
    return preds


def brier(preds):
    return sum((p - y) ** 2 for p, y in preds) / len(preds)


def calibration(preds):
    print("  予測確率の帯    件数   予測の平均   実際の進出率")
    for lo, hi in zip(BINS, BINS[1:]):
        grp = [(p, y) for p, y in preds if lo <= p < hi]
        if not grp:
            continue
        label = f"{lo:>4.0%} 〜 {min(hi, 1.0):>4.0%}"
        print(f"  {label}   {len(grp):5d}   {sum(p for p, _ in grp) / len(grp):9.1%}   {sum(y for _, y in grp) / len(grp):9.1%}")


def check_seeding(rows_by_season, seasons):
    """公式タイブレーカーのシード順が、実際のワイルドカードラウンドの対戦カードと合うかを確認する。"""
    ok = bad = 0
    for season in seasons:
        reg = [r for r in rows_by_season[season] if r["game_type"] == "REG"]
        wc_games = [r for r in rows_by_season[season] if r["game_type"] == "WC"]
        games, standings = A.compute_standings(reg, season)
        if len(standings) != 32 or not wc_games:
            continue
        rk = A.official_ranking(standings, games)
        n_wc = 3 if season >= 2020 else 2                         # ワイルドカード枠 (2020年から7枠)
        pairs = [(2, 7), (3, 6), (4, 5)] if season >= 2020 else [(3, 6), (4, 5)]
        actual = {frozenset([r["home_team"], r["away_team"]]) for r in wc_games}
        for conf in ("AFC", "NFC"):
            seeds = rk[conf]["winners"] + rk[conf]["rest"][:n_wc]    # シード1〜
            conf_teams = {s["team"] for s in standings if s["conference"] == conf}
            predicted = {frozenset([seeds[a - 1], seeds[b - 1]]) for a, b in pairs}
            actual_conf = {p for p in actual if p <= conf_teams}
            if predicted == actual_conf:
                ok += 1
            else:
                bad += 1
                print(f"  不一致 {season} {conf}: 予想 {sorted(tuple(sorted(p)) for p in predicted)}")
                print(f"{'':16}実際 {sorted(tuple(sorted(p)) for p in actual_conf)}")
                print(f"{'':16}公式ルールで計算したシード順: {seeds}")
    print(f"\nワイルドカードの対戦カードが一致: {ok} / {ok + bad} (シーズン × カンファレンス)")
    print("不一致があれば、そのシーズンの該当チームの成績を教えてください(未実装の手順が原因のこともあります)。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-seeding", action="store_true")
    ap.add_argument("--file")
    ap.add_argument("--weeks", default="6,10,13")
    ap.add_argument("--rating-sd", default="3,4,5,6")
    ap.add_argument("--home-adv", type=float, default=2.0)
    ap.add_argument("--game-sd", type=float, default=13.5)
    ap.add_argument("--sims", type=int, default=2000)
    ap.add_argument("--first", type=int, default=2006)
    ap.add_argument("--last", type=int, default=2025)
    args = ap.parse_args()

    rows = load(args.file)
    rows_by_season, truth = {}, {}
    for r in rows:
        s = A.parse_int(r.get("season"))
        if s is None:
            continue
        rows_by_season.setdefault(s, []).append(r)
        if r["game_type"] in POST_TYPES:
            truth.setdefault(s, set()).update([r["away_team"], r["home_team"]])
    seasons = [s for s in range(args.first, args.last + 1) if s in truth and len(truth[s]) >= 12]
    if args.check_seeding:
        check_seeding(rows_by_season, seasons)
        return
    weeks = [int(x) for x in args.weeks.split(",")]
    print(f"対象シーズン: {seasons[0]}〜{seasons[-1]}({len(seasons)}シーズン) / 時点: 第{weeks}週終了 / 各{args.sims}回")

    base = sum(len(truth[s]) for s in seasons) / (32 * len(seasons))
    print(f"PO進出チームの割合(全体): {base:.1%}  -> 何も知らない予測のBrierスコア: {base * (1 - base):.4f}\n")

    results = {}
    t0 = time.time()
    for sd in [float(x) for x in args.rating_sd.split(",")]:
        preds = run(rows_by_season, truth, seasons, weeks, sd, args.home_adv, args.game_sd, args.sims)
        results[sd] = preds
        print(f"RATING_SD={sd:<4g} Brier={brier(preds):.4f}  (件数 {len(preds)}, {time.time() - t0:.0f}秒経過)")

    best = min(results, key=lambda k: brier(results[k]))
    print(f"\nBrierが最小(=最も当たっている) RATING_SD = {best:g}")
    for sd in sorted({best, 4.0} & set(results)):
        print(f"\n【確率の答え合わせ RATING_SD={sd:g}】")
        calibration(results[sd])
    print("\n読み方: 「予測の平均」と「実際の進出率」が近ければ正しい。実際のほうが高いと、予測は極端すぎる(自信過剰)。")


if __name__ == "__main__":
    main()
