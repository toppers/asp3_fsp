# 実機カバレッジ計測（EK-RA8M2）

clang のソースベースカバレッジを使い、実機で走らせたコードのカバレッジを取得する。
行・関数・分岐（条件単位）に加えて、オプションで MC/DC も取れる。

- ターゲット側にランタイムやソース変更は要らない。計測ビルドの ELF を書き込み、
  RAM 上のカウンタを J-Link で読み出して、ホスト側で `.profraw` を組み立てる。
- 必要なもの: ARM Toolchain for Embedded（clang、`llvm-cov`／`llvm-profdata` 同梱）、
  SEGGER J-Link（`JLinkExe`）、Python 3。lcov の HTML を使う場合は `lcov`。
- 動作確認: EK-RA8M2 + ATfE 21.1.1 + オンボード J-Link。EK-RA6M5 は未確認。

## 構成

| ファイル | 役割 |
|---|---|
| `../asp3_fsp.cmake` の `asp3_fsp_setup_coverage()` | `-DASP3_COVERAGE=ON` で計測フラグと追加リンカスクリプトを有効化 |
| `coverage_sections.lld` | 計測用セクションを FSP の FLASH／RAM に配置 |
| `fsp_coverage.py` | 書き込み、カウンタのクリア・読み出し、レポート生成 |

## 手順

以下は `ek_ra8m2/sample/` で実行する。

### 1. 計測ビルド

```bash
export ARM_TOOLCHAIN_PATH=<ATfE>/bin
cmake -S . -B build/Coverage -G Ninja -DCMAKE_TOOLCHAIN_FILE=cmake/llvm.cmake \
      -DCMAKE_BUILD_TYPE=Debug -DASP3_COVERAGE=ON -DASP3_COVERAGE_MCDC=ON
cmake --build build/Coverage
```

- `ASP3_COVERAGE_MCDC` は MC/DC が不要なら省く。
- カーネル（`libasp3.a`）・FSP・アプリのすべての C ソースが計測対象になる。
- 通常ビルドとは別のビルドディレクトリにすること。`ASP3_COVERAGE` を指定しない
  ビルドは従来と同じ。

### 2. 書き込みと計測開始

```bash
COV="python3 ../../asp3/coverage/fsp_coverage.py"
ELF=build/Coverage/asp3_fsp.elf
DEV="--device R7KA8M2JF_CPU0"        # J-Link が複数あるときは --jlink-sn <番号> を足す

$COV flash --elf $ELF $DEV           # コードフラッシュ領域だけを書き込む
$COV start --elf $ELF $DEV           # リセット → カウンタをゼロクリア → 実行
```

- `flash` はオプション設定領域（OFS など）を書かない。実機の値が ELF と違えば
  警告だけ出す。VS Code のデバッガなど、ふだんの方法で書き込んでもよい。
- **計測は必ず `start` から始める。** カウンタ領域はスタートアップでクリアされず、
  リセットをまたいで前回の値が残る（電源投入直後は不定値）。

### 3. テストを実行して読み出す

```bash
$COV dump --elf $ELF $DEV -o run1.profraw
```

- 一時停止して読み出し、すぐ再開する。何度でも取れ、値は `start` からの累積になる。
- テストを分けて取りたいときは、テストごとに `start` → 実行 → `dump` を繰り返し、
  できた `.profraw` を次の `report` にまとめて渡す。

### 4. レポート

```bash
$COV report --elf $ELF run1.profraw                     # 集計表を表示
$COV report --elf $ELF run1.profraw --html cov-html     # llvm-cov の HTML（MC/DC つき）
$COV report --elf $ELF run1.profraw --lcov run1.info    # lcov 形式
genhtml run1.info -o lcov-html --branch-coverage
```

- FSP や生成コードを除くには `--ignore-filename-regex '/ra/|/ra_gen/'` を足す。
- `.profraw` は、それを取った ELF とだけ組み合わせられる。再ビルドしたら取り直す。

## 読み方と制約

- **分岐**: `a && b` のような複合条件は、`a`・`b` それぞれの真／偽が記録される。
- **MC/DC**: 対象は `&&`／`||` を含む判定だけ。HTML で判定ごとの実行済み組み合わせと、
  各条件の達成状況が見られる。lcov 形式には MC/DC は入らない（LLVM 21.1.1）。
- **genhtml の全体集計は参考値**: ヘッダのインライン関数が重複して数えられ、
  `llvm-cov report` の数字と合わない。全体の数字は `report` の表を使う。
- **アセンブリは対象外**（ディスパッチャなど）。
- **実行時間が変わる**: 計測コードが入るので、性能評価とは別ビルドで行う。
  サイズの目安（sample1、MC/DC つき）: text 34.7 KB → 96.2 KB、RAM +15 KB。
- **版依存**: `.profraw` の形式は LLVM の版に紐づく（本ツールは raw version 10）。
  ツールチェーン更新後に `llvm-profdata` が読めなくなったら `fsp_coverage.py` を見直す。
- カウンタの更新は割込みに対して排他していない。実行の有無（0 か否か）は
  正しく取れるが、実行回数は割込みと競合すると取りこぼすことがある。
