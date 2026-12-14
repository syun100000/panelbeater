# Docker と Web UI

## 起動

Linux ホストに Docker Engine と Compose plugin を用意し、このリポジトリで実行します。

```sh
git clone https://github.com/syun100000/panelbeater.git
cd panelbeater
mkdir -p config scans
sudo chown -R 10001:10001 config scans
docker compose up --build -d
```

標準では Web UI はホストの `127.0.0.1:8765` で待ち受けます。ホスト上のブラウザーで <http://127.0.0.1:8765/> を開きます。初回のスキャン設定は Web UI から保存できます。設定ファイルは `config/config`、スキャン結果は `scans/` に残ります。

初回起動時に設定ファイルとコンテナー再作成後も変わらない `host_id` を作成します。ネットワーク接続で本体の Scan ボタンを使う場合は、起動後に一度ホストを登録し、スキャナーの画面で選択します。

```sh
docker compose exec panelbeater panelbeater enrol
```

USB 接続は登録不要です。

Compose は Linux の host networking を使います。ScanSnap の探索・ボタン通知に使う LAN 上の通信を daemon に届けるためです。host networking ではホストと同じネットワーク名前空間を使うため、`ports:` は指定しません。Docker Desktop ではなく Linux ホストでの利用を対象としています。

## Web UI からできること

- スキャナーの到達状態、接続方式、ADF の用紙状態を見る
- 接続方式、スキャナーアドレス、解像度、USB 画像モード、片面設定、PDF 化、空白面除去、シート上限などを設定する
- Web UI からスキャンを開始し、ジョブの状態を見る
- 保存済み PDF の一覧表示とダウンロード

パネル本体の Scan ボタンからのスキャンも利用できます。`transport`、`scanner`、`name`、`interval`、`dim_after`、`dim_timer` は保存後にコンテナーの再起動が必要です。Docker 固有の出力先は `/scans` で固定し、ホスト側の `scans/` に保存します。

Web UI は初期版ではパスワード認証を持ちません。既定では loopback のみで待ち受けるため、同じ Linux ホスト上からアクセスします。LAN から直接開く場合は bind 先を限定したいアドレスへ変更し、ホストの Firewall でも接続元を絞ります。

```sh
cat > .env <<'EOF'
PANELBEATER_WEBUI_HOST=192.168.1.10
PANELBEATER_WEBUI_ALLOWED_HOSTS=localhost,127.0.0.1,192.168.1.10
EOF
docker compose up -d
```

`192.168.1.10` は例です。実際の Linux ホストの LAN アドレスに置き換えてください。`0.0.0.0` を指定すると全インターフェースで待ち受けます。その場合は `PANELBEATER_WEBUI_ALLOWED_HOSTS` に接続時のホスト名または IP アドレスも追加してください。

Cloudflare Access 配下で使う場合は、Cloudflare Tunnel の転送先をこの Web UI に向け、Access policy で利用者を制限します。Tunnel コンテナーが別ホストネットワークにいる場合は、Tunnel から到達できるホスト側 LAN アドレスに bind してください。Tunnel の origin 設定 `httpHostHeader` を公開ホスト名に合わせ、その名前を許可リストにも追加します。Web UI のポートをインターネットへ直接公開しないでください。

Cloudflare 側の公開ホスト名は `PANELBEATER_WEBUI_ALLOWED_HOSTS` に追加します。例えば `.env` に `PANELBEATER_WEBUI_ALLOWED_HOSTS=localhost,127.0.0.1,scanner.example.com` を設定します。Tunnel の `httpHostHeader` を別の名前に設定した場合は、その値を許可リストに指定してください。Host 名の許可リストと same-origin チェックにより、既定外のホスト名からのアクセスや別サイトからの操作要求を拒否します。

Compose では `PANELBEATER_WEBUI_HOST` と `PANELBEATER_WEBUI_PORT` を環境変数で指定します。環境変数で固定された設定は Web UI から変更できません。

## USB 接続で起動する

USB を使うときは、コンテナーへデバイスを渡す Compose override を追加します。

```sh
lsusb -d 04c5:159f
stat -c '%g' /dev/bus/usb/バス番号/デバイス番号
SCANNER_USB_GID=<スキャナーのUSBデバイスを所有するグループID> \
  docker compose -f compose.yaml -f compose.usb.yaml up --build -d
```

`バス番号` と `デバイス番号` は `lsusb` に表示される値です。`SCANNER_USB_GID` は `stat` が表示するグループ ID に置き換えてください。USB 接続時は `transport = auto` が USB を選びます。Wi-Fi 経由で使うときは override を追加しません。

USB は SANE と同時には利用できません。panelbeater が USB インターフェースを使用中は、別プロセスからのスキャンはできません。

## 設定と保存先

- `config/config`: panelbeater の設定。Web UI で変更した値もこのファイルへ保存されます。
- `scans/`: 完了したスキャン結果。
- `scans/.staging/`: PDF 組み立て中の一時ファイル。

ホスト側の所有者は既定で UID/GID `10001` です。別の ID で実行する場合は `PANELBEATER_UID` と `PANELBEATER_GID` を設定し、ディレクトリーの所有者も合わせてください。

## 更新・停止

```sh
docker compose up --build -d
docker compose logs -f panelbeater
docker compose down
```

`docker compose down` はコンテナーを停止しますが、bind mount の `config/` と `scans/` は削除しません。

## 参考資料

- [Docker Compose のネットワーク設定](https://docs.docker.com/compose/how-tos/networking/)
- [Docker Compose の device・group 設定](https://docs.docker.com/reference/compose-file/container-spec/)
- [Cloudflare Tunnel の origin parameters](https://developers.cloudflare.com/tunnel/reference/origin-parameters/)
