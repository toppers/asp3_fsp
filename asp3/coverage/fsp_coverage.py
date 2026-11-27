#!/usr/bin/env python3
#
#  TOPPERS/ASP3 + Renesas FSP 実機カバレッジ取得ツール
#
#  ASP3_COVERAGE=ON でビルドした ELF（clang ソースベースカバレッジ）を実機で
#  走らせ，J-Link 経由でカウンタを読み出して llvm-cov のレポートにする．
#  ターゲット側にランタイムは置かず，.profraw はホスト側で ELF と RAM ダンプ
#  から組み立てる．手順は同じディレクトリの README.md を参照．
#
#    fsp_coverage.py info   --elf ELF
#    fsp_coverage.py flash  --elf ELF --device DEV
#    fsp_coverage.py start  --elf ELF --device DEV
#    fsp_coverage.py dump   --elf ELF --device DEV -o OUT.profraw
#    fsp_coverage.py report --elf ELF PROFRAW... [--html DIR] [--lcov FILE]
#
#  .profraw の形式は LLVM の版に紐づく（本ツールは raw version 10 = LLVM 21 系）．
#  ツールチェーンを上げて llvm-profdata が読めなくなったら PROFRAW_VERSION と
#  ヘッダ構成（compiler-rt の InstrProfData.inc）を見直すこと．
#
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile

PROFRAW_VERSION = 10
PROFDATA_RECORD_SIZE = 48       # 32ビットターゲットでの __llvm_profile_data のサイズ
SEC_CNTS = '__llvm_prf_cnts'
SEC_BITS = '__llvm_prf_bits'
SEC_DATA = '__llvm_prf_data'
SEC_NAMES = '__llvm_prf_names'


def die(msg):
    print('fsp_coverage: error: ' + msg, file=sys.stderr)
    sys.exit(1)


#
#  ELF（32ビット・リトルエンディアン）の読み出し
#
class Elf:
    def __init__(self, path):
        self.path = path
        try:
            d = open(path, 'rb').read()
        except OSError as e:
            die(str(e))
        if d[:4] != b'\x7fELF' or d[4] != 1 or d[5] != 1:
            die(path + ': not a 32-bit little-endian ELF')
        self.d = d
        shoff, = struct.unpack_from('<I', d, 0x20)
        shentsize, shnum, shstrndx = struct.unpack_from('<HHH', d, 0x2E)
        hdrs = [struct.unpack_from('<10I', d, shoff + i * shentsize) for i in range(shnum)]
        stroff = hdrs[shstrndx][4]
        # name -> (addr, size, 内容)．NOBITS(8) は内容なし
        self.sections = {}
        symtab = None
        for name, typ, _flags, addr, off, size, link, *_ in hdrs:
            n = d[stroff + name:d.index(b'\0', stroff + name)].decode()
            self.sections[n] = (addr, size, b'' if typ == 8 else d[off:off + size])
            if typ == 2:        # SHT_SYMTAB
                symtab = (off, size, hdrs[link][4])
        self.symbols = {}
        if symtab:
            off, size, strtab = symtab
            for o in range(off, off + size, 16):
                name, value, _size, _info, _other, _shndx = struct.unpack_from('<IIIBBH', d, o)
                if name:
                    n = d[strtab + name:d.index(b'\0', strtab + name)].decode()
                    self.symbols[n] = value
        phoff, = struct.unpack_from('<I', d, 0x1C)
        phentsize, phnum = struct.unpack_from('<HH', d, 0x2A)
        # ファイル上に実体のある PT_LOAD: (物理アドレス, 内容)
        self.loads = []
        for i in range(phnum):
            typ, off, _va, pa, fsz, *_ = struct.unpack_from('<8I', d, phoff + i * phentsize)
            if typ == 1 and fsz:
                self.loads.append((pa, d[off:off + fsz]))

    def region(self, name):
        """リンカスクリプト（memory_regions.lld）が定義する領域の (先頭, 長さ)"""
        try:
            return self.symbols[name + '_START'], self.symbols[name + '_LENGTH']
        except KeyError:
            die(f'{self.path}: symbol {name}_START/{name}_LENGTH not found')

    def coverage_layout(self):
        for n in (SEC_CNTS, SEC_DATA, SEC_NAMES):
            if n not in self.sections:
                die(f'{self.path}: section {n} not found '
                    '(not built with -DASP3_COVERAGE=ON?)')
        cnts = self.sections[SEC_CNTS][:2]
        bits = self.sections.get(SEC_BITS, (0, 0, b''))[:2]
        if self.sections[SEC_DATA][1] % PROFDATA_RECORD_SIZE or cnts[1] % 8:
            die(f'{self.path}: unexpected coverage section size '
                '(profile format changed?)')
        return cnts, bits


