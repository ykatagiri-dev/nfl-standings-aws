// 画面の設定の見本。実際の config.js は、パイプライン(web/buildspec.yml)が CloudFormation の値から自動で作る
window.APP_CONFIG = {
  domain: "https://<Cognitoのドメイン>.auth.<リージョン>.amazoncognito.com",
  clientId: "<アプリクライアントID>",
  apiUrl: "https://<APIのID>.execute-api.<リージョン>.amazonaws.com/standings",
};
