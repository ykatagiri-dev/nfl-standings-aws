"""NFL順位表アプリ: 集計バッチ(ECS/Fargateのコンテナで実行)
公開データ(nflverse games.csv)を取得し、次の4つをDynamoDBに保存する。
  1. 試合結果と順位表
  2. PO進出確率・地区優勝確率    (対戦相手補正済みの得失点差レーティングで、残り試合を N 回シミュレーション)
  3. Playoff Picture             (現時点の1〜7シード + その次の2チーム)
  4. 未実施の試合一覧            (SK=SCHEDULE#ALL。予想点差・予想勝率つき。チーム詳細の「今後の試合」用)
標準ライブラリ + boto3 のみ。

環境変数(すべて任意。未設定なら下記デフォルト):
  TABLE_NAME    DynamoDBテーブル名            (dynamodb-iss-nfl-standings)
  SEASON        対象シーズン                  (2026)
  DATA_URL      games.csv のURL
  SIMULATIONS   シミュレーション回数          (10000)
  HOME_ADV      ホーム有利(点)               (2.0)
  GAME_SD       1試合の得失点差の標準偏差    (13.5)
  RATING_SD     チーム実力の標準偏差(点)     (4.0。小さいほど極端な確率になりにくい)
  SIM_SEED      乱数シード(再現したい時だけ)  (未設定ならランダム)
  SIM_TIEBREAK  シミュレーション内の順位の決め方 (official=公式タイブレーク / simple=勝率→得失点差→乱数。既定 official)
"""
import csv
import io
import itertools
import math
import os
import random
import urllib.request
from fractions import Fraction
from datetime import datetime, timezone
from decimal import Decimal

TABLE_NAME = os.environ.get("TABLE_NAME", "dynamodb-iss-nfl-standings")
SEASON = int(os.environ.get("SEASON", "2026"))
DATA_URL = os.environ.get(
    "DATA_URL",
    "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv",
)
SIMULATIONS = int(os.environ.get("SIMULATIONS", "10000"))
HOME_ADV = float(os.environ.get("HOME_ADV", "2.0"))      # ホーム有利(点)
GAME_SD = float(os.environ.get("GAME_SD", "13.5"))       # 1試合の得失点差のばらつき(点)
RATING_SD = float(os.environ.get("RATING_SD", "4.0"))    # チーム実力のばらつき(点)。小さいほど5割寄りに引き戻す
SIM_SEED = os.environ.get("SIM_SEED")  # 未設定なら None
SIM_TIEBREAK = os.environ.get("SIM_TIEBREAK", "official")

# チーム略称 -> (カンファレンス, 地区)
TEAMS = {
    "BUF": ("AFC", "East"), "MIA": ("AFC", "East"), "NE": ("AFC", "East"), "NYJ": ("AFC", "East"),
    "BAL": ("AFC", "North"), "CIN": ("AFC", "North"), "CLE": ("AFC", "North"), "PIT": ("AFC", "North"),
    "HOU": ("AFC", "South"), "IND": ("AFC", "South"), "JAX": ("AFC", "South"), "TEN": ("AFC", "South"),
    "DEN": ("AFC", "West"), "KC": ("AFC", "West"), "LAC": ("AFC", "West"), "LV": ("AFC", "West"),
    "DAL": ("NFC", "East"), "NYG": ("NFC", "East"), "PHI": ("NFC", "East"), "WAS": ("NFC", "East"),
    "CHI": ("NFC", "North"), "DET": ("NFC", "North"), "GB": ("NFC", "North"), "MIN": ("NFC", "North"),
    "ATL": ("NFC", "South"), "CAR": ("NFC", "South"), "NO": ("NFC", "South"), "TB": ("NFC", "South"),
    "ARI": ("NFC", "West"), "LA": ("NFC", "West"), "SEA": ("NFC", "West"), "SF": ("NFC", "West"),
}

# 本拠地を移したチームの旧略称 -> 現在の略称(過去シーズンのデータを読むため)
TEAM_ALIASES = {"SD": "LAC", "STL": "LA", "OAK": "LV"}


def team_code(code):
    return TEAM_ALIASES.get(code, code)


def fetch_rows():
    req = urllib.request.Request(DATA_URL, headers={"User-Agent": "nfl-app-learning/1.0"})
    with urllib.request.urlopen(req, timeout=30) as res:
        text = res.read().decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def parse_int(value):
    """空文字・NA(未実施の試合)は None。"""
    if value is None:
        return None
    value = value.strip()
    if value in ("", "NA"):
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def compute_standings(rows, season):
    """rows(CSVの行のリスト)から、終了済みのレギュラーシーズンの試合と順位表を作る。
    返り値: (games, standings)  どちらもdictのリスト。DynamoDBには依存しない。"""
    def new_entry(team, conf, div):
        return {"team": team, "conference": conf, "division": div,
                "wins": 0, "losses": 0, "ties": 0, "pf": 0, "pa": 0,
                "div_wins": 0, "div_losses": 0, "div_ties": 0,       # 地区内の成績
                "conf_wins": 0, "conf_losses": 0, "conf_ties": 0}    # カンファレンス内の成績(地区内を含む)

    standings = {}
    for team, (conf, div) in TEAMS.items():
        standings[team] = new_entry(team, conf, div)

    games = []
    for r in rows:
        if parse_int(r.get("season")) != season or r.get("game_type") != "REG":
            continue
        away, home = team_code(r.get("away_team")), team_code(r.get("home_team"))
        a_score, h_score = parse_int(r.get("away_score")), parse_int(r.get("home_score"))
        if not away or not home or a_score is None or h_score is None:
            continue  # 未実施の試合はスキップ

        week = parse_int(r.get("week")) or 0
        games.append({
            "game_id": r.get("game_id") or f"{season}_{week:02d}_{away}_{home}",
            "week": week, "gameday": r.get("gameday") or "",
            "away_team": away, "away_score": a_score,
            "home_team": home, "home_score": h_score,
        })

        conf_a, div_a = TEAMS.get(away, ("?", "?"))
        conf_h, div_h = TEAMS.get(home, ("?", "?"))
        same_conf = conf_a == conf_h and conf_a != "?"
        same_div = same_conf and div_a == div_h

        for team, pf, pa in ((away, a_score, h_score), (home, h_score, a_score)):
            s = standings.setdefault(team, new_entry(team, "?", "?"))
            s["pf"] += pf
            s["pa"] += pa
            key = "wins" if pf > pa else "losses" if pf < pa else "ties"
            s[key] += 1
            if same_conf:
                s["conf_" + key] += 1
            if same_div:
                s["div_" + key] += 1

    result = []
    for s in standings.values():
        gp = s["wins"] + s["losses"] + s["ties"]
        s["pct"] = round((s["wins"] + 0.5 * s["ties"]) / gp, 4) if gp else 0.0
        s["diff"] = s["pf"] - s["pa"]
        result.append(s)
    # 簡易タイブレーカー: 勝率 -> 得失点差
    result.sort(key=lambda x: (x["conference"], x["division"], -x["pct"], -x["diff"]))
    games.sort(key=lambda g: (g["week"], g["game_id"]))
    return games, result


