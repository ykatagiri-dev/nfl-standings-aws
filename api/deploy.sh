#!/bin/bash
# 1. Lambdaのコードを更新し、新しいバージョンを発行する
# 2. CodeDeploy に「エイリアス(live)を、今のバージョンから新しいバージョンへ切り替えて」と依頼する
#    切り替え方はデプロイグループの設定(例: 最初の5分は10%だけ新バージョン、問題なければ100%)
# 3. デプロイの完了を待つ。失敗・ロールバックしたら、このビルドも失敗にする
set -euo pipefail
: "${FUNCTION_NAME:?環境変数 FUNCTION_NAME がありません}"
: "${APP_NAME:?環境変数 APP_NAME がありません}"
: "${DG_NAME:?環境変数 DG_NAME がありません}"
ALIAS="${ALIAS:-live}"

zip -q -j function.zip lambda_function.py
aws lambda update-function-code --function-name "$FUNCTION_NAME" --zip-file fileb://function.zip > /dev/null
aws lambda wait function-updated --function-name "$FUNCTION_NAME"

NEW=$(aws lambda publish-version --function-name "$FUNCTION_NAME" --query Version --output text)
CUR=$(aws lambda get-alias --function-name "$FUNCTION_NAME" --name "$ALIAS" --query FunctionVersion --output text)
echo "エイリアス $ALIAS の現在のバージョン: $CUR / 新しいバージョン: $NEW"
if [ "$NEW" = "$CUR" ]; then
  echo "コードに変更がないため、デプロイしません"
  exit 0
fi

# CodeDeploy に渡す appspec(どの関数・エイリアスを、どのバージョンからどのバージョンへ)
python3 - "$FUNCTION_NAME" "$ALIAS" "$CUR" "$NEW" > appspec.json <<'PY'
import json, sys
fn, alias, cur, new = sys.argv[1:]
print(json.dumps({"version": 0.0, "Resources": [{"api": {
    "Type": "AWS::Lambda::Function",
    "Properties": {"Name": fn, "Alias": alias, "CurrentVersion": cur, "TargetVersion": new}}}]}))
PY
python3 - "$APP_NAME" "$DG_NAME" > deployment.json <<'PY'
import json, sys
app, dg = sys.argv[1:]
print(json.dumps({"applicationName": app, "deploymentGroupName": dg,
                  "revision": {"revisionType": "AppSpecContent",
                               "appSpecContent": {"content": open("appspec.json").read().strip()}}}))
PY
cat appspec.json

DEPLOY_ID=$(aws deploy create-deployment --cli-input-json file://deployment.json --query deploymentId --output text)
echo "CodeDeploy のデプロイを開始しました: $DEPLOY_ID(CodeDeploy の画面で進み具合が見られます)"
aws deploy wait deployment-successful --deployment-id "$DEPLOY_ID"
echo "デプロイが完了しました: エイリアス $ALIAS → バージョン $NEW"