def make_profraw(elf, counters, bits):
    """ELF の静的セクションと RAM ダンプから .profraw を組み立てる"""
    (caddr, csize), (baddr, bsize) = elf.coverage_layout()
    daddr, dsize, data = elf.sections[SEC_DATA]
    naddr, nsize, names = elf.sections[SEC_NAMES]
    if len(counters) != csize or len(bits) != bsize:
        die(f'dump size mismatch: counters {len(counters)}/{csize}, '
            f'bitmap {len(bits)}/{bsize}')

    def pad(n):
        return bytes(7 & (8 - n % 8))

    magic = (255 << 56 | ord('l') << 48 | ord('p') << 40 | ord('r') << 32 |
             ord('o') << 24 | ord('f') << 16 | ord('R') << 8 | 129)   # 32ビット用
    header = struct.pack(
        '<16Q', magic, PROFRAW_VERSION,
        0,                                      # BinaryIdsSize
        dsize // PROFDATA_RECORD_SIZE,          # NumData
        0, csize // 8, 0,                       # カウンタ前後のパディングなし
        bsize, len(pad(bsize)),
        nsize,
        (caddr - daddr) & 0xFFFFFFFF,           # CountersDelta
        (baddr - daddr) & 0xFFFFFFFF if bsize else 0,   # BitmapDelta
        naddr,                                  # NamesDelta
        0, 0,                                   # NumVTables, VNamesSize
        1)                                      # ValueKindLast
    return header + data + counters + bits + pad(bsize) + names + pad(nsize)


#
#  J-Link
#
class JLink:
    def __init__(self, args):
        self.exe = shutil.which(args.jlink_exe)
        if not self.exe:
            die(f'{args.jlink_exe} not found (use --jlink-exe)')
        if not args.device:
            die('--device is required (e.g. R7KA8M2JF_CPU0)')
        self.base = [self.exe, '-NoGui', '1', '-ExitOnError', '1', '-device', args.device,
                     '-if', 'SWD', '-speed', str(args.speed), '-autoconnect', '0']
        if args.jlink_sn:
            self.base += ['-SelectEmuBySN', args.jlink_sn]
        self.verbose = args.verbose

    def run(self, commands):
        """コマンド列を実行して出力を返す．JLinkExe は失敗しても終了コード 0 を
           返すことがあるので，呼び出し側が出力や生成物で成否を確かめること"""
        with tempfile.NamedTemporaryFile('w', suffix='.jlink', delete=False) as f:
            f.write('\n'.join(['connect'] + commands + ['exit']) + '\n')
        try:
            r = subprocess.run(self.base + ['-CommandFile', f.name],
                               capture_output=True, text=True, errors='replace', timeout=600)
        finally:
            os.unlink(f.name)
        out = r.stdout + r.stderr
        if self.verbose:
            print(out)
        if r.returncode != 0 or 'Script processing completed' not in out:
            tail = '\n'.join(out.strip().splitlines()[-15:])
            die(f'JLinkExe failed (exit code {r.returncode}):\n{tail}')
        return out

    def read_cmds(self, tmpdir, regions):
        """regions: [(名前, アドレス, サイズ)] を読み出す savebin コマンド列"""
        return [f'savebin {os.path.join(tmpdir, n)} 0x{a:x} 0x{s:x}' for n, a, s in regions if s]

    @staticmethod
    def collect(tmpdir, regions):
        out = {}
        for n, a, s in regions:
            p = os.path.join(tmpdir, n)
            data = open(p, 'rb').read() if s and os.path.exists(p) else b''
            if len(data) != s:
                die(f'could not read {s} bytes at 0x{a:08x} from the target')
            out[n] = data
        return out


def coverage_regions(elf):
    (caddr, csize), (baddr, bsize) = elf.coverage_layout()
    return [('cnts.bin', caddr, csize), ('bits.bin', baddr, bsize)]


def cmd_info(args):
    elf = Elf(args.elf)
    (caddr, csize), (baddr, bsize) = elf.coverage_layout()
    print(f'functions : {elf.sections[SEC_DATA][1] // PROFDATA_RECORD_SIZE}')
    print(f'counters  : {csize // 8} (0x{caddr:08x}, {csize} bytes)')
    if bsize:
        print(f'MC/DC bits: 0x{baddr:08x}, {bsize} bytes')
    else:
        print('MC/DC bits: none (built without ASP3_COVERAGE_MCDC)')