def compute_remaining(rows, season):
    """未実施のレギュラーシーズンの試合を、dictのリストで返す(純粋関数)。
    各要素: {game_id, week, gameday, away_team, home_team}"""
    remaining = []
    for r in rows:
        if parse_int(r.get("season")) != season or r.get("game_type") != "REG":
            continue
        away, home = team_code(r.get("away_team")), team_code(r.get("home_team"))
        if not away or not home or away not in TEAMS or home not in TEAMS:
            continue
        if parse_int(r.get("away_score")) is None or parse_int(r.get("home_score")) is None:
            week = parse_int(r.get("week")) or 0
            remaining.append({
                "game_id": r.get("game_id") or f"{season}_{week:02d}_{away}_{home}",
                "week": week, "gameday": r.get("gameday") or "",
                "away_team": away, "home_team": home,
            })
    remaining.sort(key=lambda g: (g["week"], g["game_id"]))
    return remaining


# ---- 公式タイブレーカーによる順位づけ -----------------------------------------
# NFLの公式ルールに沿って、同じ勝率のチームの順位を決める。
#   地区内の同率   : 直接対決 -> 地区内成績 -> 共通の対戦相手との成績 -> カンファレンス内成績 -> SoV -> SoS
#   他地区との同率 : 直接対決(3チーム以上は全勝/全敗のみ) -> カンファレンス内成績
#                    -> 共通の対戦相手との成績(4試合以上) -> SoV -> SoS
#   3チーム以上の同率は、最上位が決まったら残りで最初からやり直す。2チームに絞られたら2チーム用の手順の最初に戻る。
#   ワイルドカードでは、同じ地区のチームが並んだ場合、先に地区内のタイブレーカーで1チームに絞る。
#   (注意) SoSより後の手順(得点・失点の順位など)は未実装で、代わりに全試合の得失点差 -> チーム名の順にする。
def _frac(w, l, t):
    gp = w + l + t
    return Fraction(2 * w + t, 2 * gp) if gp else Fraction(0)


def _pct_of(results):
    """results = [(相手, 'W'/'L'/'T', 得点, 失点), ...] の勝率。試合が無ければ None。"""
    if not results:
        return None
    w = sum(1 for r in results if r[1] == "W")
    t = sum(1 for r in results if r[1] == "T")
    return Fraction(2 * w + t, 2 * len(results))


