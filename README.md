# NFL 順位表アプリ(AWS サーバーレス構成)

[![test](https://github.com/ykatagiri-dev/nfl-standings-aws/actions/workflows/test.yml/badge.svg)](https://github.com/ykatagiri-dev/nfl-standings-aws/actions/workflows/test.yml)

NFL の試合結果を毎朝集計し、順位表・プレーオフ進出確率・Playoff Picture を表示する Web アプリです。
AWS の設計と構築、CI/CD を体系的に学ぶために作りました。リソースはすべて CloudFormation で作成しています。

![Playoff Picture の画面](docs/screen-playoff-picture.png)

> 画面の成績と確率は、動作確認用に作った架空のデータです。

## できること

- **順位表**: 公式のタイブレーク規則に沿った地区順位(一部の後段の規則は未実装)
- **プレーオフ進出確率**: 残り試合を 10,000 回シミュレーションして計算
- **確定・敗退の判定**: 「地区優勝が確定」「プレーオフ進出が確定」「敗退」を、残り試合の組み合わせから判定
- **チーム詳細**: 戦績、対戦相手の勝率、確定まであと何勝か、残り試合の予想

| 順位表 | チーム詳細 |
|---|---|
| ![順位表](docs/screen-standings.png) | ![チーム詳細](docs/screen-team.png) |

## 構成

![構成図](docs/architecture.png)

重い計算は 1 日 1 回のバッチで済ませ、画面を開いたときは保存済みの結果を読むだけにしています。

| 役割 | 使っているサービス |
|---|---|
| 画面の配信 | S3(非公開)、CloudFront(OAC) |
| ログイン | Cognito(認可コード + PKCE) |
| API | API Gateway(HTTP API、JWT オーソライザー)、Lambda |
| 集計バッチ | ECS Fargate、EventBridge Scheduler、ECR |
| データ | DynamoDB(オンデマンド) |
| 通知・監視 | EventBridge、SNS、CloudWatch |
| CI/CD | GitHub Actions(テスト)、CodePipeline、CodeBuild、CodeDeploy |

## 設計で考えたこと

- **閲覧と計算を分ける**: 画面を開くたびに 1 万回のシミュレーションをするのは遅く、同じ計算の繰り返しになるので、Fargate のバッチに分けました。バッチが途中で止まっても、画面は前回の結果を表示します。
- **常時起動のものを置かない**: サーバーや NAT ゲートウェイを使わず、動いた分だけ費用がかかる構成にしました。
- **権限を絞る**: IAM ロールは処理ごとに分けています。例えば API の Lambda は、DynamoDB に対して読み取りしかできません。画面用の S3 は非公開で、CloudFront からだけ読めます。
- **スタックを 6 つに分ける**: 変更の頻度と依存関係で分け、値は Export / ImportValue で渡しています。

![スタックの関係](docs/stacks.png)

## デプロイの流れ

![デプロイの流れ](docs/pipeline.png)

`main` は直接変更できない設定にしています。プルリクエストのテストに通った変更だけが `main` に統合され、統合すると CodePipeline が動いて AWS に反映されます。

パイプラインは 3 本あり、変更があったフォルダの分だけが動きます。README だけの変更では、どれも動きません。

反映の方法は対象ごとに変えています。

| 対象 | 反映の方法 | 理由 |
|---|---|---|
| 画面 | S3 に上書きし、CloudFront のキャッシュを削除 | 静的なファイルで、すぐ元に戻せる |
| API | CodeDeploy で 10% を 5 分、その後 100%。エラーが出たら自動で前の版へ戻す | 止まると画面全体が使えなくなる |
| バッチ | ECR のイメージを差し替え、1 回実行 | 常に動いている処理ではない |

## 確定判定の検証

「確定」と表示して後で覆ると困るので、過去シーズンのデータで答え合わせをしています。
2012〜2025 年の各シーズンについて、第 10 週以降の各週の時点で判定し、実際の結果と比べました。誤判定は 0 件です。

この検証は、プルリクエストのたびに GitHub Actions で自動実行します。誤判定が 1 件でもあれば失敗になります。

```bash
python3 tests/validate_clinch.py    # 確定判定の答え合わせ
python3 tests/backtest.py           # 進出確率の答え合わせ
```

どちらも標準ライブラリだけで動き、AWS のリソースは使いません。実行時に nflverse から試合データを取得します。

## 今後の予定

- [x] プルリクエストのたびに、確定判定の検証を自動で実行する(CI)
- [x] CodePipeline の入口を S3 から GitHub に変える
- [ ] API の切り替え前に、新しい版を 1 回呼び出して確かめる
- [ ] コンテナイメージのタグをコミット番号にする

## フォルダ構成

```text
cfn/     CloudFormation テンプレート(01 から番号順に作成)
web/     画面(index.html)とデプロイ手順
api/     API 用 Lambda とデプロイ手順
batch/   集計バッチ(aggregate.py)と Dockerfile
tests/   過去シーズンのデータを使った検証
docs/    図と画面の画像
```

## 自分の環境で動かす場合

<details>
<summary>手順を開く</summary>

1. `cfn-template-prs-01-base.yaml` でスタックを作成する。`Suffix` は、S3 のバケット名がほかの人と重ならない文字列にし、全スタックで同じ値を使う
2. `api/` の中身を zip にし(ファイルを zip の一番上に置く)、1 で作ったソース用バケットの `api/api.zip` に置く。Lambda を最初に作るときだけ使う
3. `02-web` → `03-auth` → `04-api` → `05-batch` の順にスタックを作成する。スタック名は `cfn-stack-nfl-base`、`cfn-stack-nfl-web` のようにする(変える場合は、参照側のパラメータも合わせる)
4. このリポジトリをフォークし、AWS のデベロッパー用ツールの「接続」で GitHub への接続を作る
5. `06-pipeline` を作成する。`ConnectionArn` に接続の ARN、`RepositoryId` にフォークしたリポジトリを指定する
6. パイプラインが 3 本とも成功したら、`02-web` の出力にある `SiteUrl` を開く

AWS の利用料がかかります。使い終わったらスタックを削除してください(中身のある S3 バケットは、先に空にする必要があります)。

</details>

## データと権利について

- 試合データ: [nflverse / nfldata](https://github.com/nflverse/nfldata)(Lee Sharpe 氏が管理)。このリポジトリにはデータを含めていません。
- NFL および各チームとは関係のない、個人の学習用アプリです。このリポジトリにチームのロゴは含めていません。
- コードの作成には生成 AI(Claude)を使っています。
