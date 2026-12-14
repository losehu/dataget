"""Offline checks for the append-only episode index (no mount, no cameras, no arm).

Run from ~/piper_teleop_cat_door with the app's venv:
    /home/<user>/piper_teleop_cat/.venv-py310/bin/python test_library_offline.py

2026-12-11 的根因：按一下录制 -> library.reserve() -> 把 3.64 MB 的 manifest.json
整份重写 + fsync，而它在 sshfs（WiFi）上，实测 773~945 ms，还是在 Tk 的 UI 线程上同步做的。
UI 线程是唯一刷新 ui_heartbeat 的地方，LubanCat 看门狗的 ui_lease 正好是 800 ms ——
于是按录制 = 饿死自己的心跳 = Cat 锁停从臂 = 跟随当场停 = 录制报「样本间隔超过 300 ms」。
这里锁住的就是「一次按录制的写入量必须和已有条目数无关」。
"""
import json
from pathlib import Path
import sys
import tempfile
import time
import types

sys.path.insert(0, '.')
import library as L

ok = lambda name: print('PASS', name)
QUALITY = {'issues': ['x' * 1800]}          # 和线上条目差不多大（平均 2.2 KB）


def legacy_manifest(folder, count):
    """造一份老格式的 manifest.json，模拟线上那 1087 条。"""
    episodes = [{'id': i, 'file': 'raw/episode_%06d.hdf5' % i, 'status': 'accepted',
                 'frames': 500, 'quality': QUALITY} for i in range(1, count + 1)]
    (Path(folder) / 'manifest.json').write_text(
        json.dumps({'next_id': count + 1, 'episodes': episodes}, ensure_ascii=False))


with tempfile.TemporaryDirectory() as folder:
    legacy_manifest(folder, 1000)
    size_before = (Path(folder) / 'manifest.json').stat().st_size
    assert size_before > 1_800_000, size_before

    lib = L.Library(folder)
    assert len(lib.data['episodes']) == 1000
    assert lib.data['next_id'] == 1001
    assert (Path(folder) / 'manifest.jsonl').exists(), '启动时应当自动迁移到追加日志'
    ok('迁移: 旧 manifest.json 原样读进来，1000 条一条不少，next_id 不变')

    # —— 核心回归：一次 reserve 的写入量必须 O(1)，不能 O(条目数) ——
    log = Path(folder) / 'manifest.jsonl'
    before = log.stat().st_size
    start = time.monotonic()
    idx = lib.reserve()
    appended = log.stat().st_size - before
    elapsed = (time.monotonic() - start) * 1000
    assert idx == 1001, idx
    assert appended < 1024, '一次按录制追加了 %d 字节；整份重写就是这么把 UI 心跳饿死的' % appended
    print('   reserve 追加 %d 字节 / %.1f ms（本地盘；线上整份重写是 3.64 MB / ~900 ms）'
          % (appended, elapsed))
    ok('reserve: 写入量与已有条目数无关（<1 KB），不再整份重写')

    # 条目变大（带质检报告）时也只写这一条
    episode = types.SimpleNamespace(episode_id=idx, path=str(Path(folder) / 'raw' / ('episode_%06d.pending.hdf5' % idx)),
                                    frames=321, quality=QUALITY)
    (Path(folder) / 'raw').mkdir(exist_ok=True)
    Path(episode.path).touch()
    before = log.stat().st_size
    lib.pending(episode)
    appended = log.stat().st_size - before
    assert appended < 4096, appended
    ok('pending: 只追加这一条（含质检报告），仍与总条目数无关')

    entry = next(e for e in lib.data['episodes'] if e['id'] == idx)
    assert entry['frames'] == 321 and entry['status'] == 'pending'

    # 没变化就不该再写
    before = log.stat().st_size
    lib.save(entry)
    assert log.stat().st_size == before, '没改动的条目不该重复落盘'
    ok('save: 内容没变就不写')

    # 采集期间绝不能整份重写 manifest.json：那 3.64 MB 过 WiFi 实测把链路 RTT 从
    # 2.36 ms 抬到 avg 92.8 / max 207.5 ms、丢包 4.67%，跟随指令当场超时。
    snapshot_path = Path(folder) / 'manifest.json'
    before_mtime = snapshot_path.stat().st_mtime_ns
    before_size = snapshot_path.stat().st_size
    for n in (1, 2, 3):
        entry['frames'] = 900 + n
        lib.save(entry)
    time.sleep(.3)        # 就算是后台线程写的也该露馅
    assert snapshot_path.stat().st_mtime_ns == before_mtime, '采集期间写了整份 manifest.json'
    assert snapshot_path.stat().st_size == before_size
    entry['frames'] = 321                 # 还原，后面的用例还要查这个值
    lib.save(entry)
    ok('采集期间不碰整份 manifest.json（3.64 MB 过空口会把跟随指令挤死）')

    lib.close()

    # —— 重开：追加日志里「后写覆盖先写」 ——
    lib2 = L.Library(folder)
    assert len(lib2.data['episodes']) == 1001, len(lib2.data['episodes'])
    again = next(e for e in lib2.data['episodes'] if e['id'] == idx)
    assert again['frames'] == 321 and again['status'] == 'pending', again
    assert lib2.data['next_id'] == 1002, lib2.data['next_id']
    ok('重开: 同一个 id 以最后一次写入为准，next_id 正确续上')
    lib2.close()

    # 启动不能把已有条目再追加一遍，否则日志每开一次程序就涨一份
    size_before = log.stat().st_size
    lib_again = L.Library(folder)
    grew = log.stat().st_size - size_before
    assert grew == 0, '什么都没改却追加了 %d 字节：日志会随启动次数线性膨胀' % grew
    lib_again.close()
    ok('重开: 没有改动时一个字节都不追加')

    # —— 崩溃：末行写了一半 ——
    with log.open('a', encoding='utf-8') as f:
        f.write('{"id": 99999, "status": "wri')      # 断电断在这儿
    lib3 = L.Library(folder)
    assert all(e['id'] != 99999 for e in lib3.data['episodes']), '半行不能当成条目'
    assert len(lib3.data['episodes']) == 1001, '半行不能毁掉前面已经落盘的条目'
    survivor = next(e for e in lib3.data['episodes'] if e['id'] == idx)
    assert survivor['frames'] == 321
    ok('崩溃: 写了一半的末行被丢掉，之前完整落盘的条目一条不少')

    # 快照是给人看的，退出时补齐；真索引是 jsonl
    lib3.snapshot()
    snap = json.loads((Path(folder) / 'manifest.json').read_text())
    assert len(snap['episodes']) == 1001 and snap['next_id'] == 1002
    ok('snapshot: manifest.json 仍然是一份完整可读的快照（后台/退出时写，不挡 UI）')
    lib3.close()

print('ALL LIBRARY OFFLINE CHECKS PASSED')
