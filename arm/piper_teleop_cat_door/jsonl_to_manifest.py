#!/usr/bin/env python3
"""把追加式 manifest.jsonl 回灌成整份 manifest.json。

老版 library.py 只认 manifest.json，而新版采集期间只写 jsonl，整份快照只在
程序正常退出时才落盘。把采集挪回老 ARM 之前必须先跑这个，否则老版读到的是
上一次正常退出时的旧索引，这期间录的全部条目在索引里消失。

解析规则逐字照抄新版 library.py 的 _load()：
  * 空行跳过；
  * 解析不了的行跳过（崩溃时写了一半的末行），不能让它毁掉整份索引；
  * 带 _next_id 的是控制行，取最大值；
  * 带 id 的是条目行，同一个 id 后写的覆盖先写的；
  * next_id = max(控制行的最大值, 最大 id + 1)。

默认只报告不写盘。确认报告无误后加 --apply 才真的替换，替换前自动备份。
"""
import argparse
import datetime
import json
import os
from pathlib import Path


def load_jsonl(path):
    entries, next_id, skipped = {}, 1, 0
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(record, dict):
            skipped += 1
            continue
        if '_next_id' in record:
            next_id = max(next_id, int(record['_next_id']))
        elif 'id' in record:
            entries[record['id']] = record
    data = {'next_id': max(next_id, max(entries, default=0) + 1),
            'episodes': [entries[k] for k in sorted(entries)]}
    return data, skipped


def write_atomic(path, data):
    temp = path.with_suffix('.json.tmp')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default='/home/cat/Piper网线遥操数据')
    ap.add_argument('--apply', action='store_true', help='真的写盘（默认只报告）')
    o = ap.parse_args()
    root = Path(o.root)
    log_path, json_path = root / 'manifest.jsonl', root / 'manifest.json'

    if not log_path.exists():
        raise SystemExit('没有 %s —— 这台机器上没有追加式索引，不需要回灌' % log_path)

    fresh, skipped = load_jsonl(log_path)
    print('jsonl: %d 条目, next_id=%d, 跳过无法解析的行 %d'
          % (len(fresh['episodes']), fresh['next_id'], skipped))

    old = None
    if json_path.exists():
        try:
            old = json.loads(json_path.read_text(encoding='utf-8'))
        except ValueError as error:
            print('现有 manifest.json 解析失败（%s），只能整份重建' % error)
    if old is not None:
        old_ids = {e['id'] for e in old.get('episodes', [])}
        new_ids = {e['id'] for e in fresh['episodes']}
        lost = sorted(old_ids - new_ids)
        added = sorted(new_ids - old_ids)
        old_by_id = {e['id']: e for e in old.get('episodes', [])}
        changed = sorted(i for i in old_ids & new_ids
                         if json.dumps(old_by_id[i], sort_keys=True, ensure_ascii=False)
                         != json.dumps(next(e for e in fresh['episodes'] if e['id'] == i),
                                       sort_keys=True, ensure_ascii=False))
        print('现有 manifest.json: %d 条目, next_id=%s'
              % (len(old_ids), old.get('next_id')))
        print('  jsonl 比它多 %d 条: %s' % (len(added), added[:20] + (['…'] if len(added) > 20 else [])))
        print('  状态有变化 %d 条: %s' % (len(changed), changed[:20] + (['…'] if len(changed) > 20 else [])))
        if lost:
            # 这就是不能闭眼覆盖的理由：jsonl 里没有、manifest.json 里有，
            # 说明两份索引不是同源，覆盖会真的丢数据。
            print('  !! jsonl 里缺少 %d 条 manifest.json 已有的条目: %s' % (len(lost), lost[:20]))
            raise SystemExit('拒绝覆盖：会丢条目。请先人工核对。')
        if fresh['next_id'] < old.get('next_id', 0):
            raise SystemExit('拒绝覆盖：jsonl 的 next_id(%d) 比 manifest.json(%d) 小，会导致编号重用。'
                             % (fresh['next_id'], old['next_id']))

    if not o.apply:
        print('\n（只读报告，没有写盘。确认无误后加 --apply）')
        return

    if json_path.exists():
        stamp = datetime.datetime.now().strftime('%H%M%S')
        backup = json_path.with_name('manifest.json.bak-' + stamp)
        backup.write_bytes(json_path.read_bytes())
        print('已备份: %s' % backup)
    write_atomic(json_path, fresh)
    check = json.loads(json_path.read_text(encoding='utf-8'))
    assert len(check['episodes']) == len(fresh['episodes']), '回读条数不符'
    assert check['next_id'] == fresh['next_id'], '回读 next_id 不符'
    print('已写入 %s: %d 条目, next_id=%d（回读校验通过）'
          % (json_path, len(check['episodes']), check['next_id']))


if __name__ == '__main__':
    main()