class TieBreaker:
    @classmethod
    def from_parts(cls, info, res):
        """シミュレーション用: 集計済みの成績(info)と、チームごとの試合結果(res)から直接作る(速い)。"""
        tb = cls.__new__(cls)
        tb.info = info
        tb.res = res
        tb.pct = {t: _frac(s["wins"], s["losses"], s["ties"]) for t, s in info.items()}
        return tb

    def __init__(self, standings, games):
        self.info = {s["team"]: s for s in standings}
        self.res = {t: [] for t in self.info}
        for g in games:
            a, h = g["away_team"], g["home_team"]
            if a not in self.res or h not in self.res:
                continue
            for team, opp, pf, pa in ((a, h, g["away_score"], g["home_score"]),
                                      (h, a, g["home_score"], g["away_score"])):
                self.res[team].append((opp, "W" if pf > pa else "L" if pf < pa else "T", pf, pa))
        self.pct = {t: _frac(s["wins"], s["losses"], s["ties"]) for t, s in self.info.items()}

    # --- 各手順(返り値: チーム -> 指標(大きいほど良い)。使えない手順は None) ---
    def _h2h(self, grp):
        m = {}
        for t in grp:
            others = set(grp) - {t}
            m[t] = _pct_of([r for r in self.res[t] if r[0] in others])
        return None if any(v is None for v in m.values()) else m

    def _sweep(self, grp):
        wins, losses = set(), set()
        for t in grp:
            per = [[r[1] for r in self.res[t] if r[0] == o] for o in grp if o != t]
            if all(per) and all(all(x == "W" for x in p) for p in per):
                wins.add(t)
            if all(per) and all(all(x == "L" for x in p) for p in per):
                losses.add(t)
        if wins:
            return {t: 1 if t in wins else 0 for t in grp}
        if losses:
            return {t: -1 if t in losses else 0 for t in grp}
        return None

    def _split(self, prefix):
        def f(grp):
            m = {}
            for t in grp:
                s = self.info[t]
                w, l, tie = s[prefix + "_wins"], s[prefix + "_losses"], s[prefix + "_ties"]
                if w + l + tie == 0:
                    return None
                m[t] = _frac(w, l, tie)
            return m
        return f

    def _common(self, minimum):
        def f(grp):
            common = set.intersection(*[{r[0] for r in self.res[t]} - set(grp) for t in grp])
            if not common:
                return None
            per = {t: [r for r in self.res[t] if r[0] in common] for t in grp}
            if min(len(v) for v in per.values()) < max(minimum, 1):
                return None
            return {t: _pct_of(v) for t, v in per.items()}
        return f

    def _strength(self, opponents):
        gp = sum(self.info[o]["wins"] + self.info[o]["losses"] + self.info[o]["ties"] for o in opponents)
        half = sum(2 * self.info[o]["wins"] + self.info[o]["ties"] for o in opponents)
        return Fraction(half, 2 * gp) if gp else Fraction(0)

    def _sov(self, grp):   # 勝った相手の勝率(Strength of Victory)
        return {t: self._strength([r[0] for r in self.res[t] if r[1] == "W"]) for t in grp}

    def _sos(self, grp):   # 対戦した全相手の勝率(Strength of Schedule)
        return {t: self._strength([r[0] for r in self.res[t]]) for t in grp}

    def _steps(self, mode, n):
        if mode == "div":
            return [self._h2h, self._split("div"), self._common(1), self._split("conf"), self._sov, self._sos]
        first = self._h2h if n == 2 else self._sweep
        return [first, self._split("conf"), self._common(4), self._sov, self._sos]

    def _run(self, grp, mode):
        cur = list(grp)
        while True:
            if len(cur) == 1:
                return cur[0]
            restart = False
            for step in self._steps(mode, len(cur)):
                m = step(cur)
                if m is None:
                    continue
                best = max(m.values())
                keep = [t for t in cur if m[t] == best]
                if len(keep) == len(cur):
                    continue
                cur = keep
                if len(cur) == 1:
                    return cur[0]
                if len(cur) == 2:      # 2チームに絞られたら、2チーム用の手順の最初に戻る
                    restart = True
                    break
            if not restart:
                break
        return self._fallback(cur)

    def _fallback(self, cur):
        # 未実装の手順の代わり: 全試合の得失点差 -> チーム名
        return sorted(cur, key=lambda t: (-sum(r[2] - r[3] for r in self.res[t]), t))[0]

    def pick_first(self, grp, mode):
        """同率のチームの中から、最も上位のチームを1つ選ぶ。"""
        if len(grp) == 1:
            return grp[0]
        if mode == "wc":
            by_div = {}
            for t in grp:
                s = self.info[t]
                by_div.setdefault((s["conference"], s["division"]), []).append(t)
            reps = [self.pick_first(v, "div") for v in by_div.values()]   # 地区ごとに1チームへ
            if any(r is None for r in reps):
                return None
            return reps[0] if len(reps) == 1 else self._run(reps, "wc")
        return self._run(grp, "div")

    def top(self, teams, mode, k):
        """order と同じ並びの、上位 k チームだけを返す(シミュレーション用。下位の並べ替えを省く)。"""
        groups = {}
        for t in teams:
            groups.setdefault(self.pct[t], []).append(t)
        out = []
        for p in sorted(groups, reverse=True):
            grp = sorted(groups[p])
            while grp and len(out) < k:
                first = self.pick_first(grp, mode)
                out.append(first)
                grp.remove(first)
            if len(out) >= k:
                break
        return out

    def order(self, teams, mode):
        """勝率の高い順に並べ、同率のグループはタイブレーカーで並べる(最上位が決まるたびにやり直す)。"""
        groups = {}
        for t in teams:
            groups.setdefault(self.pct[t], []).append(t)
        out = []
        for p in sorted(groups, reverse=True):
            grp = sorted(groups[p])
            while grp:
                first = self.pick_first(grp, mode)
                out.append(first)
                grp.remove(first)
        return out


def official_ranking(standings, games):
    """公式ルールでの順位。返り値:
      {"div_order": {(カンファレンス, 地区): [1位..4位]},
       "AFC": {"winners": [シード1〜4], "rest": [地区首位以外を、ワイルドカードの順位順に]}, "NFC": {...}}"""
    tb = TieBreaker(standings, games)
    out = {"div_order": {}}
    for conf in ("AFC", "NFC"):
        teams = [s["team"] for s in standings if s["conference"] == conf]
        winners = []
        for div in sorted({tb.info[t]["division"] for t in teams}):
            order = tb.order([t for t in teams if tb.info[t]["division"] == div], "div")
            out["div_order"][(conf, div)] = order
            winners.append(order[0])
        out[conf] = {"winners": tb.order(winners, "wc"),
                     "rest": tb.order([t for t in teams if t not in winners], "wc")}
    return out


# ---- Playoff Picture --------------------------------------------------------
def _key(t):
    """順位の並べ方(簡易): 勝率 -> 得失点差 -> tb(同率なら乱数/チーム名)。"""
    return (-t["pct"], -t["diff"], t["tb"])


def pick_seeds(teams):
    """1カンファレンス(16チーム)から、(地区首位4チーム=1〜4位, 残りの勝率順リスト) を返す。
    5〜7位 = 残りの先頭3チーム。8位以下は「あと一歩」の候補。"""
    by_div = {}
    for t in teams:
        by_div.setdefault(t["division"], []).append(t)
    winners = sorted((min(v, key=_key) for v in by_div.values()), key=_key)
    winner_names = {w["team"] for w in winners}
    rest = sorted((t for t in teams if t["team"] not in winner_names), key=_key)
    return winners, rest


