<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/logo-light.png">
  <img alt="ccm — Claude Code Manager for tmux" src="assets/logo-light.png" width="380" align="left">
</picture>
<br clear="left">
<br>

[![tested](https://img.shields.io/badge/tested-Claude%20Code%20v2.1.354-brightgreen)](https://docs.anthropic.com/en/docs/claude-code)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![tmux](https://img.shields.io/badge/tmux-3.2%2B-blue)](https://github.com/tmux/tmux)

ccm は、[Claude Code](https://docs.anthropic.com/en/docs/claude-code) を複数プロジェクトで並行して使う開発者のための tmux プラグインです。各 Claude セッションをタグ付きの tmux ウィンドウとして扱い、状態をライブで検出するので、「どれが応答中で、どれが許可待ちで、どれは終わってるんだっけ」と tmux ウィンドウを行き来する必要がなくなります。

実質的に **アテンション・マネージャ** として動きます。各プロジェクトに状態 (BUSY / IDLE / 許可待ち) を付与し、ダッシュボードはそれを優先度順に並べ、キー 1 つで「次に対応すべきウィンドウ」に移動できます。

ポップアップダッシュボードで全プロジェクトの状態 (busy / idle / 許可待ち)と git ブランチを一目で確認でき、ツリー表示ではリスニングポートも分かります。スナップショットで tmux 再起動後のプロジェクト窓を復元し、デスクトップ通知で対応が必要なプロジェクトだけを知らせます。

ccm の価値は並行度に応じて伸びます。2–3 プロジェクトでも有用、4 つ以上を並行で動かすと日常のインフラになります。Max プランで複数プロジェクトに agent を並行で走らせている層に最もフィットします。

## ccm のメンタルモデル

1 つの **プロジェクト** = 1 つの **フォルダ** = 1 つの **tmux ウィンドウ**。ウィンドウは任意の数のペインを持ちます (Claude Code、シェル、開発サーバー、Agent Teams のチームメイト等)。各 Claude Code ペインの状態 (PERMIT / BUSY / IDLE) はウィンドウへ集約され、ccm ダッシュボード (`prefix + Tab`) でウィンドウ間を切り替えられます。これは典型的な形です。同じフォルダを 2 つのウィンドウに登録することもでき、状態はウィンドウごとに保たれます。

![ccm メンタルモデル: tmux session が複数のウィンドウを持ち (一般的な構成では、各ウィンドウ = 1 プロジェクト = 1 フォルダ)、各ウィンドウに Claude Code とその他のペインが入り、Claude Code の状態はウィンドウに集約され、ccm が prefix + Tab でウィンドウ間を切り替える](assets/mental-model.svg)

**ダッシュボード** (`prefix + Tab`、[プレビューパネル](#ダッシュボードプレビューパネル)を有効にした状態) — 全プロジェクトとその状態、選んだプロジェクトの画面、下にキー操作が並びます。

![ccm ダッシュボード: 4 つのプロジェクトと Claude Code の状態（api-server は許可待ち、recipe-blog と todo-react は作業中、weather-cli は待機中）と、api-server の許可ダイアログのプレビュー](assets/dashboard.svg)

**対応が必要なプロジェクトが出ると**、ステータスバーのその項目が ⚠ に変わり、デスクトップ通知がプロジェクト名を知らせます。`prefix + Tab` でダッシュボードを開くとそのプロジェクトが先頭にあり、それを選んで `Enter` を押すと待っているダイアログへ移れます:

![待っているプロジェクトからダイアログまで: ステータスバーが api-server に印を付け、通知が名前を知らせ、ダッシュボードが先頭に並べ、それを選んで Enter を押すとその窓の許可ダイアログへ移る](assets/attention.svg)

## 機能

- **リソース管理** — アイドル状態の Claude Code セッションを 10 分後に自動終了してメモリと CPU を解放。ccm でプロジェクトを開くと会話を引き継いで自動再起動
- **ダッシュボード** — Claude Code の状態 (BUSY / IDLE / PERMIT) をリアルタイム表示するインタラクティブポップアップ
- **ツリービュー** — セッション / ウィンドウ / ペインの階層表示とナビゲーション
- **Git 連携** — プロジェクトごとに git ブランチを表示
- **ポート検出** — プロジェクトごとのリスニングポートを表示
- **スナップショット** — プロジェクトの保存と窓の復元
- **プロジェクト間メッセージング** — `ccm send <project> <message>` で他プロジェクトの Claude にプロンプト送信、状態に応じた安全な制御 (許可ダイアログには入力しない)。相手が取り込み中や許可待ちなら store-and-forward キューで後送
- **Permission mode の可視化** — 各プロジェクトの Claude Code permission mode (manual / accept / plan / auto / bypass) を `ccm status` とダッシュボードに表示。「このプロジェクトは許可を求めてこない」理由が一目で分かる
- **サイドキック対応** — 分割ペインで Claude の隣に2つ目のエージェント CLI を動かせます。ccm はそれを自身の追跡から外したうえで、存在していることを示します。[別モデルをサイドキックとして使う](docs/guide.ja.md#別モデルをサイドキックとして使うccm_ignore)、[他のエージェント CLI との往復リレー](docs/guide.ja.md#他のエージェント-cli-との往復リレー)を参照
- **自動起動** — Claude Code が起動していないプロジェクトに attach すると自動起動
- **ステータスライン** — アクティブプロジェクトの状態を tmux ステータスバーに表示
- **多バイト文字対応** — CJK 文字や絵文字を含むプロジェクト名がダッシュボード・ステータスバー・CLI テーブルで正しく整列
- **Agent Teams 対応** — Claude Code の [Agent Teams](https://code.claude.com/docs/en/agent-teams) と併用可能: ccm でプロジェクトを管理しつつ、各プロジェクト内で並行エージェントを実行

## 動作要件

- tmux 3.2+
- Python 3.9+（`PATH` 上の `python3`。ccm はその実体のパスを実行時ディレクトリの `${TMPDIR:-/tmp}/ccm-<uid>/python` に覚え、起動のたびにバージョン管理ツールの shim を通らないようにします。別の Python に切り替えるときはこのファイルを削除してください）
- [TPM](https://github.com/tmux-plugins/tpm)（手動インストールも可）
- jq
- fzf
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) **v2.1.107 以上**
  （v2.1.354 で動作確認済み — ページ冒頭のバッジを参照）

## インストール

### TPM を使う場合（推奨）

`~/.tmux.conf` に追加：

```tmux
set -g @plugin 'yohasebe/tmux-ccm'
```

tmuxをリロードし、`prefix + I` でインストール。

> ccm は標準的なプラグインエントリポイントを使用するため、TPM 互換の
> プラグインマネージャであれば動作します。[TPM](https://github.com/tmux-plugins/tpm)
> でも、その drop-in replacement である
> [tpack](https://github.com/tmuxpack/tpack) でも、ccm 固有の追加設定は
> 不要です。

### 手動インストール

```bash
git clone https://github.com/yohasebe/tmux-ccm.git ~/.tmux/plugins/tmux-ccm
```

`~/.tmux.conf` に追加：

```tmux
source-file ~/.tmux/plugins/tmux-ccm/ccm.tmux.conf
```

### PATHに追加

CLI（`ccm add`、`ccm status` 等）を使うには、プラグインディレクトリをPATHに追加：

```bash
# .zshrc または .bashrc に追加
export PATH="$HOME/.tmux/plugins/tmux-ccm:$PATH"
```

### Zsh補完（オプション）

```bash
# .zshrc に追加（compinit の前）
fpath=($HOME/.tmux/plugins/tmux-ccm/completions $fpath)
```

## 初回セットアップ

Claude Codeを初めて使う場合は、先に認証を済ませてください：

```bash
claude
```

対話的なセットアップが始まり、プラン選択（サブスクリプションまたはAPIキー）とブラウザ認証を行います。認証が完了したら、セットアップウィザードを実行してください：

```bash
ccm init
```

フックのインストール、自動復元、ステータスバーの設定をまとめて案内します。

> [!NOTE]
> フックはプラグイン読み込み時（TPM経由）に自動インストールされ、プラグイン更新時にも自動で最新化されます。手動で管理したい場合は `ccm setup-hooks` / `ccm remove-hooks` を使用してください。

## 使い方

### キーバインド

| キー | 動作 | デフォルト |
|------|------|-----------|
| `prefix + Tab` | ダッシュボードをトグル | 有効 |
| `prefix + T` | ツリービューをトグル | 無効（オプトイン） |
| `prefix + C` | ccmメニューを開く | 無効（オプトイン） |

他のプラグインとの競合を避けるため、ccm 自身のキーはダッシュボードのみデフォルトで有効です。ツリービューとメニューはダッシュボード内で `t` または `m` を押してもアクセスできます。このほか、ccm は `prefix + w` を tmux のセッションツリー（`choose-tree -Zs`）に設定し、ステータスバーの ccm のエントリをクリックするとダッシュボードを開きます。

ダッシュボードのキーを変更したり、任意キーを有効化するには `~/.tmux.conf` に追加してください：

> [!IMPORTANT]
> プラグインが読み込み時に参照するオプション（`@ccm-key-*`、`@ccm-pane-labels`、`@ccm-auto-restore`）は、ccm プラグインが読み込まれるよりも**前に** `~/.tmux.conf` で設定する必要があります。`source-file` 行(手動インストール)および TPM の `run` 行(TPM インストール)よりも**前**に配置してください。後に配置すると黙って無視されます。そのほかの `@ccm-*` オプションは使うたびに読まれるので、後から設定しても反映されます。

```tmux
set -g @ccm-key-dashboard "Tab"  # デフォルト。リマップする場合に上書き(例: "F12")
set -g @ccm-key-menu "C"         # 任意: prefix + C でメニュー
set -g @ccm-key-tree "T"         # 任意: prefix + T でツリービュー
set -g @ccm-key-search "/"       # 任意: prefix + / でダッシュボードをライブフィルタ検索で開く
                                  # (日本語対応、入力でリアルタイム絞り込み、
                                  #  Enter でアタッチ、Esc でキャンセル)
```

> [!TIP]
> prefix なしの単一キーでダッシュボードをトグルする場合は `@ccm-key-dashboard-noprefix` を使います。例えば `F1` に割り当てる場合:
>
> ```tmux
> # 必ず ccm プラグインの読み込み行よりも前に配置 (上記 IMPORTANT 参照)。
> set -g @ccm-key-dashboard-noprefix "F1"
> ```
>
> `F1` で開き、もう一度 `F1` で閉じます。popup タイトルの色付き ccm ロゴもそのまま表示されます (自前で `bind-key -n F1 display-popup …` を書くこともできますが、`-T` の format 文字列を完全にコピーしないとロゴは出ません)。

> [!TIP]
> 作業しながらダッシュボードを表示し続けたい場合は、ポップアップの代わりにペインとして固定できます:
>
> ```tmux
> set -g @ccm-dashboard-dock top        # bottom も可。off（既定）はポップアップのまま
> set -g @ccm-dashboard-dock-size 40    # 窓の高さに対する割合（%、既定 40）
> set -g @ccm-dashboard-dock-close-on-open on   # 任意: プロジェクトを開いたら閉じる
> ```
>
> `prefix + Tab` で、現在の窓に横幅いっぱいのダッシュボードのペインを開閉します。窓を切り替えると付いてきて、ダッシュボードからプロジェクトを開いても開いたままです。離れた窓は元の配置に戻ります。詳しくは[ガイド](docs/guide.ja.md#ダッシュボードの固定表示)を参照してください。

### デスクトップ通知

プロジェクトの状態変化時にデスクトップ通知（macOS / Linux対応）を送信できます：

```tmux
set -g @ccm-notify "permit,completed"     # PERMITと完了時に通知
```

| 値 | 動作 |
|----|------|
| `permit,completed`（デフォルト） | 許可プロンプトと完了時に通知 |
| `permit` | 許可が必要な時に通知 |
| `completed` | 完了時に通知（Claudeのレスポンス完了） |
| `all` | 全ての状態変化 |
| `off` | 通知なし |

ccm によるアイドルセッションの自動終了と、キューに入れたメッセージの期限切れは、`off` 以外のどの値でも通知されます。[サイドキックの注意喚起](docs/guide.ja.md#サイドキックの注意喚起-いつあなたを必要としているかを知る)には別の設定があります。

通知音を有効化：

```tmux
set -g @ccm-notify-sound "on"     # デフォルト: off（macOSでは「Glass」サウンドを再生）
set -g @ccm-notify-sound-name "Ping"  # 任意: サウンドをカスタマイズ（macOSのみ）
```

#### macOS — `terminal-notifier` の導入を推奨

デフォルトでは ccm は macOS 通知に `osascript` を使用します。各通知は通知センターに追加され、ユーザーが消すまで残ります。マルチプロジェクトで長時間運用すると数百件の古い通知が蓄積し、WindowServer / NotificationCenter が高 CPU になることがあります。

`terminal-notifier` を導入するとこの問題は解消します — ccm がプロジェクトごとの group ID (`-group ccm-<project>`) で送信するため、同じプロジェクトの新しい通知は前の通知を **置き換え** ます。

```bash
brew install terminal-notifier
```

ccm が `PATH` 上の有無を自動検出して優先使用します。設定不要。

> [!IMPORTANT]
> `terminal-notifier` が初めて通知を送る際、macOS は通知許可ダイアログを表示することがあります — 許可してください。導入後に ccm 通知が届かない場合は「システム設定 → 通知 → terminal-notifier」を開き「通知を許可」が ON になっているか確認してください。通知は terminal-notifier 自身の bundle id 名義で配送されるため（使用しているターミナルエミュレータには非依存）、許可は一度で済み、Terminal.app / iTerm2 / WezTerm / kitty / ghostty いずれでも同じ動作になります。

macOS が `terminal-notifier` に通知を出させない（通知の許可を得られない）場合は、`osascript` で送るように設定します:

```tmux
set -g @ccm-notify-transport "osascript"   # デフォルト: auto（導入されていれば terminal-notifier）
```

通知センターに残った ccm 通知を一括削除（`terminal-notifier` が必要）:

```bash
ccm clear-notifications
```

削除対象は group id が `ccm-` で始まる通知のみで、ユーザーが他のスクリプト（デプロイ通知 / モニタリング等）で送った terminal-notifier 通知は影響を受けません。実際に削除した件数を表示します。

`terminal-notifier` を導入できず蓄積問題に当たった場合は、`@ccm-notify "permit"` に設定して頻度の高い COMPLETED 通知をスキップするのが良いでしょう。

#### Linux — `notify-send`

Linux では `notify-send` を使用します。macOS の `-group` のようなプロジェクト単位の重複防止機構は無いため、長時間運用時は `@ccm-notify "permit"` に設定して通知量を抑えてください。

`ccm clear-notifications` は macOS 専用です。Linux には既存通知を一覧/削除するコマンドラインAPIがないため、コマンドは「terminal-notifier is not installed」と表示して終了します。

### ステータスバー

tmuxステータスバーにプロジェクト状態を表示します。表示モードを設定：

```tmux
set -g @ccm-status-line 2     # デフォルト
```

| 値 | モード | 説明 |
|----|--------|------|
| `0` | アイコン | status-right にウィンドウ番号付きアイコンを追記（最も控えめ — 既存テーマを変えない） |
| `1` | 全表示 | ウィンドウリストを ccm 形式の色付きエントリに置換 |
| `2` | 専用行（デフォルト） | メインバー下に専用行を追加し、全プロジェクトをブランチ・ポート情報付きで表示 |

**モード 2 がデフォルト**。既存の tmux テーマをそのまま残したい場合はモード 0 が最も保守的な選択です。

![同じ 4 つのプロジェクトを表示した、モード 0・1・2 のステータスバー](assets/statusbar.svg)

モード 1 と 2 は tmux のウィンドウリストを隠して ccm のプロジェクトを表示するため、
ccm が管理していないウィンドウはバーに出ません。同じセッションで通常の tmux 作業も
行う場合は、ウィンドウリストに触れないモード 0 を選んでください。

#### 稼働中のセッションだけを表示する

登録プロジェクトが多いと大半が常に `SHELL` で、対応が必要な 1 件が埋もれます。
モード 1 と 2 は、Claude セッションが動いているウィンドウだけを表示できます:

```tmux
set -g @ccm-status-line-hide-shell on
```

`IDLE` は表示されたままです — セッションは生きていて入力を待っています。
隠れるのは `SHELL` だけです。なお、アイドルセッションは `CCM_IDLE_EXIT_TIMEOUT` 後に自動終了するため、
放置したプロジェクトはセッション終了とともにバーから消えます（アタッチして Claude が
再起動すれば戻ります）。この設定はダッシュボードと `ccm status` の表示を変えません。どちらもフォルダごとに 1 行で、
登録したウィンドウをすべて見るには `ccm status --json` を使います。

#### モード1のエントリを左側に置く

モード1は `status-right` に書き込み、tmux はこれを右寄せで描画するため、
エントリは時計の隣に並び、最優先が右端になります（幅が尽きたときに残る側です）。
左から右へ読む並びにするには:

```tmux
set -g @ccm-status-line-position left
```

エントリがバーの左側へ移動し、最優先が先頭になります。ウィンドウリストを消した
ことで空いた中央も埋まります。`status-left` には一切書き込みません — 押し出しに
使う余白は `status-right` 内にあるので、テーマの左側はそのままです。バーが狭くて
テーマの左側に潜り込んでしまう場合は、最も見たいエントリが切れるのを避けるため、
自動的に右寄せの配置を維持します。

#### モード0 — アイコン＋ウィンドウ番号

既存のstatus-rightにウィンドウ番号付きアイコンを追加。時計やバッテリー表示はそのまま保持。アクティブなプロジェクトがある場合はウィンドウ番号も表示（例: `5: PERMIT ⚠`）。全てIDLEの場合は `≡` アイコンのみ：

```
 ... 既存のstatus-right ...   5: PERMIT ⚠   14:32
                              └────────────┘
                          ウィンドウ番号 + 最高優先度の状態
```

| 優先度 | 条件 | アイコン | 色 |
|--------|------|---------|-----|
| 1（最高） | PERMITのプロジェクトあり | `⚠` | 黄 |
| 2 | BUSYのプロジェクトあり | `◉` | オレンジ |
| 3（最低） | 全てIDLE | `≡` | グレー |

アイコンをクリックするとダッシュボードが開く。

#### モード1 — 全表示（ccm形式ウィンドウリスト）

tmux標準のウィンドウリストをccm形式の色付きエントリに置換。既存のstatus-right（時計等）は保持。サイドキックがあなたを待っているウィンドウには、状態アイコンの後に黄色の `▸` が付く（`todo-react:◉▸`）。サイドキックの名前と作業中の印はモード2で表示される。

```
 weather-cli:● │ todo-react:◉ │ recipe-blog [2]:◉ │ api-server:⚠ │ 14:32
```

#### モード2 — 専用ステータス行

メインバーの下に専用ステータス行を追加。IDLEを含む全プロジェクトをgitブランチ・ポート情報付きで表示。メインバーの左右はそのままで、ウィンドウリストは隠れる。

```
 [demo]  (ウィンドウリストは非表示)                                         14:32
 ───────────────────────────────────────────────────────────────────────── (ガター)
 5:api-server (main):⚠  ·  3:recipe-blog (drafts) [2]:◉  ·  4:todo-react:◉  ·  2:weather-cli (main):●
```

| 状態 | アイコン | 色 |
|------|---------|-----|
| PERMIT | `⚠` | 黄 |
| BUSY | `◉` | オレンジ |
| IDLE | `●` | ブルー |
| SHELL | `■` | 暗グレー |

端末幅とプロジェクト数に応じて行数が自動拡張します。プロジェクトの行は最大 3 行で、収まらないエントリは表示されません。

ダークグレーのガターが既存テーマと合わない場合は、tmux オプションで配色を上書きできます:

```tmux
set -g @ccm-status-bg         "#262626"   # エントリ行の背景色
set -g @ccm-status-gutter-bg  "#1a1a1a"   # メインバーとエントリ行の間のガター（1行分）
set -g @ccm-status-fg         "#9E9E9E"   # デフォルト前景色
set -g @ccm-status-fg-dim     "#5a5a5a"   # 区切り記号やヒント表示
set -g @ccm-status-current-bg "#505050"   # 現在のプロジェクトの背景色（モード1・2）
```

モード1・2では、現在のプロジェクトを左右1文字分の空白も含めて別の背景色で表示します。エントリの幅を変えずに、現在のプロジェクトを見つけやすくします。

受理される値: 16 進カラー (`#RGB` / `#RRGGBB`)、`colour123` 形式のパレットインデックス、または名前付きカラー (`red` / `blue` / `default` 等)。無効な値はデフォルトにフォールバックします。

> [!NOTE]
> モード2は最大 5 行のステータス行を描きます（メインバー、1 行のガター、最大 3 行のプロジェクト行）。そのために `status-format` のスロット 1〜4 を設定し、それより上のスロットを 16 まで消去します。他のプラグインがこれらのインデックスを使用している場合、衝突が発生する可能性があります。

### Codex サイドキックの通知

全窓の既定値は `~/.tmux.conf` に書き、設定を再読み込みします。Codex hook の導入と信頼は別途必要です。窓の上書き、`set -gw`、`set -g` の順で優先し、未設定時の通知は off です。窓だけの例外は保存点に残りません。配達・承認の扱いは[ガイド](docs/guide.ja.md#sidekick-completion-v1)を参照してください。

```tmux
set -g @ccm-sidekick-notify on
set -g @ccm-sidekick-notify-limit 20
set -g @ccm-sidekick-notify-excerpt on
```

### ダッシュボード操作

| キー | 動作 |
|------|------|
| `↑↓` / `jk` | プロジェクト間をナビゲート |
| `Enter` | 選択プロジェクトに切替 |
| `s` | スナップショット保存 |
| `p` | プレビュー表示（`c` でクリップボードにコピー） |
| `a` | プロジェクト追加 |
| `n` | 選択プロジェクトの名前変更 |
| `g` | 既存ウィンドウを登録 |
| `r` | 削除 — [u]nregister（ウィンドウ残す）か [d]elete（閉じる。y/N 確認あり）を選択。メニューにも項目あり |
| `i` | 無視トグル — プロジェクトを隠す/戻す（[別モデルをサイドキックとして使う](docs/guide.ja.md#別モデルをサイドキックとして使うccm_ignore)参照） |
| `x` | 名前・状態を確認して Claude を一括終了（画面の安全確認付き。窓は保持） |
| `/` | プロジェクト名で検索 |
| `t` | ツリービューに切替 |
| `u` | 未配達のメッセージを確認 — 期限切れは再送または破棄、保持中は確認して破棄 |
| `w` | サイドキックの注意喚起を切替 — あなたを待っているサイドキックを強調表示（[サイドキックの注意喚起](docs/guide.ja.md#サイドキックの注意喚起-いつあなたを必要としているかを知る)参照） |
| `b` | [バックグラウンドセッションセクション](#バックグラウンドセッションセクションagent-view共存) を切替 |
| `?` / `m` | 操作と設定のメニュー。ログアウト準備・復元の続行・保存点の選択／削除・reset・Claude 終了 |
| `q` / `Esc` / `F1` | 閉じる |

`ccm exit <name>` は窓を残して Claude を終了し、`ccm stop <name>` は窓を閉じます。exit は BUSY／PERMIT を既定で拒否し、`-y` で許可します。PERMIT では Escape が保留中のツール呼び出しを拒否します。メニュー操作は確認と結果の閲覧に対応します。詳しくは[ガイド](docs/guide.ja.md#ログアウト復元復旧)を参照してください。

### CLIコマンド

```
ccm add <dir> [name]              プロジェクト追加（ウィンドウ作成+Claude起動）。<dir> が
                                  存在しない場合は作成するか確認（親ディレクトリは存在必須）
ccm open <dir>                    現在のペインでClaude起動（split-pane用）
ccm register <window> [name]      既存ウィンドウをccmプロジェクトとして登録
ccm unregister <name>             ccm管理から外す（ウィンドウは残る）
ccm rename <name> <new_name>      プロジェクト名を変更
ccm remove <name>                 プロジェクトウィンドウ削除（ウィンドウを閉じる）
ccm attach <name|number>          プロジェクトウィンドウに切替
ccm list                          管理中プロジェクト一覧
ccm status                        全プロジェクト状態表示（permission mode・ブランチ・ポート含む）
ccm status --json [name|self]     窓と相棒の状態を JSON で出力（エージェント・スクリプト向け）
ccm tree                          セッション/ウィンドウ/ペインの階層表示
ccm ports                         プロジェクトごとのリスニングポート表示
ccm capture [--copy] <name|index> ペイン内容をキャプチャ（--copy: クリップボード）
ccm dashboard [--search]          インタラクティブダッシュボードを開く
ccm search                        ダッシュボードをライブフィルタ検索モードで開く
ccm menu                          インタラクティブメニュー
ccm snapshot save|load|list|delete  スナップショット管理
ccm roles [target] [--clear]      復元したペインの役割を表示・解除
ccm prepare-logout [-y|--cancel]   保存点の保存・保護・解除
ccm finish-restore [-y]            未完了の復元を、戻った分で終える
ccm start <snapshot>              スナップショットから復元
ccm exit <name> [-y]              Claude を終了（窓とサイドキックは保持）
ccm stop <name>|--all             プロジェクトの窓を閉じる（--all は先に _autosave を保存し、このセッションの
                                  プロジェクトの窓を閉じる。保存点がその窓を含まなければ何も閉じない）
ccm send <name> <msg> [flags]     他プロジェクトのClaude Codeセッションにプロンプト送信
                                  flags: --file --stdin --no-enter --now --force --start -y --
ccm sidekick-send <msg> [flags]   このウィンドウ内のサイドキック（別エージェントCLI）にプロンプト送信
ccm spool list|cancel|clear-expired|clear-held|show|discard|resend
                                  キュー済み（store-and-forward）メッセージの確認 / 取り下げ / 未達・保持中の了解 / 再送
ccm bg list                       外部の Claude Code agent-view セッション一覧（読み取り専用）
ccm init                          対話型セットアップウィザード（フック・復元・ステータスバー）
ccm setup-hooks                   Claude Codeフックをインストール（検出精度向上）
ccm remove-hooks                  Claude Codeフックをアンインストール
ccm setup-claude-md               ~/.claude/CLAUDE.mdにccmセクションを追加
ccm remove-claude-md              ~/.claude/CLAUDE.mdからccmセクションを削除
ccm statusline                    1行ステータス出力（tmuxステータスバー用）
ccm inject-status                 tmuxステータスバー更新（内部使用）
ccm debug trace <target> [interval] [--max-time SECONDS] 状態検出のライブトレース。対象はプロジェクト、tmux ペイン/ウィンドウ、または session:index（読み取り専用）
ccm errors [--clear]              silent-exception ログの表示／クリア
ccm reset <name>                  プロジェクトの runtime 状態をリセット (最終手段の復旧)
ccm ignore [project]              ペイン(既定:現在)またはプロジェクトをccmから隠す
ccm unignore [project]            隠したペイン/プロジェクトをccmに戻す
ccm doctor [--verbose]            問題を表示。--verbose で診断の詳細をすべて表示
ccm clear-notifications           macOS 通知センターから ccm 通知を削除
```

> [!TIP]
> 多くのコマンドに短縮エイリアスがあります: `ls` (list), `st` (status), `a` (attach), `rm` (remove), `d` (dashboard), `reg` (register), `unreg` (unregister), `mv` (rename), `cap` (capture), `snap` (snapshot), `sl` (statusline)

### ステータスアイコン

![プロジェクトの状態の移り変わり: SHELL・IDLE・BUSY・PERMIT と、それぞれを次へ移すもの](assets/states.svg)

| アイコン | 状態 | 説明 |
|----------|------|------|
| ⚠ | PERMIT | ユーザーの許可待ち |
| ◉ | BUSY | Claude処理中 |
| ● | IDLE | 入力待ち |
| `* <elapsed>` | IDLE（最近完了） | BUSY/PERMIT → IDLE 遷移後 30 秒間ダッシュボードに表示される一時マーカー（アスタリスク緑、時間 dim） |
| `(bg)` | IDLE | Claude は入力待ちだが、Claude が始めた作業がまだ動いている（バックグラウンドのエージェントやコマンド、定期実行のループ、残っているプロセス）。BUSY と同じ色で Claude の状態の隣、サイドキックのバッジより前に表示。自動終了はこのウィンドウに手を出さない。ダッシュボードと `ccm status` では `(bg 9h)` のように記録された作業のうち一番古いもののおおよその経過時間を示し、ダッシュボードのプレビューに作業ごとの内訳を出す |
| `[N]` | （任意の状態、マルチペインウィンドウ） | ペイン数マーカー（角括弧 dim、数字 cyan）。ウィンドウに 2 ペイン以上ある場合に表示 |
| `⊘` | （全状態） | 非表示ペインのマーカー（dim）: `CCM_IGNORE` で ccm から除外されたペインがウィンドウ内にある |
| `▸ <name>` | （全状態） | サイドキックの印: ウィンドウ内のペインで外部エージェント CLI が動作中。居るだけなら dim、あなたを待っている間は黄色の `▸ <name> ⚠`（サイドキック hook を入れた場合。Codex と Antigravity の `agy` は画面から読む）、この 2 つは作業中も BUSY の色の `▸ <name> ◉`。サイドキックが複数なら名前ごとにその状態を示す（`▸ codex ◉,agy ⚠`）。ステータスバーのモード1は待ちだけを黄色の `▸` で示す。ウィンドウ自体の状態には影響しない |
| ■ | SHELL | シェルのみ（Claude未起動） |
| ○ | DOWN | ウィンドウ利用不可 |
| ⊘ | IGNORED | ウィンドウ内の全 Claude ペインが `CCM_IGNORE` で非表示 — ccm は意図的にその Claude を見ていないため、状態を主張しない。`ccm send` は拒否され、`ccm unignore` を案内 |

### Claude Codeフック（推奨）

より正確な状態検出のために、Claude Codeフックをインストールします：

```bash
ccm setup-hooks
```

`~/.claude/settings.json` にフックが追加され、状態変化を通知します：
- **UserPromptSubmit** → プロンプト送信時にBUSY（テキスト生成を検出）
- **PreToolUse / PostToolUse / PostToolUseFailure** → ツール実行中にBUSY
- **SubagentStart / SubagentStop** → メインの会話から届いたイベントは BUSY。サブエージェント自身から届いたイベントは別に記録され、ウィンドウを BUSY に保ちません。ターン終了後も動き続けるサブエージェントがいても IDLE になります
- **PreCompact / PostCompact** → コンテキスト圧縮中にBUSY
- **Stop / StopFailure** → Claude応答完了時にBUSY信号をクリア
- **PermissionRequest** → ツールの許可が必要な時にPERMIT
- **Notification** → 許可プロンプト/MCP elicitation 表示時にPERMIT（permission_prompt / elicitation_dialog）、アイドル通知時に信号クリア（idle_prompt）
- **SessionEnd** → セッション終了時にSHELL（/exit、Ctrl+D等）
- **PermissionDenied** → autoモードで拒否時にPERMIT（`/permissions`で再試行）

実行するシェルで `CLAUDE_CONFIG_DIR` が絶対パスに設定されていれば、`ccm setup-hooks`、`ccm remove-hooks`、`ccm setup-claude-md`、`ccm remove-claude-md` は、Claude Code と同じく `~/.claude` の代わりにそのフォルダの `settings.json` と `CLAUDE.md` を書き換えます。空や相対パスの値は拒否します。`ccm doctor` は同じ 2 つのファイルを確かめ、そのような値には警告を出して `~/.claude` を確かめます。会話の履歴、トランスクリプト、`hooks.log` は引き続き `~/.claude` から読みます。フックの自動インストールは tmux の環境で動き、通常そこにはこの変数がありません。Claude のセッションと同じ値で `ccm setup-hooks` を自分で実行し、ccm を更新したあとも実行し直してください。

サブエージェントの権限要求も、裏で動くものを含めて PERMIT と表示し、本体の会話を続けている間も消えません。要求を許可しても、そのことは ccm に知らされません。そのため、長いコマンドを許可すると、コマンドが終わってそのエージェントの次のフックが届くまで PERMIT が残ることがあります。既定では、要求から 10 分を超えた場合、画面が待機中の間はその要求を数えません。権限要求に端末の外で答える別のツールの hook を入れている場合は、ダイアログが画面に出ないことがあります。そのツールが尋ねる場所で答えてください。そのツールが、サブエージェントの要求がどのセッションで回答待ちかを書き出すなら、`set -g @ccm-approval-dir "<絶対パス>"` でそのディレクトリを指定してください。ccm は、ツールが回答待ちと伝えている間、ウィンドウを PERMIT にします。ccm の hook より先にツールが預かった要求も含みます。直近の通常の検出で、画面のダイアログも本体の会話の PERMIT も見つけていないときは、PERMIT の後ろにツールの名前を添えます（`⚠ PERMIT · <ツール名>`）。ツールの側で答えても、ccm 自身の hook が記録した PERMIT は終わりません。そちらは、そのエージェントの次の hook で消えます。詳しくは [外部の承認ツール](docs/guide.ja.md#外部の承認ツール) を見てください。

返事の文字が出る前に Esc を押すと、Stop フックも中断の記録も得られないことがあります。その場合、既定の設定では、ウィンドウが 1 分ほど BUSY のままになることがあります。

ccm はフック非依存のフォールバックを備えており、Claude Code がセッション途中でフック発火を停止しても検出が継続します:

- **JSONL セッションログ心拍**: プロジェクトの最新 `~/.claude/projects/<project>/<session-id>.jsonl` に user/assistant レコードがあればセッション稼働中の証拠（housekeeping レコードは除外）
- **許可ダイアログのフッター検出**: 許可フッター（`Esc to cancel · Tab to amend`、順序はどちらでも）をペインから直接検出
- **`~/.claude/hooks.log` 肥大化カナリア**: このファイルが 100MB を超えると silent fail の原因になるため警告表示。先にコピーを保存してから `: > ~/.claude/hooks.log` で空にします

フックの状態はダッシュボードのフッターに表示されます（Hooks: ON/OFF）。`ccm status` はフックが利用できない場合の Hooks: OFF と診断上の警告を表示し、正常時の Hooks: ON 行は省きます。既にインストール済みの場合、`ccm setup-hooks` は再インストールをスキップします。ccm を別のパスに移した場合は、新しいパスのフックが改めてインストールされます。古いパスのフックは一覧で示されるので、設定ファイルから手で削除してください。

削除するには: `ccm remove-hooks`

### スナップショット

プロジェクトを保存し、後から窓をロード：

```bash
ccm snapshot save my-workspace
ccm snapshot list
ccm start my-workspace
```

`_autosave` は 2 分ごととプロジェクト操作時に更新されます。同内容や保護中は上書きしません。`ccm prepare-logout` で保存点を保存・保護し、`ccm prepare-logout --cancel` で解除します。単一の管理セッションに対応します。v2 は分割・cwd・役割を利用者のログインシェルで復元し、シェルの起動ファイルも通常どおり実行します。ログアウト前に `ccm prepare-logout`、ログイン後に `ccm start _autosave` を実行し、必要な窓を開いて、予約した主ペイン、または役割を正常に読めて主ペインの予約がない場合は候補のシェルで Claude を再開します。サイドキックは `ccm roles` の案内に従って手で再開します。同じ環境に tmux-resurrect の復元を重ねないでください。

```bash
ccm start _autosave   # 前回のセッションを復元
```

#### tmux起動時の自動復元

tmux起動時に最後の `_autosave` スナップショットを自動復元：

```tmux
set -g @ccm-auto-restore "on"    # デフォルト: off
```

有効にすると、tmux起動時にTPM経由で `_autosave` スナップショットを自動ロードします（既にccmプロジェクトがある場合と、`_autosave` の保存元である別の tmux サーバーが動いている場合はスキップ）。

### アイドル自動終了

一定時間IDLEのままのClaude Codeセッションは自動的に終了し、システムリソースを解放します。いま見ているウィンドウは対象外です。終了したプロジェクトを ccm で開くと（`ccm attach`、またはダッシュボードかツリービューで Enter）、Claude Codeが `--continue` で自動再起動し、会話を再開します。

```tmux
set -g @ccm-idle-timeout "10"    # 分（デフォルト: 10、0で無効化）
```

### ダッシュボードプレビューパネル

選択中のプロジェクトのターミナル内容をプロジェクトリストの横にライブ表示します：

```tmux
set -g @ccm-preview "on"              # デフォルト: off
set -g @ccm-preview-position "right"  # または "bottom"
set -g @ccm-lang "en"               # en / ja
```

カーソル移動で即座に更新され、自動リフレッシュもされます。ANSIカラー（256色、RGB）に対応。端末幅80列以上（右配置）または高さ20行以上（下配置）が必要です。ダッシュボードメニュー（`m`）からもトグル可能。

### Claude Code自動起動

SHELL状態（Claude Codeが終了済み）のプロジェクトを `ccm attach`、ダッシュボード、ツリービューのいずれかで開くと、ccmが自動的に `--continue` 付きでClaude Codeを再起動し、会話を再開します（既にあるシェルへは常に `--continue`。素の `claude` を打つのは `ccm add` だけで、それもそのディレクトリにまだ会話が無いと ccm が確認できたときに限ります。`--continue` の後ろにフォールバックは繋がないので、再開に失敗したときは黙って新しい会話を始めるのではなく、その理由が画面に残ります）。コマンドを打つ直前にウィンドウを読み直し、その時点で既にClaude Codeを載せたペインがある場合（アップデートによるその場での再起動など）や、シェルプロンプトと確認できるペインが無い場合は何も打ちません。

```tmux
set -g @ccm-auto-start "on"     # デフォルト: on（"off"で無効化）
```

ダッシュボードメニュー（`m`）からも設定可能です。

### バックグラウンドセッションセクション（agent-view共存）

Claude Code 2.1.139 で導入された agent view（`claude agents` / `claude --bg` / `claude attach`）は、ユーザーごとの supervisor daemon の下で複数セッションを実行します。ccm はこれら外部セッションをプロジェクト一覧の下に読み取り専用セクションとして表示できるため、tmux 管理下のプロジェクトと daemon 管理下のバックグラウンドセッションを 1 つのダッシュボードで俯瞰できます。

```tmux
set -g @ccm-bg-section "always"   # デフォルト: off
```

デフォルトはオフ（「window = project」運用には影響なし）。ダッシュボードで `b` を押すと一時的にトグル（設定は永続化しない）、`always` にすると常時表示されます（ダッシュボードメニュー `m` からも切替可能）。bg 行で `Enter` を押すと新規 tmux ウィンドウ（ccm 管理外）が開き `claude attach <short>` が自動実行されます。このセッションにその会話へ attach 済みのウィンドウが 1 つあるときは、`Enter` でそこへ移ります。attach 用のウィンドウは ccm のプロジェクトではないので、自動起動の対象になりません。ccm は daemon の `roster.json` と各セッションの `state.json` を観察するだけで、dispatch / stop などのライフサイクル操作は `claude` CLI の責務のまま残しています。ダッシュボード外では `ccm bg list` で同じ情報を取得できます。プロジェクトの最新の会話が `/bg` でバックグラウンドセッションに引き継がれ、CLI がそのセッションをまだ生きていると判断する間は、`claude --continue` はそこで新規セッションを始めます。ccm はそれをダッシュボード・`ccm status` / `ccm doctor`・attach 時に起動コマンドを打った直後に知らせ、`claude attach` / `claude stop` という出口を示します。

### アンチフリッカー

ccmはtmux内でのClaude CodeのUIフリッカーを軽減するため、`CLAUDE_CODE_NO_FLICKER=1` を自動設定します。ユーザー側の設定は不要です。

## Tips

### Claude Codeに他プロジェクトの存在を教える

デフォルトでは、各Claude Codeセッションは他のプロジェクトの存在を知りません。`ccm setup-claude-md` を実行すると、グローバル設定ファイル（`~/.claude/CLAUDE.md`）にccmセクションが追記され、これを改善できます：

```bash
ccm setup-claude-md     # ~/.claude/CLAUDE.md にccmセクションを追加
ccm remove-claude-md    # ccmセクションを削除
```

このセクションは、すべてのClaude Codeセッションに2つのことを教えます。

**他プロジェクトの発見と参照** — `ccm list` / `ccm status` / `ccm capture`。これにより、あるライブラリが別のプロジェクトでどう使われているかを調べたり、別プロジェクトの `CLAUDE.md` を読んだりできます。`ccm capture` は分割ウィンドウにも対応しており、各ペインを実行中のプロセス名付きでキャプチャするため、**自分自身のプロジェクト**を指定すれば Claude セッションが隣のペインを読むこともできます。

**`ccm send` によるプロンプト送信** — こちらは**書き込み**を行うため、実行前に知っておく価値があります。他プロジェクトのClaude Codeセッションにプロンプトを打ち込むコマンドです。安全性を担保する state ポリシーも併せて教えられます。とりわけ、permission ダイアログを表示しているセッションには `--force` を付けても決して送信されません。

`ccm setup-claude-md` は書き込み前に全文を表示して確認を求めるため、実際に何が追加されるかをその場で確認できます。ファイルに文面の異なる ccm セクション（以前のバージョンが追加したものなど）がすでにある場合は、差分を表示し、確認のうえでそのセクションを置き換えます。そのようなセクションは `ccm doctor` でも報告されます。

### tmuxセッションでプロジェクトをカテゴリ分け

tmuxセッションを分けることで、プロジェクトを文脈ごとにグループ化できます（例: 業務、OSS、趣味）。`ccm add` は現在のセッションにプロジェクトウィンドウを作成し、ダッシュボードとステータスバーには全セッションのプロジェクトが表示されます。

```bash
tmux new-session -s work       # 業務プロジェクト
tmux new-session -s oss        # OSSプロジェクト

# 各セッション内で通常通りプロジェクトを追加:
ccm add ~/code/auth-service
ccm add ~/code/dashboard-ui

# セッション間の切り替え:
tmux switch-client -t oss      # tmux標準のセッション切り替え
```

> [!TIP]
> スナップショットとの併用も効果的です。スナップショット保存は単一の管理セッションに対応し、管理プロジェクトが複数セッションにある場合は拒否します。

## 仕組み

- プロジェクトはtmuxウィンドウの `@ccm_project` / `@ccm_dir` タグで管理
- Claude Codeの状態はフック信号＋プロセスツリー検査で検出（プロンプトパターンマッチも補助的に使用）
- 完了マーカー（`* <elapsed>`）はBUSY/PERMIT → IDLE遷移後に30秒間ダッシュボードに表示
- tmuxテーマとの併用に対応（status-rightの変更を自動検出）

## アンインストール

> [!IMPORTANT]
> 手順1を**最初に**、ccm がまだインストールされている状態で実行してください。ccm が Claude Code 側の設定に加えた変更を元に戻す操作であり、プラグインディレクトリを削除した後では、元に戻すためのコマンド自体が失われます。

1. Claude Code から ccm を切り離す：
   ```bash
   ccm remove-hooks        # ~/.claude/settings.json から ccm のフックを削除
   ccm remove-claude-md    # ~/.claude/CLAUDE.md から ccm セクションを削除
   # サイドキック attention フックを導入していた場合のみ（ガイドの機能）:
   ccm remove-sidekick-hooks kimi
   ccm remove-sidekick-hooks grok
   ccm remove-sidekick-hooks codex
   ```
   フックはプラグインディレクトリへの絶対パスで登録されるため、残したままにすると Claude Code が存在しないスクリプトを毎イベント実行しようとし続けます。`CLAUDE.md` のセクションも、削除済みのコマンドを使うよう各セッションに指示し続けることになります。

2. `~/.tmux.conf` から削除：
   ```tmux
   # この行を削除:
   set -g @plugin 'yohasebe/tmux-ccm'
   # または source-file の場合:
   # source-file ~/.tmux/plugins/tmux-ccm/ccm.tmux.conf
   ```

3. ccm が設定したステータス行、キーバインド、tmux フックは、すでに動いている tmux サーバーには、そのサーバーが次に終了するまで残ります。`~/.tmux.conf` の再読み込みでは消えません。そのあとに起動したサーバーには残りません。

4. ccm のファイルを削除：
   ```bash
   # 一時ファイル
   rm -rf "${TMPDIR:-/tmp}/ccm-$(id -u)"

   # ランタイムデータ（スナップショットを含む）。残したい場合はこの行を省く
   rm -rf ~/.local/share/ccm
   ```

## ドキュメント

- [ユーザーガイド](docs/guide.ja.md) — 導入、日常の操作、送信と通知への対処
- [診断参照](docs/diagnostics.ja.md) — 状態検出、環境変数、ログ、詳しい調査手順
- [English README](README.md) / [User Guide](docs/guide.md)

## ライセンス

MIT
