// 画面の設定の見本。実際の config.js は、パイプライン(web/buildspec.yml)が CloudFormation の値から自動で作る
window.APP_CONFIG = {
  domain: "https://<Cognitoのドメイン>.auth.<リージョン>.amazoncognito.com",
  clientId: "<アプリクライアントID>",
  apiUrl: "https://<APIのID>.execute-api.<リージョン>.amazonaws.com/standings",
  logoUrl: "",     // 任意: チームのアイコン画像のURL。{team} が略称に置き換わる。空ならチームカラーの丸
  logoCodes: "",   // 任意: 画像名が略称と違うチーム(例: "AAA=xxx,BBB=yyy")
};