def build_picture(standings, ranking=None):
    """現在の順位表から、カンファレンスごとのPlayoff Pictureを作る。
    ranking(official_ranking の結果)があれば公式のタイブレーカー順、無ければ簡易ルール(勝率 -> 得失点差)。
    返り値: {"AFC": {"seeds": [...7件], "bubble": [...2件]}, "NFC": {...}}"""
    picture = {}
    by_team = {s["team"]: s for s in standings}
    for conf in ("AFC", "NFC"):
        if ranking:
            winners = [by_team[t] for t in ranking[conf]["winners"]]
            rest = [by_team[t] for t in ranking[conf]["rest"]]
        else:
            teams = [dict(s, tb=s["team"]) for s in standings if s["conference"] == conf]
            winners, rest = pick_seeds(teams)

        def entry(t, seed, kind):
            return {"seed": seed, "team": t["team"], "kind": kind,
                    "wins": t["wins"], "losses": t["losses"], "ties": t["ties"],
                    "pct": t["pct"], "diff": t["diff"], "po_prob": t.get("po_prob")}

        seeds = [entry(t, i + 1, "div") for i, t in enumerate(winners)]
        seeds += [entry(t, i + 5, "wc") for i, t in enumerate(rest[:3])]
        bubble = [entry(t, i + 8, "out") for i, t in enumerate(rest[3:5])]
        picture[conf] = {"seeds": seeds, "bubble": bubble}
    return picture


# ---- PO確率シミュレーション -------------------------------------------------
def _cholesky(a):
    """対称正定値行列 a の下三角分解 L (a = L L^T)。"""
    n = len(a)
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            v = a[i][j] - sum(low[i][k] * low[j][k] for k in range(j))
            low[i][j] = math.sqrt(v) if i == j else v / low[j][j]
    return low


def _solve_chol(low, b):
    """L L^T x = b を解く。"""
    n = len(b)
    z = [0.0] * n
    for i in range(n):
        z[i] = (b[i] - sum(low[i][k] * z[k] for k in range(i))) / low[i][i]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (z[i] - sum(low[k][i] * x[k] for k in range(i + 1, n))) / low[i][i]
    return x


def fit_ratings(names, games, home_adv=2.0, game_sd=13.5, rating_sd=4.0):
    """終了済みの試合から、各チームのレーティング(平均的なチームとの点差)を推定する。
    対戦相手の強さを補正した「リッジ回帰(SRS)」。
      ホームの得失点差 = (ホームの力 - アウェイの力) + ホーム有利 + 誤差
      チームの力の事前分布: 平均0・標準偏差 rating_sd(試合が少ないほど0に引き戻される)
    返り値: (平均 mean[], 下三角行列 L)。事後の共分散は game_sd^2 * (L L^T)^-1。"""
    idx = {t: i for i, t in enumerate(names)}
    n = len(names)
    lam = (game_sd / rating_sd) ** 2
    a = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for g in games:
        if g["home_team"] not in idx or g["away_team"] not in idx:
            continue
        h, w = idx[g["home_team"]], idx[g["away_team"]]
        y = (g["home_score"] - g["away_score"]) - home_adv
        a[h][h] += 1
        a[w][w] += 1
        a[h][w] -= 1
        a[w][h] -= 1
        b[h] += y
        b[w] -= y
    for i in range(n):
        a[i][i] += lam
    low = _cholesky(a)
    return _solve_chol(low, b), low