def cmd_flash(args):
    """コードフラッシュ領域（FLASH）だけを書き込む．オプション設定領域は書かず，
       実機の値と ELF の値を比べて食い違いを警告するだけにする"""
    elf = Elf(args.elf)
    elf.coverage_layout()
    fstart, flen = elf.region('FLASH')
    rstart, rlen = elf.region('RAM')
    image = bytearray()
    others = []
    for pa, data in elf.loads:
        if fstart <= pa and pa + len(data) <= fstart + flen:
            end = pa - fstart + len(data)
            if len(image) < end:
                image.extend(b'\xff' * (end - len(image)))
            image[pa - fstart:end] = data
        elif not (rstart <= pa < rstart + rlen):
            others.append((pa, data))
    if not image:
        die('no loadable data in the FLASH region')
    jl = JLink(args)
    with tempfile.TemporaryDirectory() as tmp:
        img = os.path.join(tmp, 'codeflash.bin')
        open(img, 'wb').write(image)
        regions = [(f'opt{i}.bin', pa, len(data)) for i, (pa, data) in enumerate(others)]
        out = jl.run(['r', f'loadbin {img} 0x{fstart:x}', f'verifybin {img} 0x{fstart:x}'] +
                     jl.read_cmds(tmp, regions))
        if 'Verify successful' not in out:
            die('flash verify did not succeed (rerun with -v for the J-Link log)')
        print(f'flashed {len(image)} bytes at 0x{fstart:08x}, verify OK')
        got = jl.collect(tmp, regions)
        for (name, pa, _size), (_pa, data) in zip(regions, others):
            if got[name] != data:
                print(f'warning: 0x{pa:08x} (not written by this tool): '
                      f'target={got[name].hex()} elf={data.hex()}', file=sys.stderr)
    print('target is halted after reset; run "start" to begin a measurement')


def cmd_start(args):
    """リセットし，カウンタ領域をゼロクリアしてから実行を開始する"""
    elf = Elf(args.elf)
    regions = coverage_regions(elf)
    jl = JLink(args)
    with tempfile.TemporaryDirectory() as tmp:
        cmds = ['r']
        for n, a, s in regions:
            if s:
                # loadbin は拡張子でファイル形式を判定するので .bin にする
                z = os.path.join(tmp, n + '.zero.bin')
                open(z, 'wb').write(bytes(s))
                cmds.append(f'loadbin {z} 0x{a:x}')
        # 実行開始前に読み戻して，本当にゼロになったことを確かめる
        jl.run(cmds + jl.read_cmds(tmp, regions) + ['go'])
        got = JLink.collect(tmp, regions)
    for n, a, s in regions:
        if any(got[n]):
            die(f'region 0x{a:08x} is not zero after clearing')
    print('counters cleared, target running')


def cmd_dump(args):
    """一時停止してカウンタ領域を読み出し，実行を再開して .profraw を書く"""
    elf = Elf(args.elf)
    regions = coverage_regions(elf)
    jl = JLink(args)
    with tempfile.TemporaryDirectory() as tmp:
        jl.run(['halt'] + jl.read_cmds(tmp, regions) + ['go'])
        got = JLink.collect(tmp, regions)
    raw = make_profraw(elf, got['cnts.bin'], got['bits.bin'])
    open(args.output, 'wb').write(raw)
    c = got['cnts.bin']
    nonzero = sum(1 for i in range(0, len(c), 8) if any(c[i:i + 8]))
    print(f'{args.output}: {len(c) // 8} counters, {nonzero} nonzero'
          + (f', {sum(bin(b).count("1") for b in got["bits.bin"])} MC/DC bits set'
             if got['bits.bin'] else ''))
    if nonzero == 0:
        print('warning: all counters are zero (did the target run after "start"?)',
              file=sys.stderr)


def llvm_tool(args, name):
    cands = [args.llvm_bin, os.environ.get('ARM_TOOLCHAIN_PATH'),
             os.environ.get('ARM_LLVM_TOOLCHAIN_PATH')]
    for d in cands:
        if d and os.path.exists(os.path.join(d, name)):
            return os.path.join(d, name)
    p = shutil.which(name)
    if not p:
        die(f'{name} not found (use --llvm-bin or set ARM_TOOLCHAIN_PATH)')
    return p


def run_tool(cmd, **kw):
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        die(f'{os.path.basename(cmd[0])} failed (exit code {r.returncode})')
    return r


