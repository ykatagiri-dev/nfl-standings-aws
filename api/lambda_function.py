"""NFL順位表アプリ: API用Lambda
DynamoDBに保存済みの順位表・Playoff Pictureを読んで返すだけ(計算はしない)。
ルート: GET /standings

環境変数(任意): TABLE_NAME (dynamodb-iss-nfl-standings) / SEASON (2026) / ALLOW_ORIGIN (CloudFrontのURL)
"""
import json
import os
from decimal import Decimal

TABLE_NAME = os.environ.get("TABLE_NAME", "dynamodb-iss-nfl-standings")
SEASON = int(os.environ.get("SEASON", "2026"))
ALLOW_ORIGIN = os.environ.get("ALLOW_ORIGIN", "")

HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": ALLOW_ORIGIN,  # CloudFrontのドメインのみ許可
}


def _json_default(o):
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"Unserializable: {type(o)}")


def _response(status, body):
    return {"statusCode": status, "headers": HEADERS,
            "body": json.dumps(body, default=_json_default, ensure_ascii=False)}


def _query_prefix(table, pk, prefix):
    from boto3.dynamodb.conditions import Key
    items, kwargs = [], {"KeyConditionExpression": Key("PK").eq(pk) & Key("SK").begins_with(prefix)}
    while True:
        res = table.query(**kwargs)
        items.extend(res["Items"])
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    return items


def lambda_handler(event, context):
    import boto3

    table = boto3.resource("dynamodb").Table(TABLE_NAME)
    pk = f"SEASON#{SEASON}"

    items = _query_prefix(table, pk, "STANDINGS#")
    meta = table.get_item(Key={"PK": pk, "SK": "META#SOURCE"}).get("Item", {})

    standings = [{k: v for k, v in i.items() if k not in ("PK", "SK")} for i in items]
    # 地区内の順位(div_rank: バッチが公式のタイブレーカーで計算)。無ければ勝率 -> 得失点差
    standings.sort(key=lambda x: (x.get("conference", ""), x.get("division", ""),
                                  x.get("div_rank", 0), -x.get("pct", 0), -x.get("diff", 0)))

    picture = {}
    for i in _query_prefix(table, pk, "PICTURE#"):
        picture[i["conference"]] = {"seeds": i.get("seeds", []), "bubble": i.get("bubble", [])}

    # 試合一覧: 終了済み(GAME#)+ 未実施(SCHEDULE#ALL)。チーム詳細画面用
    games = [{k: v for k, v in i.items() if k not in ("PK", "SK")} for i in _query_prefix(table, pk, "GAME#")]
    schedule = table.get_item(Key={"PK": pk, "SK": "SCHEDULE#ALL"}).get("Item", {})
    games += schedule.get("games", [])
    games.sort(key=lambda g: (g.get("week", 0), g.get("game_id", "")))

    return _response(200, {
        "season": SEASON,
        "updated_at": meta.get("updated_at"),
        "source": meta.get("source"),
        "simulations": meta.get("simulations"),
        "remaining_games": meta.get("remaining_games"),
        "standings": standings,
        "picture": picture,
        "games": games,
    })