def simulate_playoffs(standings, games, remaining, n=10000, home_adv=2.0, game_sd=13.5,
                      rating_sd=4.0, seed=None, wildcards=3, tiebreak="official"):
    """残り試合を n 回シミュレーションし、各チームの {po_prob, div_prob, rating} を返す。

    モデル(簡易):
      - チーム力 = 得失点差から推定したレーティング(対戦相手の強さを補正。fit_ratings)
      - シミュレーションのたびに、チーム力を事後分布から引き直す(実力の不確かさを反映)
      - 1試合: ホームの得失点差 ~ 正規分布(平均 = 力の差 + ホーム有利, 標準偏差 = game_sd)。
        正なら ホーム勝ち。引き分けは起きない。得失点差もシミュレーション中に更新する
      - 順位づけ: tiebreak="official" なら公式タイブレーク(TieBreaker。直接対決・地区内成績・
        共通の対戦相手・カンファレンス内成績・SoV・SoS)、"simple" なら「勝率 -> 得失点差 -> 乱数」。
        地区首位4 + 残りの上位 wildcards(=3) = PO 7枠
        (2019年以前は6枠だったので、検証時は wildcards=2 を指定する)
    """
    names = [s["team"] for s in standings]
    idx = {t: i for i, t in enumerate(names)}
    n_teams = len(names)

    mean, low = fit_ratings(names, games, home_adv, game_sd, rating_sd)
    # 下三角L の列(逆行列の標本化で使う): cols[i] = [(j, L[j][i]) for j > i]
    cols = [[(j, low[j][i]) for j in range(i + 1, n_teams)] for i in range(n_teams)]
    diag = [low[i][i] for i in range(n_teams)]

    w0 = [s["wins"] + 0.5 * s["ties"] for s in standings]
    gp = [s["wins"] + s["losses"] + s["ties"] for s in standings]
    diff0 = [s["diff"] for s in standings]

    sched = []
    for away, home in remaining:  # remaining は (away, home) のリスト
        if away not in idx or home not in idx:
            continue
        a, h = idx[away], idx[home]
        sched.append((a, h))
        gp[a] += 1
        gp[h] += 1  # gp は「最終的な試合数」になる(順位の勝率計算用)

    conf_divs = {}
    for conf in ("AFC", "NFC"):
        divs = {}
        for i, s in enumerate(standings):
            if s["conference"] == conf:
                divs.setdefault(s["division"], []).append(i)
        conf_divs[conf] = list(divs.values())

    official = tiebreak == "official"
    if official:
        # 公式タイブレーク用の準備: 終了済みの試合の結果と、地区内・カンファレンス内の成績
        base = {s["team"]: s for s in standings}
        tb0 = TieBreaker(standings, games)
        base_res = tb0.res
        split_keys = ("wins", "losses", "ties", "div_wins", "div_losses", "div_ties",
                      "conf_wins", "conf_losses", "conf_ties")
        same = []
        for a, h in sched:
            ca, ch = standings[a], standings[h]
            sc = ca["conference"] == ch["conference"]
            same.append((sc, sc and ca["division"] == ch["division"]))
        conf_teams = {conf: [names[i] for members in divs for i in members]
                      for conf, divs in conf_divs.items()}
        div_teams = {conf: [[names[i] for i in members] for members in divs]
                     for conf, divs in conf_divs.items()}

    rng = random.Random(int(seed)) if seed is not None else random.Random()
    rnd, gauss = rng.random, rng.gauss
    po_cnt = [0] * n_teams
    div_cnt = [0] * n_teams
    # 次の1試合に勝った場合・負けた場合のPO確率(IF WIN / IF LOSE)用。sched は日程順に並んでいる前提
    nxt = {}
    for k, (a, h) in enumerate(sched):
        nxt.setdefault(a, k)
        nxt.setdefault(h, k)
    n_win = [0] * n_teams
    po_win = [0] * n_teams
    po_lose = [0] * n_teams

    def tally(made, margins):
        for i in made:
            po_cnt[i] += 1
        for i, k in nxt.items():
            a, h = sched[k]
            won = (margins[k] > 0) == (i == h)
            if won:
                n_win[i] += 1
                po_win[i] += i in made
            else:
                po_lose[i] += i in made

    for _ in range(n):
        # この回のチーム力: mean + game_sd * (L^T)^-1 z   (z は標準正規乱数)
        z = [gauss(0.0, 1.0) for _ in range(n_teams)]
        x = [0.0] * n_teams
        for i in range(n_teams - 1, -1, -1):
            acc = z[i]
            for j, lji in cols[i]:
                acc -= lji * x[j]
            x[i] = acc / diag[i]
        r = [mean[i] + game_sd * x[i] for i in range(n_teams)]

        w = w0[:]
        d = diff0[:]
        margins = []
        for a, h in sched:
            m = r[h] - r[a] + home_adv + gauss(0.0, game_sd)   # ホームの得失点差
            if m > 0:
                w[h] += 1
            else:
                w[a] += 1
            d[h] += m
            d[a] -= m
            margins.append(m)

        if official:
            info = {t: {"team": t, "conference": base[t]["conference"], "division": base[t]["division"],
                        **{k: base[t][k] for k in split_keys}} for t in names}
            res = {t: list(base_res[t]) for t in names}
            for (a, h), m, (sc, sd) in zip(sched, margins, same):
                ta, th = names[a], names[h]
                win, lose = (th, ta) if m > 0 else (ta, th)
                pts = abs(m)
                res[win].append((lose, "W", pts, 0.0))
                res[lose].append((win, "L", 0.0, pts))
                for team, key in ((win, "wins"), (lose, "losses")):
                    info[team][key] += 1
                    if sc:
                        info[team]["conf_" + key] += 1
                    if sd:
                        info[team]["div_" + key] += 1
            tb = TieBreaker.from_parts(info, res)
            made = set()
            for conf in conf_teams:
                winners = [tb.top(members, "div", 1)[0] for members in div_teams[conf]]
                for t in winners:
                    div_cnt[idx[t]] += 1
                    made.add(idx[t])
                rest = [t for t in conf_teams[conf] if t not in winners]
                for t in tb.top(rest, "wc", wildcards):
                    made.add(idx[t])
            tally(made, margins)
            continue

        made = set()
        for divs in conf_divs.values():
            keys = {}
            for members in divs:
                for i in members:
                    keys[i] = (-w[i] / (gp[i] or 1), -d[i], rnd())
            winners = set()
            for members in divs:
                best = min(members, key=keys.__getitem__)
                winners.add(best)
                div_cnt[best] += 1
                made.add(best)
            rest = sorted((i for i in keys if i not in winners), key=keys.__getitem__)
            made.update(rest[:wildcards])
        tally(made, margins)

    out = {}
    for i in range(n_teams):
        o = {"po_prob": po_cnt[i] / n, "div_prob": div_cnt[i] / n, "rating": mean[i]}
        if i in nxt:
            n_lose = n - n_win[i]
            o["po_if_win"] = po_win[i] / n_win[i] if n_win[i] else None
            o["po_if_lose"] = po_lose[i] / n_lose if n_lose else None
        out[names[i]] = o
    return out


# ---- 確定・敗退の判定(clinch) --------------------------------------------------
# 残り試合の結果がどうなっても変わらないことを、計算で確かめる。判定は常に安全側に倒す
# (確定していないのに確定と出すことはない。決めきれない場合は「確定ではない」とする)。
#   y(地区優勝): 地区の4チームが関わる残り試合を全組み合わせで調べる。同率は公式タイブレーク
#                (直接対決 -> 地区内 -> 共通の対戦相手 -> カンファレンス内)で決め、SoV/SoS まで
#                決まらない場合は「確定ではない」とみなす。
#   x(PO進出) : カンファレンス全体で「このチームがPOを逃す結果が1つでもあるか」を探す。
#                自分は残り全敗、同率は不利と仮定し、候補チームの組ごとに、必要な勝ち数に
#                同時に届くかを二部マッチング(最大フロー)で判定する。地区優勝が確定ならPO進出も確定。
#   z(第1シード): 自分が残り全敗でも、カンファレンスの誰も並べない。
#   e(敗退)   : 自分が残り全勝・同率は有利と仮定しても、POに入る結果が1つもない。
# 前提: これからの試合に引き分けは無い。すでに起きた引き分けは「勝ち=2点、引き分け=1点」で数える。
class _PartialTieBreaker(TieBreaker):
    """確定判定用: 当事者の試合だけで決まる手順まで使い、決まらなければ None を返す。"""
    def _steps(self, mode, n):
        if mode == "div":
            return [self._h2h, self._split("div"), self._common(1), self._split("conf")]
        first = self._h2h if n == 2 else self._sweep
        return [first, self._split("conf"), self._common(4)]

    def _fallback(self, cur):
        return None