def fix_lcov(text):
    """行データ(DA)の無い行に付いた分岐レコード(BRDA)を落とす．llvm-cov export は
       マクロ展開内の分岐でこれを出し，lcov 2.x の genhtml がエラーで止まる"""
    out, rec, dropped = [], [], 0
    for line in text.splitlines(keepends=True):
        rec.append(line)
        if not line.startswith('end_of_record'):
            continue
        da = {x[3:].split(',')[0] for x in rec if x.startswith('DA:')}
        keep = [x for x in rec
                if not (x.startswith('BRDA:') and x[5:].split(',')[0] not in da)]
        dropped += len(rec) - len(keep)
        br = [x for x in keep if x.startswith('BRDA:')]
        hit = sum(1 for x in br if x.rstrip().split(',')[3] not in ('-', '0'))
        out += [f'BRF:{len(br)}\n' if x.startswith('BRF:') else
                f'BRH:{hit}\n' if x.startswith('BRH:') else x for x in keep]
        rec = []
    return ''.join(out + rec), dropped


def cmd_report(args):
    elf = Elf(args.elf)
    _cnts, (_baddr, bsize) = elf.coverage_layout()
    mcdc = bsize > 0
    profdata_tool = llvm_tool(args, 'llvm-profdata')
    cov = llvm_tool(args, 'llvm-cov')
    ignore = [f'-ignore-filename-regex={r}' for r in args.ignore_filename_regex]
    with tempfile.TemporaryDirectory() as tmp:
        profdata = args.profdata or os.path.join(tmp, 'merged.profdata')
        run_tool([profdata_tool, 'merge', '-sparse', *args.profraw, '-o', profdata])
        common = [args.elf, f'-instr-profile={profdata}', *ignore]
        run_tool([cov, 'report', *common] + (['-show-mcdc-summary'] if mcdc else []))
        if args.html:
            run_tool([cov, 'show', *common, '-format=html', f'-output-dir={args.html}',
                      '-show-branches=count'] + (['-show-mcdc'] if mcdc else []),
                     stdout=subprocess.DEVNULL)
            print(f'HTML report: {os.path.join(args.html, "index.html")}')
        if args.lcov:
            r = run_tool([cov, 'export', *common, '-format=lcov'],
                         capture_output=True, text=True)
            text, dropped = fix_lcov(r.stdout)
            open(args.lcov, 'w').write(text)
            print(f'lcov tracefile: {args.lcov} '
                  f'({dropped} branch records without line data dropped; MC/DC not included)')


def main():
    ap = argparse.ArgumentParser(
        description='On-target coverage for TOPPERS/ASP3 + Renesas FSP (clang, J-Link)')
    sub = ap.add_subparsers(dest='cmd', required=True)

    def add(name, func, help_, jlink):
        p = sub.add_parser(name, help=help_)
        p.set_defaults(func=func)
        p.add_argument('--elf', required=True, help='ELF built with -DASP3_COVERAGE=ON')
        if jlink:
            p.add_argument('--device', help='J-Link device name, e.g. R7KA8M2JF_CPU0')
            p.add_argument('--jlink-sn', help='J-Link serial number (when several are connected)')
            p.add_argument('--jlink-exe', default='JLinkExe')
            p.add_argument('--speed', type=int, default=4000, help='SWD speed in kHz')
            p.add_argument('-v', '--verbose', action='store_true', help='print the J-Link log')
        return p

    add('info', cmd_info, 'show the coverage layout of an ELF', False)
    add('flash', cmd_flash, 'program the code flash region only (option settings untouched)', True)
    add('start', cmd_start, 'reset, clear the counters and run', True)
    p = add('dump', cmd_dump, 'read the counters and write a .profraw (target keeps running)', True)
    p.add_argument('-o', '--output', required=True, help='output .profraw')
    p = add('report', cmd_report, 'merge .profraw files and report with llvm-cov', False)
    p.add_argument('profraw', nargs='+', help='.profraw files written by "dump"')
    p.add_argument('--html', metavar='DIR', help='write an llvm-cov HTML report (includes MC/DC)')
    p.add_argument('--lcov', metavar='FILE', help='write an lcov tracefile for genhtml')
    p.add_argument('--profdata', metavar='FILE', help='keep the merged .profdata')
    p.add_argument('--ignore-filename-regex', action='append', default=[], metavar='REGEX',
                   help='exclude source files (repeatable), e.g. "/ra/|/ra_gen/"')
    p.add_argument('--llvm-bin', help='directory of llvm-cov/llvm-profdata '
                   '(default: $ARM_TOOLCHAIN_PATH, $ARM_LLVM_TOOLCHAIN_PATH, PATH)')

    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