def _match_ok(demand, edges):
    """demand: チーム -> 必要な勝ち数、edges: [(a, b)] それぞれ1勝をどちらかに配る試合。
    全チームの必要数を同時に満たせるか(二部マッチング)。"""
    slots = [t for t, d in demand.items() for _ in range(d)]
    if not slots:
        return True
    if len(slots) > len(edges):
        return False
    adj = {t: [] for t in demand}
    for gi, (a, b) in enumerate(edges):
        if a in adj:
            adj[a].append(gi)
        if b in adj:
            adj[b].append(gi)
    owner = {}

    def augment(t, seen):
        for gi in adj[t]:
            if gi in seen:
                continue
            seen.add(gi)
            if gi not in owner or augment(owner[gi], seen):
                owner[gi] = t
                return True
        return False

    for t in slots:
        if not augment(t, set()):
            return False
    return True


def _cap_ok(cap, edges):
    """cap: チーム -> 勝ってよい上限、edges: どちらかが必ず勝つ試合。全試合の勝者を、上限を守って決められるか。"""
    if not edges:
        return True
    if sum(max(c, 0) for c in cap.values()) < len(edges):
        return False
    slots = [(t, k) for t, c in cap.items() for k in range(max(c, 0))]
    adj = {}
    for si, (t, _) in enumerate(slots):
        adj.setdefault(t, []).append(si)
    owner = {}

    def augment(gi, seen):
        a, b = edges[gi]
        for si in adj.get(a, []) + adj.get(b, []):
            if si in seen:
                continue
            seen.add(si)
            if si not in owner or augment(owner[si], seen):
                owner[si] = gi
                return True
        return False

    return all(augment(gi, set()) for gi in range(len(edges)))


def _subsets_by_division(cands, budget, need_min_one=None, cap_per_div=None):
    """各地区から選ぶチームの組を列挙する(budget = 「地区で2チーム目以降」の枠の数)。"""
    divs = sorted(cands)
    out = []

    def rec(i, left, cur):
        if i == len(divs):
            out.append(list(cur))
            return
        members = cands[divs[i]]
        for size in range(0, len(members) + 1):
            extra = max(size - 1, 0)
            if extra > left:
                break
            for combo in itertools.combinations(members, size):
                cur.append(combo)
                rec(i + 1, left - extra, cur)
                cur.pop()
    rec(0, budget, [])
    return out


class ClinchContext:
    def __init__(self, standings, games, remaining, wildcards=3):
        self.info = {s["team"]: s for s in standings}
        self.wildcards = wildcards
        self.pts = {t: 2 * s["wins"] + s["ties"] for t, s in self.info.items()}
        self.rem = [(g["away_team"], g["home_team"]) for g in remaining
                    if g["away_team"] in self.info and g["home_team"] in self.info]
        self.games_of = {t: [] for t in self.info}
        for i, (a, h) in enumerate(self.rem):
            self.games_of[a].append(i)
            self.games_of[h].append(i)
        self.tot = {t: s["wins"] + s["losses"] + s["ties"] + len(self.games_of[t]) for t, s in self.info.items()}
        self.conf = {t: s["conference"] for t, s in self.info.items()}
        self.div = {t: (s["conference"], s["division"]) for t, s in self.info.items()}
        self.res = TieBreaker(standings, games).res

    def ge(self, pa, ta, pb, tb):
        """勝率 pa/(2*ta) >= pb/(2*tb)"""
        return pa * tb >= pb * ta

    # ---- 地区優勝: 全組み合わせ ----
    def division_magic(self, members, max_games=16):
        """地区の各チームについて「あと何勝で地区優勝確定か」(0=確定、-1=自力では不可)。調べきれなければ None。"""
        gidx = sorted({i for t in members for i in self.games_of[t]})
        if len(gidx) > max_games:
            return None
        games = [self.rem[i] for i in gidx]
        fail = {t: -1 for t in members}
        mset = set(members)
        for mask in range(1 << len(games)):
            p = {t: self.pts[t] for t in members}
            won = {t: 0 for t in members}
            for k, (a, h) in enumerate(games):
                w = h if (mask >> k) & 1 else a
                if w in mset:
                    p[w] += 2
                    won[w] += 1
            best = members[0]
            for t in members[1:]:
                if not self.ge(p[best], self.tot[best], p[t], self.tot[t]):
                    best = t
            top = [t for t in members if self.ge(p[t], self.tot[t], p[best], self.tot[best])]
            winner = top[0] if len(top) == 1 else self._div_tiebreak(top, games, mask)
            for t in members:
                if t != winner and won[t] > fail[t]:
                    fail[t] = won[t]
        out = {}
        for t in members:
            r = len(self.games_of[t])
            out[t] = 0 if fail[t] < 0 else (-1 if fail[t] >= r else fail[t] + 1)
        return out

    def _div_tiebreak(self, top, games, mask):
        info, res = {}, {}
        for t in top:
            s = self.info[t]
            info[t] = {k: s[k] for k in ("team", "conference", "division", "wins", "losses", "ties",
                                         "div_wins", "div_losses", "div_ties",
                                         "conf_wins", "conf_losses", "conf_ties")}
            res[t] = list(self.res[t])
        for k, (a, h) in enumerate(games):
            w, l = (h, a) if (mask >> k) & 1 else (a, h)
            same_conf = self.conf[a] == self.conf[h]
            same_div = self.div[a] == self.div[h]
            for team, opp, key in ((w, l, "W"), (l, w, "L")):
                if team not in info:
                    continue
                word = "wins" if key == "W" else "losses"
                info[team][word] += 1
                if same_conf:
                    info[team]["conf_" + word] += 1
                if same_div:
                    info[team]["div_" + word] += 1
                res[team].append((opp, key, 0, 0))
        return _PartialTieBreaker.from_parts(info, res).pick_first(sorted(top), "div")

    # ---- PO進出: 逃す結果があるか ----
    def can_miss(self, team, won_games=()):
        """team が自分の残り試合のうち won_games だけ勝ち、他は全敗のとき、POを逃す結果が存在するか。"""
        won = set(won_games)
        pts_t = self.pts[team] + 2 * len(won)
        tot_t = self.tot[team]
        fixed = {}
        for gi in self.games_of[team]:
            if gi not in won:
                a, h = self.rem[gi]
                opp = h if a == team else a
                fixed[opp] = fixed.get(opp, 0) + 1
        free = [g for g in self.rem if team not in g]
        free_cnt = {}
        for a, h in free:
            free_cnt[a] = free_cnt.get(a, 0) + 1
            free_cnt[h] = free_cnt.get(h, 0) + 1
        need = {}
        for j in self.info:
            if j == team or self.conf[j] != self.conf[team]:
                continue
            base = self.pts[j] + 2 * fixed.get(j, 0)
            for x in range(free_cnt.get(j, 0) + 1):
                if self.ge(base + 2 * x, self.tot[j], pts_t, tot_t):
                    need[j] = x
                    break
        own = self.div[team]
        rivals = [j for j in need if self.div[j] == own]
        if not rivals:
            return False
        others = {}
        for j in need:
            if self.div[j] != own:
                others.setdefault(self.div[j], []).append(j)

        def feasible(group):
            demand, edges = {}, []
            gset = set(group)
            direct = {j: 0 for j in group}
            for a, h in free:
                ina, inh = a in gset, h in gset
                if ina and inh:
                    edges.append((a, h))
                elif ina:
                    direct[a] += 1
                elif inh:
                    direct[h] += 1
            for j in group:
                demand[j] = max(need[j] - direct[j], 0)
            return _match_ok(demand, edges)

        W = self.wildcards
        for r in range(1, len(rivals) + 1):
            slots = W - (r - 1)
            for rv in itertools.combinations(rivals, r):
                if slots <= 0:
                    if feasible(list(rv)):
                        return True
                    continue
                for pick in self._exact_slots(others, slots):
                    if feasible(list(rv) + pick):
                        return True
        return False

    def _exact_slots(self, others, slots):
        """他地区から「地区で2チーム目以降」がちょうど slots 個になるチームの組を列挙する。"""
        divs = sorted(others)
        res = []

        def rec(i, left, cur):
            if left == 0:
                res.append(list(cur))
                return
            if i == len(divs):
                return
            rec(i + 1, left, cur)
            members = others[divs[i]]
            for size in range(2, len(members) + 1):
                if size - 1 > left:
                    break
                for combo in itertools.combinations(members, size):
                    rec(i + 1, left - (size - 1), cur + list(combo))
        rec(0, slots, [])
        return res

    def bye_clinched(self, team):
        """自分が残り全敗でも、カンファレンスの誰も自分の勝率に並べない。"""
        pts_t, tot_t = self.pts[team], self.tot[team]
        for j in self.info:
            if j == team or self.conf[j] != self.conf[team]:
                continue
            best = self.pts[j] + 2 * len(self.games_of[j])
            if self.ge(best, self.tot[j], pts_t, tot_t):
                return False
        return True

    # ---- 敗退: POに入れる結果があるか ----
    def can_make(self, team):
        """自分が残り全勝・同率は有利のとき、POに入る結果が存在するか。"""
        pts_t = self.pts[team] + 2 * len(self.games_of[team])
        tot_t = self.tot[team]
        free = [g for g in self.rem if team not in g]
        free_cnt = {}
        for a, h in free:
            free_cnt[a] = free_cnt.get(a, 0) + 1
            free_cnt[h] = free_cnt.get(h, 0) + 1
        cap, must, cands = {}, set(), {}
        for j in self.info:
            if j == team or self.conf[j] != self.conf[team]:
                continue
            c = -1
            for x in range(free_cnt.get(j, 0), -1, -1):
                if self.ge(pts_t, tot_t, self.pts[j] + 2 * x, self.tot[j]):
                    c = x
                    break
            if c >= free_cnt.get(j, 0):
                continue                     # 全勝しても自分を上回れない
            cap[j] = c
            if c < 0:
                must.add(j)                  # すでに上回っている
            cands.setdefault(self.div[j], []).append(j)
        # 1) 地区優勝の道: 同地区のライバル全員を自分以下に抑えられるか(他地区はどうなってもよい)
        own = self.div[team]
        rivals = {j: cap[j] for j in cap if self.div[j] == own}
        if not any(c < 0 for c in rivals.values()):
            edges = [(a, h) for a, h in free if a in rivals and h in rivals]
            if _cap_ok(rivals, edges):
                return True
        # 2) ワイルドカードの道: 自分より上に来てよい「地区2位以下」のチームを wildcards-1 個までに抑えられるか
        for pick in _subsets_by_division(cands, self.wildcards - 1):
            above = {t for combo in pick for t in combo}
            if not must <= above:
                continue
            capped = {j: cap[j] for j in cap if j not in above}
            edges = [(a, h) for a, h in free if a in capped and h in capped]
            if _cap_ok(capped, edges):
                return True
        return False


def compute_clinch(standings, games, remaining, probs=None, wildcards=3,
                   max_div_games=16, max_po_games=6):
    """各チームの {clinch: 'z'/'y'/'x'/'e'/None, magic_div, magic_po} を返す。
    magic_* は「あと何勝で確定か」(0=確定、-1=自力では不可、None=計算していない)。
    probs(シミュレーション結果)があれば、確定・敗退の候補を絞って計算を速くする。"""
    ctx = ClinchContext(standings, games, remaining, wildcards)
    out = {t: {"clinch": None, "magic_div": None, "magic_po": None} for t in ctx.info}
    divisions = {}
    for t in ctx.info:
        divisions.setdefault(ctx.div[t], []).append(t)
    for members in divisions.values():
        magic = ctx.division_magic(sorted(members), max_div_games)
        if magic:
            for t, m in magic.items():
                out[t]["magic_div"] = m
    for t in ctx.info:
        p = (probs or {}).get(t, {})
        r = len(ctx.games_of[t])
        md = out[t]["magic_div"]
        po = None
        if md == 0 or (p.get("po_prob", 1.0) >= 1.0 and not ctx.can_miss(t)):
            po = 0
        elif r <= max_po_games and p.get("po_prob", 1.0) > 0:
            po = -1
            for k in range(1, r + 1):
                if all(not ctx.can_miss(t, w) for w in itertools.combinations(ctx.games_of[t], k)):
                    po = k
                    break
        if po is not None and md is not None and md >= 0 and (po < 0 or md < po):
            po = md                       # 地区優勝が決まればPO進出も確定
        out[t]["magic_po"] = po
        if po == 0:
            out[t]["clinch"] = "z" if ctx.bye_clinched(t) else ("y" if md == 0 else "x")
        elif p.get("po_prob", 0.0) <= 0 and not ctx.can_make(t):
            out[t]["clinch"] = "e"
    return out


# ---- DynamoDB保存 -----------------------------------------------------------
def to_ddb(value):
    """DynamoDBはfloat不可のため、再帰的にDecimalへ変換する。Noneは項目ごと残さない。"""
    if isinstance(value, float):
        return Decimal(str(round(value, 4)))
    if isinstance(value, dict):
        return {k: to_ddb(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [to_ddb(v) for v in value]
    return value


def lambda_handler(event, context):
    import boto3  # 計算ロジックのテストにboto3を要らなくするため、ここでimport

    rows = fetch_rows()
    games, standings = compute_standings(rows, SEASON)
    remaining = compute_remaining(rows, SEASON)

    remaining.sort(key=lambda g: (g["week"], g.get("gameday") or "", g["game_id"]))   # 日程順(次の試合を特定するため)
    pairs = [(g["away_team"], g["home_team"]) for g in remaining]
    probs = simulate_playoffs(standings, games, pairs, n=SIMULATIONS, home_adv=HOME_ADV,
                              game_sd=GAME_SD, rating_sd=RATING_SD, seed=SIM_SEED, tiebreak=SIM_TIEBREAK)
    for s in standings:
        s["po_prob"] = round(probs[s["team"]]["po_prob"], 4)
        s["div_prob"] = round(probs[s["team"]]["div_prob"], 4)
        s["rating"] = round(probs[s["team"]]["rating"], 2)   # 平均的なチームとの点差(対戦相手補正済み)
        for key in ("po_if_win", "po_if_lose"):   # 次の試合に勝った/負けた場合のPO確率
            v = probs[s["team"]].get(key)
            s[key] = round(v, 4) if v is not None else None
    # 残り試合ごとの「ホームの予想点差」と「ホームの勝率」(チーム力の平均値 + ホーム有利から計算)
    for g in remaining:
        rh = probs.get(g["home_team"], {}).get("rating")
        ra = probs.get(g["away_team"], {}).get("rating")
        if rh is None or ra is None:
            continue
        margin = rh - ra + HOME_ADV
        g["exp_margin"] = round(margin, 1)
        g["p_home"] = round(0.5 * (1 + math.erf(margin / (GAME_SD * math.sqrt(2)))), 4)
    ranking = official_ranking(standings, games)   # 公式のタイブレーカーでの順位
    by_team = {s["team"]: s for s in standings}
    for order in ranking["div_order"].values():
        for i, team in enumerate(order):
            by_team[team]["div_rank"] = i + 1       # 地区内の順位(API・画面の並び順に使う)
    picture = build_picture(standings, ranking)

    # 確定・敗退(z/y/x/e)と「あと何勝で確定か」。シミュレーション結果で候補を絞る
    clinch = compute_clinch(standings, games, remaining, probs=probs)
    for s in standings:
        s.update(clinch[s["team"]])

    pk = f"SEASON#{SEASON}"
    table = boto3.resource("dynamodb").Table(TABLE_NAME)
    with table.batch_writer() as batch:
        for g in games:
            batch.put_item(Item={"PK": pk, "SK": f"GAME#{g['week']:02d}#{g['game_id']}", **g})
        for s in standings:
            batch.put_item(Item=to_ddb({"PK": pk, "SK": f"STANDINGS#{s['team']}", **s}))
        for conf, pic in picture.items():
            batch.put_item(Item=to_ddb({"PK": pk, "SK": f"PICTURE#{conf}", "conference": conf, **pic}))
        # 未実施の試合(全部まとめて1項目。毎回上書きするので、終わった試合が残らない)
        batch.put_item(Item=to_ddb({"PK": pk, "SK": "SCHEDULE#ALL", "games": remaining}))
        batch.put_item(Item={
            "PK": pk, "SK": "META#SOURCE",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source": "nflverse (nfldata games.csv)",
            "source_url": DATA_URL,
            "simulations": SIMULATIONS,
            "remaining_games": len(remaining),
            "model": f"margin rating (ridge SRS), home_adv={HOME_ADV:g}, game_sd={GAME_SD:g}, rating_sd={RATING_SD:g}, tiebreak={SIM_TIEBREAK}",
        })

    return {"season": SEASON, "games_saved": len(games), "teams_saved": len(standings),
            "remaining_games": len(remaining), "simulations": SIMULATIONS}


if __name__ == "__main__":
    print(lambda_handler({}, None))
